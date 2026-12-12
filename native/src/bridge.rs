//! One Clojure CLI JVM per project, and its JSON-lines protocol.
//!
//! The SDK shell service starts a command in the calling session's jail and
//! supervises it. A started process outlives the call that started it, but the
//! SDK handle for it cannot be handed to the next call, so this module uses the
//! same Shell routes the SDK uses and keeps the task id the gateway returned.
//! No process starts here on its own: the gateway owns the jail, the log and
//! the exit, and this module only reads and writes one of its tasks.

use std::{
    collections::BTreeMap,
    path::Path,
    sync::{
        LazyLock,
        atomic::{AtomicU64, Ordering},
    },
    time::{Duration, Instant, SystemTime},
};

use serde_json::{Map, Value, json};
use tokio::sync::Mutex;
use vis_extension::{CallContext, Error, Result};

use crate::{jvm, wire};

/// How long a request may take when the caller names no limit.
pub const DEFAULT_TIMEOUT: Duration = Duration::from_secs(900);
/// How long a started JVM has to answer its first `ping`.
const BOOT_TIMEOUT: Duration = Duration::from_secs(300);
/// How often a running request reads the log again.
const POLL: Duration = Duration::from_millis(50);
/// Verbs that change nothing a retry could duplicate.
const REPEATABLE: [&str; 4] = ["ping", "format", "lint", "repl-check"];

/// A kept JVM of one project, and the log bytes already read.
struct Process {
    task: String,
    offset: u64,
    tail: String,
}

static PROCESSES: LazyLock<Mutex<BTreeMap<String, Process>>> =
    LazyLock::new(|| Mutex::new(BTreeMap::new()));
static COUNTER: AtomicU64 = AtomicU64::new(0);

/// Call one verb of the Clojure library for `root`, starting its JVM when needed.
pub async fn call(
    cx: &CallContext,
    root: &Path,
    verb: &str,
    arg: Value,
    op: &str,
    timeout: Duration,
) -> Result<Value> {
    let session = caller(cx).await?;
    let key = root.to_string_lossy().into_owned();
    let mut processes = PROCESSES.lock().await;
    let mut process = match processes.remove(&key) {
        Some(process) if alive(cx, &session, &process.task).await => process,
        _ => start(cx, &session, root).await?,
    };
    let mut attempt = 0;
    loop {
        let answer = request(
            cx,
            &session,
            root,
            &mut process,
            verb,
            arg.clone(),
            op,
            timeout,
        )
        .await;
        // A JVM that ended took its REPLs with it. A read or a format can run
        // again in a new one; anything else reports what the caller asked.
        let lost = !alive(cx, &session, &process.task).await;
        if answer.is_err() && lost && REPEATABLE.contains(&verb) && attempt == 0 {
            attempt += 1;
            process = start(cx, &session, root).await?;
            continue;
        }
        processes.insert(key, process);
        return answer;
    }
}

/// The projects of this session that keep a JVM. Cheap to ask, no I/O.
pub async fn served() -> Vec<String> {
    PROCESSES.lock().await.keys().cloned().collect()
}

/// Forget every kept process. The gateway ends the JVMs with the session.
pub async fn forget() {
    PROCESSES.lock().await.clear();
}

/// Start one JVM for `root` in the session jail and ping it.
async fn start(cx: &CallContext, session: &str, root: &Path) -> Result<Process> {
    let boot = jvm::boot(cx).await?;
    let launch = jvm::launch(cx, &boot, root).await?;
    let body = json!({
        "command": launch.command,
        "args": launch.args,
        "cwd": launch.cwd.to_string_lossy(),
        "env": launch.env,
        "is_stdin_open": true,
        "is_jailed": true,
    });
    let started = gateway(
        cx,
        "POST",
        format!("/v1/sessions/{session}/shell"),
        None,
        Some(body),
    )
    .await?;
    let task = started["id"]
        .as_str()
        .ok_or(Error::InvalidResult)?
        .to_owned();
    let mut process = Process {
        task,
        offset: 0,
        tail: String::new(),
    };
    request(
        cx,
        session,
        root,
        &mut process,
        "ping",
        json!({}),
        "",
        BOOT_TIMEOUT,
    )
    .await?;
    Ok(process)
}

