//! One Clojure CLI JVM per project and lane, and its JSON-lines protocol.
//!
//! The SDK shell service starts a command in the calling session's jail and the
//! gateway supervises it. A started process outlives the call that started it,
//! but its task borrows that call, so this module keeps the SDK handle and
//! attaches it to each later call. No process starts here on its own: the
//! gateway owns the jail, the log and the exit, and this module only talks to
//! one of its tasks.

use std::{
    collections::BTreeMap,
    path::{Path, PathBuf},
    sync::{
        LazyLock,
        atomic::{AtomicU64, Ordering},
    },
    time::{Duration, Instant, SystemTime},
};

use serde_json::{Map, Value, json};
use tokio::sync::Mutex;
use vis_extension::{CallContext, Error, Result, services::ShellHandle};

use crate::{jvm, wire};

/// How long a request may take when the caller names no limit.
pub const DEFAULT_TIMEOUT: Duration = Duration::from_secs(900);
/// How long a started JVM has to answer its first `ping`.
const BOOT_TIMEOUT: Duration = Duration::from_secs(300);
/// How long one read waits for the process to say more.
const POLL: Duration = Duration::from_millis(100);
/// The lane of a verb, named as `cli.clj` names its lanes.
///
/// The library runs one lane at a time and different lanes at the same time.
/// The SDK lends one process to one caller at a time, so each lane keeps its
/// own JVM: a lint answers while a test run is still working.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Lane {
    /// What keeps state: evaluation, the REPLs, the tests, formatting.
    Main,
    /// The read-only compile verbs. The library throws their namespace away.
    Check,
}

impl Lane {
    /// The lane of a request verb.
    fn of(verb: &str) -> Self {
        match verb {
            "lint" | "repl-check" => Self::Check,
            _ => Self::Main,
        }
    }
}

/// A kept JVM of one project in one lane. The gateway holds the process and its log.
struct Process {
    /// Taken out to attach the handle to one call, then kept again.
    handle: Option<ShellHandle>,
    /// The name the library gives this session's REPLs.
    session: String,
    /// The launcher the boot assets wrote. The project's own commands run it,
    /// so a kept JVM that lost it can start neither a REPL nor its tests.
    launcher: PathBuf,
}

static MAIN: LazyLock<Mutex<BTreeMap<String, Process>>> =
    LazyLock::new(|| Mutex::new(BTreeMap::new()));
static CHECK: LazyLock<Mutex<BTreeMap<String, Process>>> =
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
    let key = root.to_string_lossy().into_owned();
    // One JVM per lane, so the lanes never wait for each other.
    let mut processes = match Lane::of(verb) {
        Lane::Main => MAIN.lock().await,
        Lane::Check => CHECK.lock().await,
    };
    let held = processes.remove(&key);
    // A kept JVM serves again only while it runs and still owns the launcher
    // that the project's own commands start. A dead or unlaunchable one is
    // dropped here, so no slot keeps a process nobody can use.
    let mut process = match held {
        Some(mut process) => {
            if alive(cx, &mut process).await {
                process
            } else {
                start(cx, root).await?
            }
        }
        None => start(cx, root).await?,
    };
    // One attempt: a failure carries its cause and is never repeated.
    let answer = request(cx, &mut process, root, verb, arg, op, timeout).await;
    if alive(cx, &mut process).await {
        processes.insert(key, process);
    }
    answer
}

/// The projects of this session that keep a JVM. Cheap to ask, no I/O.
pub async fn served() -> Vec<String> {
    let mut roots: Vec<String> = MAIN.lock().await.keys().cloned().collect();
    for root in CHECK.lock().await.keys() {
        if !roots.contains(root) {
            roots.push(root.clone());
        }
    }
    roots
}

/// Forget every kept process. The gateway ends the JVMs with the session.
pub async fn forget() {
    MAIN.lock().await.clear();
    CHECK.lock().await.clear();
}

