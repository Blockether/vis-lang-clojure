"""The Clojure process this extension talks to.

Everything Clojure happens in `com.blockether/vis-lang-clojure`, the library on
Clojars. This module boots it with the Clojure CLI and speaks its protocol: one
JSON request per line in, one answer per line out.

One process serves one project directory, and it stays alive. Each nREPL it
starts is its child, so a REPL from one call is still there for the next call.
The process holds its own stdin open, so it also outlives a sandbox restart: the
next Python process attaches to it under the same shell id. `stop`, the end of
the session and the idle limit of `vis_lang_interface.runtime` end it, and every
REPL it owns stops with it.

The process gives each verb a lane. Calls in one lane wait for each other, and
calls in different lanes run at the same time: a lint or a format does not wait
for a test run.

The library's classpath is resolved outside the project. A project's own
`deps.edn` cannot choose what the tools run on or stop them from starting. This
holds for an older Clojure, a pinned older clj-kondo, or a dependency that only
the project's repository serves. The project's dependencies stay where they
matter: in the nREPL and the test runs that the library starts inside that
project.
"""

from __future__ import annotations

import atexit
import hashlib
import itertools
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import sys
import threading

from vis_lang_interface import (
    RuntimeGone,
    ToolMissing,
    ToolTimeout,
    run,
    runtime,
    tool_path,
)
from vis_lang_interface.process import attach_shell, call_env

from vis_lang_clojure import jail

LIBRARY_VERSION = "2.1.2"
"""Release of `com.blockether/vis-lang-clojure` this glue speaks to."""

_LOG = logging.getLogger(__name__)

MAIN = "com.blockether.vis.lang.clojure.cli"
"""Namespace the Clojure CLI runs."""

BOOT_TIMEOUT_S = 300
"""Seconds the first call waits: a cold Maven cache downloads the library."""

DEFAULT_TIMEOUT_S = 900.0
"""Seconds any later call waits, long enough for a project's own test run."""

STDERR_TAIL_LINES = 40
"""How many of the process's last stderr lines a failure hands back."""

SESSION = "vis-lang-clojure"
"""Owner the library files its REPLs under."""

RESTARTABLE = frozenset({"ping", "format", "lint"})
"""Verbs a fresh process may be asked again when one died before answering.

Each of them reads or rewrites files and runs none of the project's own code,
so a repeat costs a boot and nothing else. `test` and the REPL verbs run that
code, and asking twice could run it twice."""


class ClojureError(RuntimeError):
    """The Clojure side refused a call, with the reason it gave."""


class ClojureStopped(ClojureError):
    """The process died before it answered, so there is no answer to report."""


def approved_program(name):
    """The absolute path of an executable that Vis reviewed at installation."""
    return json.loads(os.environ.get("VIS_EXTENSION_EXECUTABLES", "{}")).get(name)


def boot_directory():
    """Where the library's classpath is resolved — never the project.

    A package worker uses its writable scratch. Other hosts use the Vis state
    directory.

    Returns:
        A stable directory, created when it is missing. Nothing writes a
        `deps.edn` there, so a resolution run in it sees only the library
        coordinate. Its `.cpcache` makes every later boot a cache read instead
        of a download.
    """
    if approved_program("java"):
        base = session_scratch()
        if not base:
            raise ClojureError(
                "Vis did not provide writable scratch for the Clojure worker."
            )
    else:
        base = os.environ.get("VIS_HOME", "").strip() or os.path.join(
            os.path.expanduser("~"), ".vis"
        )
    directory = os.path.join(base, "lang", "vis-lang-clojure", LIBRARY_VERSION)
    os.makedirs(directory, exist_ok=True)
    return directory


def maven_repository():
    """The Maven repository a confined run shares with the person's own tools.

    Package workers keep their cache in writable scratch. Other hosts use
    `MAVEN_LOCAL_REPO`, or `~/.m2/repository` when it is not set.

    Returns:
        The repository directory.
    """
    if approved_program("java"):
        return os.path.join(boot_directory(), "maven")
    override = os.environ.get("MAVEN_LOCAL_REPO", "").strip()
    return override or os.path.join(os.path.expanduser("~"), ".m2", "repository")