/// Send one request and wait for its answer.
#[expect(
    clippy::too_many_arguments,
    reason = "one JSON line: a caller, a project, its process and its verb"
)]
async fn request(
    cx: &CallContext,
    session: &str,
    root: &Path,
    process: &mut Process,
    verb: &str,
    arg: Value,
    op: &str,
    timeout: Duration,
) -> Result<Value> {
    let id = wire::request_id(
        COUNTER.fetch_add(1, Ordering::Relaxed),
        SystemTime::now()
            .duration_since(SystemTime::UNIX_EPOCH)
            .map_or(0, |elapsed| elapsed.as_nanos()),
    );
    let mut line = Map::from_iter([
        ("id".to_owned(), json!(id)),
        ("verb".to_owned(), json!(verb)),
        ("root".to_owned(), json!(root.to_string_lossy())),
        (
            "session".to_owned(),
            json!(format!("vis-lang-clojure-{session}")),
        ),
        ("arg".to_owned(), arg),
    ]);
    if !op.is_empty() {
        line.insert("op".to_owned(), json!(op));
    }
    let text = format!(
        "{}\n",
        serde_json::to_string(&Value::Object(line)).map_err(|_| Error::BadArguments)?
    );
    gateway(
        cx,
        "POST",
        format!("/v1/sessions/{session}/shell/{}/input", process.task),
        None,
        Some(json!({"text": text, "is_enter": false, "is_last": false})),
    )
    .await?;
    let deadline = Instant::now() + timeout;
    loop {
        let page = gateway(
            cx,
            "GET",
            format!("/v1/sessions/{session}/shell/{}/log", process.task),
            Some(format!("start={}&max_pages=all", process.offset)),
            None,
        )
        .await?;
        if let Some(out) = page.get("out").and_then(Value::as_str) {
            process.tail.push_str(out);
            process.offset = page
                .get("next_offset")
                .and_then(Value::as_u64)
                .unwrap_or(process.offset + out.len() as u64);
        }
        if let Some(answer) = wire::take_answer(&mut process.tail, &id) {
            return reply(answer);
        }
        let ended = page.get("is_eof").and_then(Value::as_bool).unwrap_or(false);
        if ended && let Some(code) = page.get("exit") {
            return Err(Error::fault(
                "clojure-process-ended",
                format!("The Clojure process ended before it answered {verb} (exit {code})."),
                None,
            ));
        }
        if Instant::now() >= deadline {
            return Err(Error::fault(
                "tool-timeout",
                format!("{verb} did not answer within {} s.", timeout.as_secs()),
                None,
            ));
        }
        tokio::time::sleep(POLL).await;
    }
}

/// The result of an answer, or the error the library attached to it.
fn reply(answer: Value) -> Result<Value> {
    if answer.get("ok").and_then(Value::as_bool) == Some(true) {
        return Ok(answer.get("result").cloned().unwrap_or(Value::Null));
    }
    let error = answer.get("error").cloned().unwrap_or(Value::Null);
    let message = error
        .get("message")
        .and_then(Value::as_str)
        .unwrap_or("The Clojure library failed.");
    let mut said = message.to_owned();
    if let Some(hint) = error
        .get("hint")
        .and_then(Value::as_str)
        .filter(|hint| !hint.trim().is_empty())
    {
        said.push_str(" — ");
        said.push_str(hint);
    }
    Err(Error::fault("clojure-error", said, None))
}

/// Whether the gateway still runs this task.
async fn alive(cx: &CallContext, session: &str, task: &str) -> bool {
    let route = format!("/v1/sessions/{session}/shell/{task}");
    match gateway(cx, "GET", route, None, None).await {
        Ok(row) => !matches!(
            row.get("status").and_then(Value::as_str),
            Some("exited" | "stopped" | "failed")
        ),
        Err(_) => false,
    }
}

/// The session this worker is bound to.
async fn caller(cx: &CallContext) -> Result<String> {
    let caller: Value = cx.host_call("caller", ()).await?;
    caller
        .get("session_id")
        .and_then(Value::as_str)
        .map(str::to_owned)
        .ok_or_else(|| Error::fault("clojure-session", "The worker has no session.", None))
}

/// One Shell route of the bound session, as the gateway answers it.
async fn gateway(
    cx: &CallContext,
    method: &str,
    route: String,
    query: Option<String>,
    body: Option<Value>,
) -> Result<Value> {
    let mut frame = Map::from_iter([
        ("method".to_owned(), json!(method)),
        ("route".to_owned(), json!(route)),
    ]);
    if let Some(query) = query {
        frame.insert("query".to_owned(), json!(query));
    }
    if let Some(body) = body {
        frame.insert("body_json".to_owned(), body);
    }
    let reply: Value = cx
        .host_call("gateway-request", Value::Object(frame))
        .await?;
    let status = reply.get("status").and_then(Value::as_u64).unwrap_or(0);
    let content = reply
        .get("content")
        .and_then(Value::as_str)
        .unwrap_or_default();
    let bytes = wire::base64_decode(content).ok_or(Error::InvalidResult)?;
    let body: Value = if bytes.is_empty() {
        Value::Null
    } else {
        serde_json::from_slice(&bytes).map_err(|_| Error::InvalidResult)?
    };
    if (200..300).contains(&status) {
        return Ok(body);
    }
    let error = body.get("error").unwrap_or(&body);
    let said = error
        .get("message")
        .and_then(Value::as_str)
        .unwrap_or("The gateway refused the Shell request.");
    Err(Error::fault(
        error
            .get("code")
            .and_then(Value::as_str)
            .unwrap_or("gateway-error"),
        said.to_owned(),
        None,
    ))
}