/// Start one JVM for `root` in the session jail and ping it.
async fn start(cx: &CallContext, root: &Path) -> Result<Process> {
    let boot = jvm::boot(cx).await?;
    let launch = jvm::launch(cx, &boot, root).await?;
    let task = jvm::shell(cx, &launch).wait(Some(Duration::ZERO)).await?;
    let mut process = Process {
        handle: Some(task.detach()),
        session: session(cx).await?,
        launcher: jvm::launcher(&boot),
    };
    request(cx, &mut process, root, "ping", json!({}), "", BOOT_TIMEOUT).await?;
    Ok(process)
}

/// Send one request and wait for its answer.
async fn request(
    cx: &CallContext,
    process: &mut Process,
    root: &Path,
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
        ("session".to_owned(), json!(process.session)),
        ("arg".to_owned(), arg),
    ]);
    if !op.is_empty() {
        line.insert("op".to_owned(), json!(op));
    }
    let text = format!(
        "{}\n",
        serde_json::to_string(&Value::Object(line)).map_err(|_| Error::BadArguments)?
    );
    let deadline = Instant::now() + timeout;
    let task = take(process)?.attach(cx);
    let sent = task.send(text, false).await;
    process.handle = Some(task.detach());
    sent?;
    loop {
        let mut task = take(process)?.attach(cx);
        let left = deadline.saturating_duration_since(Instant::now());
        let read = task.wait(Some(left.min(POLL))).await;
        let running = task.is_running();
        let exit = task.returncode();
        let logs = task.logs().await;
        process.handle = Some(task.detach());
        read?;
        if let Some(answer) = wire::find_answer(&logs?, &id) {
            return reply(answer);
        }
        if !running {
            return Err(Error::fault(
                "clojure-process-ended",
                format!(
                    "The Clojure process ended before it answered {verb} ({}).",
                    match exit {
                        Some(code) => format!("exit {code}"),
                        None => "no exit code".to_owned(),
                    }
                ),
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

/// Whether the gateway still runs this task and its launcher still exists. It
/// reads the task once, so a process that ended between two calls, or a boot
/// directory that a turn scratch took with it, is not reused.
async fn alive(cx: &CallContext, process: &mut Process) -> bool {
    let Some(handle) = process.handle.take() else {
        return false;
    };
    let mut task = handle.attach(cx);
    let read = task.wait(Some(Duration::from_millis(1))).await;
    let running = task.is_running();
    process.handle = Some(task.detach());
    read.is_ok() && running && process.launcher.is_file()
}

/// The handle kept for this project, ready to attach to the current call.
fn take(process: &mut Process) -> Result<ShellHandle> {
    process
        .handle
        .take()
        .ok_or_else(|| Error::fault("clojure-process", "The Clojure process was lost.", None))
}

/// The session this worker is bound to, as the library names its REPLs.
async fn session(cx: &CallContext) -> Result<String> {
    let caller: Value = cx.host_call("caller", ()).await?;
    caller
        .get("session_id")
        .and_then(Value::as_str)
        .map(|id| format!("vis-lang-clojure-{id}"))
        .ok_or_else(|| Error::fault("clojure-session", "The worker has no session.", None))
}

#[cfg(test)]
mod tests {
    use super::{CHECK, Lane, MAIN};

    #[test]
    fn a_lint_and_a_test_run_use_different_jvms() {
        // Both tools must overlap in one project: a lane each, so no lock is
        // shared and no call waits for the other.
        assert_eq!(Lane::of("lint"), Lane::Check);
        assert_eq!(Lane::of("repl-check"), Lane::Check);
        assert_eq!(Lane::of("test"), Lane::Main);
        assert_eq!(Lane::of("repl-eval"), Lane::Main);
    }

    #[tokio::test]
    async fn a_lint_answers_while_a_test_run_holds_its_lane() {
        let lint = CHECK.lock().await;
        // A test run starts while the lint is in flight: other lane, other JVM.
        assert!(MAIN.try_lock().is_ok(), "the lanes must not share a lock");
        // A second lint waits its turn, as the library orders one lane.
        assert!(CHECK.try_lock().is_err(), "one lane serves one request");
        drop(lint);
        assert!(CHECK.try_lock().is_ok(), "the lane is free again");
    }
}