def git_libraries():
    """Where dependencies fetched from git are cached, shared for that reason.

    Returns:
        The worker cache, `GITLIBS`, or the ordinary `~/.gitlibs`.
    """
    if approved_program("java"):
        return os.path.join(boot_directory(), "gitlibs")
    override = os.environ.get("GITLIBS", "").strip()
    return override or os.path.join(os.path.expanduser("~"), ".gitlibs")


def user_configuration():
    """The person's own tools.deps configuration, found the way the CLI finds it.

    `CLJ_CONFIG` names it when a machine keeps it elsewhere. Otherwise it is
    `$XDG_CONFIG_HOME/clojure` when that variable is set, as is usual on Linux.
    In all other cases it is `~/.clojure`. The `clojure` command uses the same
    order, so a run started here reads the same configuration as the person's
    own terminal.

    Returns:
        The configuration directory, whether or not it exists.
    """
    override = os.environ.get("CLJ_CONFIG", "").strip()
    if override:
        return override
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return os.path.join(xdg, "clojure")
    return os.path.join(os.path.expanduser("~"), ".clojure")


def shared_paths():
    """Paths outside the session that every Clojure run shares with the person.

    A confined child can write only to its workspace and to Vis' own state
    directory. The shared caches and the person's Clojure configuration are
    outside both. The extension declares exactly those directories as read-write
    grants. Vis gives them only to this extension's own processes. The jail
    still refuses everything else. A configuration directory that does not exist
    is left out. A machine without one needs no grant, and the run reads the
    project's own `deps.edn` as before.

    Returns:
        The directories to grant, as a tuple.
    """
    if approved_program("java"):
        return ()
    configuration = user_configuration()
    if os.path.isdir(configuration):
        return (maven_repository(), git_libraries(), configuration)
    return (maven_repository(), git_libraries())


def session_scratch():
    """The session scratch directory, if Vis supplies one for this call."""
    name = "VIS_SESSION_TMPDIR"
    return call_env().get(name, os.environ.get(name))


def boot_environment(boot):
    """Everything the Clojure CLI writes while it resolves.

    Its own configuration and classpath cache live in the boot directory. As a
    result, the Clojure setup around a project decides nothing about the tools.
    A confined run can also write there, but not in `$HOME`. Downloaded
    artifacts are different, because a coordinate names exactly one file. They
    go to the shared caches that the run is granted.

    Args:
        boot: The boot directory.

    Returns:
        The environment delta for the resolution run.
    """
    environment = {
        "CLJ_CONFIG": os.path.join(boot, "config"),
        "CLJ_CACHE": os.path.join(boot, "cpcache"),
        "GITLIBS": git_libraries(),
        jail.REPOSITORY_VARIABLE: maven_repository(),
    }
    if scratch := session_scratch():
        environment.update(VIS_SESSION_TMPDIR=scratch, TMPDIR=scratch)
    # The Clojure CLI and each REPL and test run that it starts use the same JDK.
    try:
        environment["JAVA_CMD"] = java_command()
    except ToolMissing:
        pass
    return environment


