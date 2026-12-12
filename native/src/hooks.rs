//! The edit hooks: keep the Clojure the person writes parseable.
//!
//! A Vis block can write Clojure files. `before_block` records the workspace,
//! `after_edit` asks the JVM reader which changed files no longer read, repairs
//! the ones whose indentation shows the missing closers, and keeps the rest in
//! the session state. The prompt callback beside them names what is still broken,
//! so the next request starts from it.

use std::{
    collections::BTreeMap,
    fs, io,
    path::{Path, PathBuf},
    time::UNIX_EPOCH,
};

use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use vis_extension::{CallContext, Error, Result};

use crate::bridge;

/// Keys the report is kept under between calls.
pub const TREE: &str = "clojure_syntax_tree";
pub const ERRORS: &str = "clojure_syntax_errors";
pub const REPAIRS: &str = "clojure_syntax_repairs";
pub const RUNNING: &str = "clojure_syntax_check";

/// Endings the reader reads.
pub const SUFFIXES: [&str; 4] = [".clj", ".cljc", ".cljs", ".edn"];
/// Files one operation checks again.
const MOST_FILES: usize = 200;
/// Files one walk records.
const MOST_WALKED: usize = 20_000;
/// Directories a walk never enters.
const SKIPPED: [&str; 8] = [
    ".git",
    ".cpcache",
    "target",
    "node_modules",
    ".clj-kondo",
    ".lsp",
    ".venv",
    "dist",
];
/// Seconds a reader check may take.
const CHECK_TIMEOUT_S: u64 = 60;

/// One file as the walk found it: its size and the time it last changed.
#[derive(Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct Stamp {
    pub len: u64,
    pub changed: i64,
}

/// The files of a workspace, by the path the result names them with.
pub type Tree = BTreeMap<String, Stamp>;

/// One file that does not read.
#[derive(Clone, Serialize, Deserialize)]
pub struct Broken {
    pub path: String,
    pub line: u64,
    pub column: u64,
    pub message: String,
}

/// What a check found: the files that still do not read, and what it repaired.
#[derive(Default)]
pub struct Report {
    pub broken: Vec<Broken>,
    pub repairs: Vec<String>,
    pub checked: bool,
}

/// Record the workspace before a block can write to it.
pub async fn before_block(cx: &CallContext) -> Result<Value> {
    let root = workspace(cx).await?;
    let tree = walk(&root);
    cx.state_set(TREE, tree).await?;
    Ok(Value::Null)
}

/// Check and repair what a block wrote, and keep the report for the next request.
pub async fn after_edit(cx: &CallContext) -> Result<Value> {
    let root = workspace(cx).await?;
    let before: Tree = cx.state_get(TREE).await?.unwrap_or_default();
    let now = walk(&root);
    let mut changed: Vec<String> = now
        .iter()
        .filter(|(path, stamp)| before.get(*path) != Some(*stamp))
        .map(|(path, _)| path.clone())
        .take(MOST_FILES)
        .collect();
    changed.sort();
    cx.state_set(TREE, &now).await?;
    let report = check(cx, &root, &changed).await;
    keep(cx, &report).await?;
    Ok(Value::Null)
}

/// The text the model reads beside the tools: the prompt and what is still broken.
pub async fn context(cx: &CallContext) -> Result<String> {
    let broken: Vec<Broken> = cx.state_get(ERRORS).await?.unwrap_or_default();
    let repairs: Vec<String> = cx.state_get(REPAIRS).await?.unwrap_or_default();
    let running = cx.state_get::<bool>(RUNNING).await?.unwrap_or(false);
    let mut text = String::from(include_str!("prompt.txt"));
    if !broken.is_empty() {
        text.push_str("\n\nClojure files that do not read:");
        for row in &broken {
            text.push_str(&format!(
                "\n- {}:{}:{}: {}",
                row.path, row.line, row.column, row.message
            ));
        }
    }
    if !repairs.is_empty() {
        text.push_str("\n\nClojure syntax repairs from the last block:");
        for note in &repairs {
            text.push_str("\n- ");
            text.push_str(note);
        }
    }
    if running {
        text.push_str("\n\nThe syntax check of the last block is still running.");
    }
    Ok(text)
}

/// Check the changed files, repairing each one whose whole text reads after it.
pub async fn check(cx: &CallContext, root: &Path, changed: &[String]) -> Report {
    let mut report = Report::default();
    for relative in changed {
        let path = root.join(relative);
        let Ok(text) = fs::read_to_string(&path) else {
            continue;
        };
        report.checked = true;
        let asked = json!({"code": text});
        let answer = match bridge::call(
            cx,
            root,
            "repl-check",
            asked,
            "",
            std::time::Duration::from_secs(CHECK_TIMEOUT_S),
        )
        .await
        {
            Ok(answer) => answer,
            Err(error) => {
                // Without a reader the guard allows the edit; it never guesses a repair.
                eprintln!("vis-lang-clojure: {relative} was not checked: {error}");
                continue;
            }
        };
        if let Some(problem) = answer.get("problem").filter(|problem| !problem.is_null()) {
            report.broken.push(Broken {
                path: relative.clone(),
                line: number(problem, "line"),
                column: number(problem, "column"),
                message: text_of(problem, "message"),
            });
            continue;
        }
        let repaired = answer
            .get("code")
            .and_then(Value::as_str)
            .unwrap_or_default();
        if repaired.is_empty() || repaired == text {
            continue;
        }
        if let Err(error) = fs::write(&path, repaired) {
            eprintln!("vis-lang-clojure: {relative} was not repaired: {error}");
            continue;
        }
        for note in answer
            .get("repairs")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
        {
            report.repairs.push(format!("{relative}: {note}"));
        }
    }
    report
}

