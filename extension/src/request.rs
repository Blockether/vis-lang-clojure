//! What one tool asks the Clojure library, without a host.
//!
//! Arguments in, one JSON-lines request out. The Python and Babashka
//! implementations send the same requests, so the same fixtures test all three.

use serde_json::{Map, Value, json};
use vis_extension::{Error, Result};

/// One request to the library: its verb, its `repl` op, and its argument.
#[derive(Debug)]
pub struct Ask {
    pub verb: &'static str,
    pub op: &'static str,
    pub arg: Value,
}

impl Ask {
    fn new(verb: &'static str, arg: Value) -> Self {
        Self { verb, op: "", arg }
    }

    fn repl(op: &'static str, arg: Value) -> Self {
        Self {
            verb: "repl",
            op,
            arg,
        }
    }
}

/// Seconds a test call keeps back from its own limit to answer.
pub const TEST_ANSWER_MARGIN_S: f64 = 15.0;

/// What only a host knows: the project-relative paths and the code that runs.
#[derive(Default)]
pub struct Plan<'a> {
    /// Paths of `format_code`, relative to the project root.
    pub targets: &'a [String],
    /// Code `repl_eval` evaluates: the repaired text when the reader changed it.
    pub code: &'a str,
}

/// The request of one tool, from its normalized arguments and the host's plan.
pub fn ask(id: &str, args: &Value, plan: &Plan<'_>) -> Result<Ask> {
    match id {
        "format_code" => format_code(args, plan),
        "lint_code" => Ok(lint_code(args)),
        "run_tests" => Ok(run_tests(args)),
        "repl_start" => Ok(repl_start(args)),
        "repl_status" => Ok(Ask::repl("status", json!({}))),
        "repl_stop" => Ok(repl_stop(args)),
        "repl_connect" => Ok(repl_connect(args)),
        "repl_eval" => Ok(repl_eval(args, plan)),
        other => Err(Error::fault(
            "unknown-tool",
            format!("The worker declares no tool named {other}."),
            None,
        )),
    }
}

/// A source string, or the prepared paths, with the checks the caller needs.
fn format_code(args: &Value, plan: &Plan<'_>) -> Result<Ask> {
    let paths = list(args, "paths");
    let source = text(args, "source").filter(|text| !text.is_empty());
    let is_written = flag(args, "is_written");
    if paths.is_empty() == source.is_none() {
        return invalid("format_code requires paths or source, not both");
    }
    if source.is_some() && is_written {
        return invalid("is_written requires paths");
    }
    if paths.iter().any(|path| path.trim().is_empty()) {
        return invalid("format_code paths must not be blank");
    }
    Ok(match source {
        Some(source) => Ask::new("format", json!({"code": source})),
        None => Ask::new(
            "format",
            json!({"paths": plan.targets, "write": is_written}),
        ),
    })
}

/// A lint of the given source, of the given paths, or of the whole project.
fn lint_code(args: &Value) -> Ask {
    let paths = list(args, "paths");
    let source = text(args, "source").unwrap_or_default();
    let arg = if !source.is_empty() {
        json!({"code": source})
    } else if paths.is_empty() {
        json!({})
    } else {
        json!({"paths": paths})
    };
    Ask::new("lint", arg)
}

/// The project's tests, keeping a margin of its own limit to answer in.
fn run_tests(args: &Value) -> Ask {
    let paths = list(args, "paths");
    let mut arg = Map::new();
    if !paths.is_empty() {
        arg.insert("paths".into(), json!(paths));
    }
    for key in ["include", "exclude", "namespaces", "vars", "aliases"] {
        let values = list(args, key);
        if !values.is_empty() {
            arg.insert(key.into(), json!(values));
        }
    }
    if let Some(build) = text(args, "build").filter(|text| !text.is_empty()) {
        arg.insert("build".into(), json!(build));
    }
    if flag(args, "coverage") {
        arg.insert(
            "coverage".into(),
            json!({"prefixes": list(args, "prefixes")}),
        );
    }
    arg.insert("timeout_ms".into(), json!(answer_ms(timeout_s(args))));
    Ask::new("test", Value::Object(arg))
}

/// Milliseconds a test call runs for, given its own limit.
pub fn answer_ms(timeout_s: f64) -> i64 {
    let margin = TEST_ANSWER_MARGIN_S.min(timeout_s / 10.0);
    ((timeout_s - margin) * 1000.0).max(1.0) as i64
}

/// Seconds a test call may take.
pub fn timeout_s(args: &Value) -> f64 {
    args.get("timeout_s")
        .and_then(Value::as_f64)
        .unwrap_or(900.0)
}

/// A managed nREPL for the given aliases.
fn repl_start(args: &Value) -> Ask {
    let aliases = list(args, "aliases");
    let arg = if aliases.is_empty() {
        json!({})
    } else {
        json!({"aliases": aliases})
    };
    Ask::repl("start", arg)
}

/// Stop the managed nREPL, or detach from one this worker only attached to.
fn repl_stop(args: &Value) -> Ask {
    let arg = match text(args, "build").filter(|text| !text.is_empty()) {
        Some(build) => json!({"build": build}),
        None => json!({}),
    };
    Ask::repl("stop", arg)
}

/// Attach to an nREPL the person started.
fn repl_connect(args: &Value) -> Ask {
    let mut arg = Map::new();
    if let Some(port) = args
        .get("port")
        .and_then(Value::as_u64)
        .filter(|port| *port > 0)
    {
        arg.insert("port".into(), json!(port));
    }
    if let Some(host) = text(args, "host").filter(|text| !text.is_empty()) {
        arg.insert("host".into(), json!(host));
    }
    if let Some(build) = text(args, "build").filter(|text| !text.is_empty()) {
        arg.insert("build".into(), json!(build));
    }
    Ask::repl("connect", Value::Object(arg))
}

/// One evaluation in the live REPL, of the code the reader accepted.
fn repl_eval(args: &Value, plan: &Plan<'_>) -> Ask {
    let code = if plan.code.is_empty() {
        text(args, "code").unwrap_or_default()
    } else {
        plan.code
    };
    let mut arg = Map::from_iter([
        ("code".to_owned(), json!(code)),
        (
            "timeout_ms".to_owned(),
            json!(
                args.get("timeout_ms")
                    .and_then(Value::as_u64)
                    .unwrap_or(30_000)
            ),
        ),
    ]);
    if let Some(ns) = text(args, "ns").filter(|text| !text.is_empty()) {
        arg.insert("ns".into(), json!(ns));
    }
    Ask::new("repl-eval", Value::Object(arg))
}

/// A text argument, when the call gave one.
pub fn text<'a>(args: &'a Value, key: &str) -> Option<&'a str> {
    args.get(key).and_then(Value::as_str)
}

/// A flag argument.
pub fn flag(args: &Value, key: &str) -> bool {
    args.get(key).and_then(Value::as_bool) == Some(true)
}

/// A list argument: an array of words, one word, or nothing.
pub fn list(args: &Value, key: &str) -> Vec<String> {
    match args.get(key) {
        Some(Value::Array(rows)) => rows
            .iter()
            .filter_map(Value::as_str)
            .map(str::trim)
            .filter(|word| !word.is_empty())
            .map(str::to_owned)
            .collect(),
        Some(Value::String(one)) if !one.trim().is_empty() => vec![one.trim().to_owned()],
        _ => Vec::new(),
    }
}

fn invalid<T>(message: &str) -> Result<T> {
    Err(Error::fault("invalid-arguments", message.to_owned(), None))
}