def project_environment(boot):
    """The environment of the process that serves ONE project.

    Its classpath cache stays where the boot run keeps one, so a confined run
    always has a place to write it. Its CONFIGURATION, however, is the person's
    own. The REPLs and test runs that this process starts resolve the same
    aliases as the person's terminal. This includes aliases that a cross-project
    `deps.edn` defines. That directory is granted to the run, so a confined run
    can reach it too.

    Args:
        boot: The boot directory.

    The idle limit of every language runtime reaches the library as its own
    two limits: a REPL stops when no eval or test used it for that long, and the
    process ends when no request came for that long and no REPL is live.

    Returns:
        The environment delta for the project's process.
    """
    idle_s = max(0, int(runtime.IDLE_LIMIT_S))
    return {
        **boot_environment(boot),
        "CLJ_CONFIG": os.path.join(boot, "config")
        if approved_program("java")
        else user_configuration(),
        "VIS_LANG_CLOJURE_IDLE_MINUTES": str(-(-idle_s // 60)),
        "VIS_CLJ_REPL_IDLE_MS": str(idle_s * 1000),
    }


MACOS_STUB = "/usr/bin/java"
"""The `java` that macOS has without a JDK."""

MACOS_JDK_DIRECTORIES = (
    "/Library/Java/JavaVirtualMachines",
    "~/Library/Java/JavaVirtualMachines",
)
"""Where the macOS `/usr/bin/java` stub looks for a JDK."""


def _is_macos_stub(java):
    """Whether `java` is the macOS `/usr/bin/java` stub with no JDK to run.

    An app that Finder opens has only the system directories on PATH. There the
    stub is the only `java`, and without a JDK it only prints an error.
    """
    stub = os.path.realpath(MACOS_STUB)
    if sys.platform != "darwin" or os.path.realpath(java) != stub:
        return False
    for directory in MACOS_JDK_DIRECTORIES:
        directory = os.path.expanduser(directory)
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        for name in names:
            if os.access(
                os.path.join(directory, name, "Contents", "Home", "bin", "java"),
                os.X_OK,
            ):
                return False
    return True


def _sdkman_java():
    """The `current` JDK of SDKMAN, or None."""
    candidates = os.environ.get("SDKMAN_CANDIDATES_DIR", "").strip() or os.path.join(
        os.environ.get("SDKMAN_DIR", "").strip() or os.path.expanduser("~/.sdkman"),
        "candidates",
    )
    java = os.path.join(candidates, "java", "current", "bin", "java")
    return java if os.access(java, os.X_OK) else None


def java_command():
    """The JVM that runs the library and the Clojure CLI.

    The order is the order of the Clojure CLI: `JAVA_CMD`, `JAVA_HOME`, then
    PATH. When PATH has no JDK, the `current` JDK of SDKMAN runs. A shell profile
    puts SDKMAN on PATH, and an app that Finder opens reads no profile.

    Raises:
        ToolMissing: There is no JDK to run.
    """
    if java := approved_program("java"):
        return java
    command = os.environ.get("JAVA_CMD", "").strip()
    if command:
        found = shutil.which(command)
        if found:
            return found
    home = os.environ.get("JAVA_HOME", "").strip()
    if home:
        java = os.path.join(home, "bin", "java")
        if os.access(java, os.X_OK):
            return java
    java = shutil.which("java")
    if java and not _is_macos_stub(java):
        return java
    java = _sdkman_java()
    if java:
        return java
    raise ToolMissing("java is not on PATH. Install a JDK, or point JAVA_HOME at one.")


def _covers(path, protected):
    """Whether `path` is `protected` or one of its parent directories."""
    return protected == path or protected.startswith(path.rstrip(os.sep) + os.sep)


def grantable(paths, *, existing=True):
    """The paths of `paths` that the host accepts as grants, in order, once each.

    The host refuses a grant whose resolved path is the filesystem root, or that
    contains the home directory or the Vis home. Such a grant would stop the
    extension from registering, so it is left out here. Relative paths are left
    out too.

    Args:
        paths: Candidate paths.
        existing: Leave out paths that do not exist. A cache that a tool creates
            later needs its grant before it exists.

    Returns:
        The kept paths, as declared, as a tuple.
    """
    home = os.path.realpath(os.path.expanduser("~"))
    vis_home = os.path.realpath(
        os.environ.get("VIS_HOME", "").strip() or os.path.join(home, ".vis")
    )
    kept = []
    for path in paths:
        if not path or not os.path.isabs(path):
            continue
        if existing and not os.path.exists(path):
            continue
        declared = os.path.normpath(path)
        resolved = os.path.realpath(declared)
        if os.path.dirname(resolved) == resolved:
            continue
        if _covers(resolved, home) or _covers(resolved, vis_home):
            continue
        if declared not in kept:
            kept.append(declared)
    return tuple(kept)


def toolchain_paths():
    """The JDK and the Clojure CLI that a confined run executes.

    A jailed child reads only the system directories, its workspace and the
    directories that it is granted. A JDK from SDKMAN lives under the home
    directory, behind a `current` link. The jail follows a link only when it may
    read the link itself. So each program is kept as found and as its links
    resolve. A JDK is kept as its whole home, the directory with its `release`
    file, because the JVM loads its libraries from there. The Clojure CLI is kept
    with the `lib/clojure` directory that holds its own jar.

    Returns:
        The paths to grant read access to, as a tuple.
    """
    java = approved_program("java")
    clojure = approved_program("clojure")
    if java and clojure:
        # The worker cannot inspect these directories. The receipt gives real
        # executable paths, including Homebrew's versioned install directory.
        prefix = os.path.dirname(os.path.dirname(clojure))
        library = (
            prefix
            if "/Cellar/clojure/" in prefix
            else os.path.join(prefix, "lib", "clojure")
        )
        jdk = os.path.dirname(os.path.dirname(java))
        return grantable((java, jdk, clojure, library), existing=False)
    found = []
    try:
        java = java_command()
    except ToolMissing:
        java = None
    if java:
        for path in (os.path.abspath(java), os.path.realpath(java)):
            found.append(path)
            jdk = os.path.dirname(os.path.dirname(path))
            if os.path.isfile(os.path.join(jdk, "release")):
                found.append(jdk)
    clojure = shutil.which("clojure")
    if clojure:
        for path in (os.path.abspath(clojure), os.path.realpath(clojure)):
            found.append(path)
            library = os.path.join(
                os.path.dirname(os.path.dirname(path)), "lib", "clojure"
            )
            if os.path.isdir(library):
                found.append(library)
    return grantable(found)


_CLASSPATH = None
_CLASSPATH_LOCK = threading.Lock()


def library_classpath(refresh=False):
    """The released library's classpath, resolved once per run.

    The Clojure CLI reads the `deps.edn` of the directory it runs in and merges
    it into what it resolves. Resolving HERE, in `boot_directory` instead of the
    project, is what keeps a project's own dependencies out of the library's
    classpath.

    Args:
        refresh: Resolve again instead of answering the memoized classpath.

    Returns:
        The classpath the library runs on.

    Raises:
        ClojureError: Resolution failed. The message includes its output.
        ToolMissing: The Clojure CLI is not installed.
        ToolTimeout: Resolution took longer than `BOOT_TIMEOUT_S`.
    """
    global _CLASSPATH
    with _CLASSPATH_LOCK:
        if _CLASSPATH and not refresh:
            return _CLASSPATH
        clojure = approved_program("clojure") or tool_path(
            "clojure", "Install it from https://clojure.org/guides/install_clojure."
        )
        boot = boot_directory()
        coordinate = (
            f'{{:deps {{com.blockether/vis-lang-clojure {{:mvn/version "{LIBRARY_VERSION}"}}}}'
            f' :mvn/local-repo "{maven_repository()}"}}'
        )
        _LOG.info(
            f"vis-lang-clojure: library classpath resolution started version={LIBRARY_VERSION}",
        )
        try:
            done = run(
                jail.prepared((clojure, "-Sdeps", coordinate, "-Spath"), boot),
                cwd=boot,
                env=boot_environment(boot),
                timeout_s=BOOT_TIMEOUT_S,
                read_write=[boot] if approved_program("java") else (),
            )
        except ToolTimeout:
            _LOG.warning(
                f"vis-lang-clojure: library classpath resolution status=timeout timeout_s={BOOT_TIMEOUT_S:g}",
            )
            raise
        lines = [line.strip() for line in done.out.splitlines() if line.strip()]
        if not done.is_ok or not lines:
            said = (done.err or done.out).strip()
            mentions_403 = "true" if re.search(r"(?<!\d)403(?!\d)", said) else "false"
            _LOG.warning(
                "vis-lang-clojure: library classpath resolution "
                f"status=failed exit_code={done.exit_code} duration_ms={done.duration_ms} output_mentions_403={mentions_403}",
            )
            message = (
                f"could not resolve com.blockether/vis-lang-clojure {LIBRARY_VERSION}"
            )
            raise ClojureError(f"{message}\n{said}" if said else message)
        _CLASSPATH = lines[-1]
        _LOG.info(
            f"vis-lang-clojure: library classpath resolution status=ok duration_ms={done.duration_ms}",
        )
        return _CLASSPATH


def boot_command():
    """The command that starts the library.

    The library runs on its OWN classpath, resolved outside the project. The
    process itself still runs IN the project directory. So a project's
    `deps.edn` decides nothing about the tools. An older Clojure, a pinned older
    clj-kondo or a dependency that only the project's own repository serves
    cannot break them. The project keeps its dependencies where they belong: in
    the nREPL and the test runs that the library starts for it.

    Returns:
        Program and arguments. `VIS_LANG_CLOJURE_COMMAND` replaces the whole
        command, so you can run a checkout instead of the release. An override
        brings its own classpath and runs as written.

    Raises:
        ClojureError: The library's classpath could not be resolved.
        ToolMissing: The Clojure CLI or a JDK is not installed.
        ToolTimeout: Resolution outlasted `BOOT_TIMEOUT_S`.
    """
    boot = boot_directory()
    override = os.environ.get("VIS_LANG_CLOJURE_COMMAND", "").strip()
    if override:
        return jail.prepared(tuple(shlex.split(override)), boot)
    scratch = session_scratch()
    temp_option = (f"-Djava.io.tmpdir={scratch}",) if scratch else ()
    return jail.prepared(
        (
            java_command(),
            *temp_option,
            "-cp",
            library_classpath(),
            "-Dclojure.main.report=stderr",
            "clojure.main",
            "-m",
            MAIN,
        ),
        boot,
    )


def shell_id(root):
    """The shell id of the process that serves `root`.

    The id keeps the process across a sandbox restart: the next process that
    loads this extension attaches to it, with every REPL it owns.
    """
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:12]
    return f"vis-lang-clojure-{digest}"


class Process:
    """One live Clojure process, serving one project directory."""

    def __init__(self, root, command):
        self.root = str(root)
        self.command = tuple(command)
        self.ids = itertools.count(1)
        # A kept process can still hold answers to an earlier Python process's
        # calls, so every id carries a prefix of this object's own.
        self.prefix = secrets.token_hex(4)
        # Calls in one lane wait for each other. Until the greeting names the
        # lanes, and for a library that names none, every verb shares one lock.
        self.lock = threading.Lock()
        self.lanes = {}
        # The process serves ONE project, and it resolves that project's own
        # dependencies for the test runs and REPLs it starts. The declared grants
        # give it the shared caches and the person's own Clojure configuration.
        boot = boot_directory()
        self.live = runtime.start(
            self.command,
            cwd=self.root,
            env=project_environment(boot),
            name="clojure",
            shell_id=shell_id(self.root),
            read_write=[boot] if approved_program("java") else (),
        )

    @property
    def is_running(self):
        """Whether the process is still alive."""
        return self.live.is_running

    def tail(self):
        """The last lines the process wrote for itself."""
        return "\n".join(self.live.log_tail(STDERR_TAIL_LINES))

    def call(self, request, timeout_s=DEFAULT_TIMEOUT_S):
        """Send one request and wait for the answer to that request.

        Calls in one lane run one at a time, and calls in different lanes run at
        the same time, so a lint or a format does not wait for a test run. A call
        waits at most `timeout_s` for the call before it in its lane to finish,
        and then at most `timeout_s` for its own answer, so a short call never
        waits out a long test run.

        Args:
            request: Verb and its argument, without the framing keys.
            timeout_s: Seconds to wait for the process, and again for the answer.

        Returns:
            The answer map, whether it reports success or failure.

        Raises:
            ClojureError: The process stopped before answering.
            ToolTimeout: The lane stayed busy, or no answer came in time.
        """
        lock = self.lanes.get(str(request.get("verb")), self.lock)
        if not lock.acquire(timeout=timeout_s):
            raise ToolTimeout(
                f"{MAIN} stayed busy with another call for {timeout_s:g}s"
            )
        try:
            wanted = f"{self.prefix}-{next(self.ids)}"
            payload = dict(request, id=wanted, root=self.root, session=SESSION)
            try:
                # An answer to a call that timed out earlier is no longer
                # wanted, so this waits for the id it just sent.
                return self.live.request(payload, timeout_s, wants=wanted)
            except RuntimeGone as exc:
                raise ClojureStopped(self._stopped()) from exc
            except TimeoutError as exc:
                raise ToolTimeout(
                    f"{MAIN} did not answer within {timeout_s:g}s"
                ) from exc
        finally:
            lock.release()

    def greet(self):
        """Ping the process, and learn the lane of each verb.

        Each lane gets its own lock. A library that names no lanes keeps one
        shared lock, so it answers one call at a time.

        Raises:
            ClojureError: The process stopped before answering.
            ToolTimeout: No answer came within `BOOT_TIMEOUT_S`.
        """
        answer = self.call({"verb": "ping", "arg": {}}, BOOT_TIMEOUT_S)
        result = answer.get("result")
        named = result.get("lanes") if isinstance(result, dict) else None
        if not isinstance(named, dict):
            return
        locks = {}
        self.lanes = {
            str(verb): locks.setdefault(str(lane), threading.Lock())
            for verb, lane in named.items()
        }

    def stop(self):
        """End the process, and with it every REPL it owns."""
        self.live.stop()

    def detach(self):
        """Leave the process and its REPLs running for the next Python process."""
        self.live.detach()

    def _stopped(self):
        tail = self.tail()
        said = f"\n{tail}" if tail else ""
        return f"the Clojure process for {self.root} stopped before answering{said}"


_PROCESSES = {}
_PROCESSES_LOCK = threading.Lock()


def call(verb, arg=None, *, root, op="", timeout_s=DEFAULT_TIMEOUT_S):
    """Run one verb in the process serving `root`.

    Args:
        verb: `format`, `lint`, `test`, `repl-eval`, `repl` or `ping`.
        arg: The verb's own argument.
        root: Project directory the call is about.
        op: REPL lifecycle op, for the `repl` verb.
        timeout_s: Seconds to wait for the answer.

    Returns:
        The result the library reported.

    Raises:
        ClojureError: The library refused the call, or its process stopped.
        ToolMissing: The Clojure CLI is not installed.
        ToolTimeout: The deadline passed with no answer.
    """
    request = {"verb": verb, "arg": {} if arg is None else arg}
    if op:
        request["op"] = op
    try:
        answer = process_for(root).call(request, timeout_s)
    except ClojureStopped:
        if verb not in RESTARTABLE:
            raise
        # A process can be killed while it works: a sandbox reclaiming the
        # process tree of the call that spawned it, or a machine short of
        # memory picking the JVM. For these verbs a fresh process is asked the
        # same thing once more instead of handing back a failure nobody caused.
        answer = process_for(root).call(request, timeout_s)
    if answer.get("ok"):
        return answer.get("result")
    failure = answer.get("error") or {}
    message = failure.get("message") or f"{verb} failed"
    hint = failure.get("hint")
    raise ClojureError(f"{message} — {hint}" if hint else message)


def process_for(root):
    """The live process for `root`, started and greeted when there is none."""
    directory = str(root)
    with _PROCESSES_LOCK:
        live = _PROCESSES.get(directory)
        if live and live.is_running:
            return live
        started = Process(directory, boot_command())
        _PROCESSES[directory] = started
    try:
        started.greet()
    except (ClojureError, ToolTimeout) as exc:
        stop(directory)
        raise ClojureError(
            f"vis-lang-clojure did not start in {directory}: {exc}"
        ) from exc
    return started


def serves(root):
    """True when a live process serves `root`. It never starts one.

    A process kept from before a sandbox restart counts. The next call attaches
    to it.
    """
    with _PROCESSES_LOCK:
        live = _PROCESSES.get(str(root))
    if live is not None:
        return live.is_running
    try:
        kept = attach_shell(shell_id(root))
    except Exception:
        return False
    return kept.poll() is None


def served():
    """The project directories that a live process of this Python serves."""
    with _PROCESSES_LOCK:
        return sorted(root for root, live in _PROCESSES.items() if live.is_running)


def stop(root):
    """Stop the process serving `root`. Safe when there is none."""
    with _PROCESSES_LOCK:
        live = _PROCESSES.pop(str(root), None)
    if live:
        live.stop()


def stop_all():
    """Stop every process this extension started."""
    with _PROCESSES_LOCK:
        live = list(_PROCESSES.values())
        _PROCESSES.clear()
    for process in live:
        process.stop()


def detach_all():
    """Leave every process running, kept for the next Python process.

    A sandbox restart ends this Python process. The REPLs live on, and the next
    call attaches to them. `stop` and the end of the session stop them.
    """
    with _PROCESSES_LOCK:
        live = list(_PROCESSES.values())
        _PROCESSES.clear()
    for process in live:
        process.detach()


atexit.register(detach_all)