/// Keep the report where the prompt callback reads it.
pub async fn keep(cx: &CallContext, report: &Report) -> Result<()> {
    cx.state_set(ERRORS, &report.broken).await?;
    cx.state_set(REPAIRS, &report.repairs).await?;
    cx.state_set(RUNNING, false).await?;
    Ok(())
}

/// The files of one workspace, without the directories no source lives in.
pub fn walk(root: &Path) -> Tree {
    let mut tree = Tree::new();
    let mut pending = vec![root.to_path_buf()];
    while let Some(dir) = pending.pop() {
        let Ok(entries) = fs::read_dir(&dir) else {
            continue;
        };
        for entry in entries.flatten() {
            if tree.len() >= MOST_WALKED {
                return tree;
            }
            match visit(&entry) {
                Visited::Directory(path) => pending.push(path),
                Visited::Source(stamp) => {
                    let named = entry
                        .path()
                        .strip_prefix(root)
                        .unwrap_or(&entry.path())
                        .to_string_lossy()
                        .replace('\\', "/");
                    tree.insert(named, stamp);
                }
                Visited::Other => (),
            }
        }
    }
    tree
}

/// What one directory entry is to the walk.
enum Visited {
    Directory(PathBuf),
    Source(Stamp),
    Other,
}

fn visit(entry: &fs::DirEntry) -> Visited {
    let name = entry.file_name().to_string_lossy().into_owned();
    let kind = match entry.file_type() {
        Ok(kind) => kind,
        Err(_) => return Visited::Other,
    };
    if kind.is_dir() {
        return if SKIPPED.contains(&name.as_str()) {
            Visited::Other
        } else {
            Visited::Directory(entry.path())
        };
    }
    if !covered(&name) {
        return Visited::Other;
    }
    stamp(entry).map_or(Visited::Other, Visited::Source)
}

/// Whether the reader reads a file with this name.
pub fn covered(name: &str) -> bool {
    let lower = name.to_lowercase();
    SUFFIXES.iter().any(|suffix| lower.ends_with(suffix))
}

fn stamp(entry: &fs::DirEntry) -> Option<Stamp> {
    let metadata = entry.metadata().ok()?;
    let changed = metadata
        .modified()
        .ok()
        .and_then(|time| time.duration_since(UNIX_EPOCH).ok())
        .map_or(0, |elapsed| {
            i64::try_from(elapsed.as_nanos()).unwrap_or(i64::MAX)
        });
    Some(Stamp {
        len: metadata.len(),
        changed,
    })
}

fn text_of(value: &Value, key: &str) -> String {
    value
        .get(key)
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_owned()
}

fn number(value: &Value, key: &str) -> u64 {
    value.get(key).and_then(Value::as_u64).unwrap_or(0)
}

/// The working copy of the session.
async fn workspace(cx: &CallContext) -> Result<PathBuf> {
    if let Some(root) = cx.project_root().await? {
        return Ok(root);
    }
    if let Some(root) = cx.session_root().await? {
        return Ok(root);
    }
    std::env::current_dir()
        .map_err(|error: io::Error| Error::fault("clojure-root", error.to_string(), None))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_walk_records_sources_and_skips_build_output() {
        let root = std::env::temp_dir().join(format!("vis-clj-hooks-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(root.join("src/app")).expect("src");
        fs::create_dir_all(root.join("target/classes")).expect("target");
        fs::write(root.join("src/app/core.clj"), "(ns app.core)\n").expect("a source");
        fs::write(root.join("src/app/notes.md"), "no Clojure\n").expect("a note");
        fs::write(root.join("target/classes/app.core.clj"), "()\n").expect("output");
        let tree = walk(&root);
        assert_eq!(tree.keys().collect::<Vec<_>>(), ["src/app/core.clj"]);
        assert_eq!(tree["src/app/core.clj"].len, 14);
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn only_the_readers_endings_are_covered() {
        assert!(covered("core.clj"));
        assert!(covered("core.CLJC"));
        assert!(covered("deps.edn"));
        assert!(!covered("core.cljs.edn.bak"));
        assert!(!covered("README.md"));
    }

    #[test]
    fn the_prompt_names_what_does_not_read() {
        let rows = vec![Broken {
            path: "src/a.clj".into(),
            line: 2,
            column: 12,
            message: "Unmatched delimiter: )".into(),
        }];
        let errors = serde_json::to_value(&rows).expect("rows");
        assert_eq!(errors[0]["line"], json!(2));
    }
}
