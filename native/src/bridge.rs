//! One Clojure CLI JVM per project, and its JSON-lines protocol.
//!
//! The SDK shell service starts a command in the calling session's jail and the
//! gateway supervises it. A started process outlives the call that started it,
//! but its task borrows that call, so this module keeps the SDK handle and
//! attaches it to each later call. No process starts here on its own: the
//! gateway owns the jail, the log and the exit, and this module only talks to
//! one of its tasks.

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
use vis_extension::{CallContext, Error, Result, services::ShellHandle};

use crate::{jvm, wire};

/// How long a request may take when the caller names no limit.
pub const DEFAULT_TIMEOUT: Duration = Duration::from_secs(900);
/// How long a started JVM has to answer its first `ping`.
const BOOT_TIMEOUT: Duration = Duration::from_secs(300);
/// How long one read waits for the process to say more.
const POLL: Duration = Duration::from_millis(100);
/// Verbs that change nothing a retry could duplicate.
const REPEATABLE: [&str; 4] = ["ping", "format", "lint", "repl-check"];

/// A kept JVM of one project. The gateway holds the process and its log.
struct Process {
    /// Taken out to attach the handle to one call, then kept again.
    handle: Option<ShellHandle>,
    /// The name the library gives this session's REPLs.
    session: String,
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
    let key = root.to_string_lossy().into_owned();
    let mut processes = PROCESSES.lock().await;
    let mut process = match processes.remove(&key) {
        Some(mut process) => {
            if alive(cx, &mut process).await {
                process
            } else {
                start(cx, root).await?
            }
        }
        None => start(cx, root).await?,
    };
    let mut attempt = 0;
    loop {
        let answer = request(cx, &mut process, root, verb, arg.clone(), op, timeout).await;
        // A JVM that ended took its REPLs with it. A read or a format can run
        // again in a new one; anything else reports what the caller asked.
        let lost = !alive(cx, &mut process).await;
        if answer.is_err() && lost && REPEATABLE.contains(&verb) && attempt == 0 {
            attempt += 1;
            process = start(cx, root).await?;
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
async fn start(cx: &CallContext, root: &Path) -> Result<Process> {
    let boot = jvm::boot(cx).await?;
    let launch = jvm::launch(cx, &boot, root).await?;
    let task = jvm::shell(cx, &launch).wait(Some(Duration::ZERO)).await?;
    let mut process = Process {
        handle: Some(task.detach()),
        session: session(cx).await?,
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

/// Whether the gateway still runs this task. It reads the task once, so a
/// process that ended between two calls is not reused.
async fn alive(cx: &CallContext, process: &mut Process) -> bool {
    let Some(handle) = process.handle.take() else {
        return false;
    };
    let mut task = handle.attach(cx);
    let read = task.wait(Some(Duration::from_millis(1))).await;
    let running = task.is_running();
    process.handle = Some(task.detach());
    read.is_ok() && running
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
