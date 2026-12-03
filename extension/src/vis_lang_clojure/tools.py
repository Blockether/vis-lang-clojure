"""The Clojure tools this extension exports.

Ordinary Python: every method takes plain arguments and returns a contract
result from `vis_lang_interface`. The same calls work in a script, in a test and
from Vis. The Clojure library does the work itself, one JSON request away. The
syntax check is the exception: `reader` reads source in Python, without a JVM.
The same reader checks the delimiters of code before the REPL evaluates it.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated

from vis_lang_interface import (
    PATH_ALIASES,
    CoverageGap,
    CoverageResult,
    Diagnostic,
    FileCoverage,
    FormatResult,
    LintResult,
    ReplResult,
    ReplSession,
    SyntaxResult,
    TestFailure,
    TestResult,
    aliased,
    call_env,
    line_changes,
    project_root,
    string_list,
)

from vis_lang_clojure import bridge, reader, repair

LANGUAGE = "clojure"
# Most UTF-16 units of earlier reads `_check_syntax` keeps to read changes only.
MOST_KEPT_UNITS = 64_000_000

MARKERS = (
    "deps.edn",
    "project.clj",
    "shadow-cljs.edn",
    "bb.edn",
    "build.boot",
    ".git",
)

# The reader names unbalanced delimiters with these messages. The REPL decides
# about other problems itself: it reads `#=` and record literals.
UNBALANCED = ("EOF while reading", "Unmatched delimiter")

LEVELS = ("error", "warning", "info")

# The files the reader checks: Clojure, ClojureScript, shared, Babashka and EDN.
SYNTAX_SUFFIXES = (".clj", ".cljs", ".cljc", ".cljx", ".bb", ".edn")

# Seconds a running evaluation waits to show its code formatted. The evaluation
# formats the same code again at its end, so the wait is not lost.
SHOWN_FORMAT_TIMEOUT_S = 10.0

# Most seconds of a test call that the Clojure side keeps to stop the run and
# answer with its output, so the caller gets the timeout result and not a bare wait.
TEST_ANSWER_MARGIN_S = 15.0


def _has_repl(root):
    """True when the live process for `root` runs a REPL. It never starts one."""
    if not bridge.serves(root):
        return False
    return bridge.call("repl", {}, root=root, op="status").get("status") == "up"


def _home(path):
    """`path` with the home directory spelled `~`."""
    home = str(Path.home())
    return "~" + path[len(home) :] if path.startswith(home) else path


def _root(cwd, paths=(), workspace_root=Path.cwd):
    """Find the nearest Clojure project in the current session working copy."""
    start = Path(cwd or (paths[0] if paths else ".")).expanduser()
    named = start if start.is_absolute() else Path(workspace_root()) / start
    return str(project_root(named, MARKERS))


def _diagnostic(finding):
    """One clj-kondo or compiler finding as a contract `Diagnostic`."""
    level = str(finding.get("level") or "warning")
    return Diagnostic(
        str(finding.get("file") or ""),
        int(finding.get("row") or 0),
        int(finding.get("col") or 0),
        level if level in LEVELS else "warning",
        str(finding.get("message") or ""),
        str(finding.get("type") or finding.get("provider") or ""),
    )


class _Reads:
    """The last reads of each file, so that the next check reads only its changes.

    For each file it keeps the last read and, when that one stopped early, the
    last read to the end too. A fix usually brings a file back near its last
    clean version, so a check after a fix starts from that one.
    """

    def __init__(self, most_units):
        self.most_units = most_units
        self.units = 0
        self.reads = {}
        self.lock = threading.Lock()

    def check(self, key, text):
        """`reader.check` of `text`, from the last read of `key` that fits best."""
        with self.lock:
            kept = self.reads.get(key, ())
        previous = next((read for read in reversed(kept) if read.is_clean), None)
        checked = reader.check(text, previous or (kept[-1] if kept else None))
        clean = checked if checked.is_clean else previous
        with self.lock:
            # The oldest file goes first. Another thread can have kept one too.
            self._drop(key)
            self.reads[key] = (
                (clean, checked)
                if clean is not None and clean is not checked
                else (checked,)
            )
            self.units += sum(len(read.units) for read in self.reads[key])
            while self.units > self.most_units and self.reads:
                self._drop(next(iter(self.reads)))
        return checked

    def _drop(self, key):
        for read in self.reads.pop(key, ()):
            self.units -= len(read.units)


_READS = _Reads(MOST_KEPT_UNITS)


def _check_syntax(sources, root):
    """Read each text in `sources` with the Python port of Clojure's reader.

    This is the check a `SyntaxGuard` runs. `sources` maps a path, spelled the
    way the result names it, to the text to read. Nothing is read from disk and no
    JVM starts. Each text that does not read gives one error: where the reader
    stopped, as `reader.problem` reports it. A file read before under `root` is
    read again only from its first changed top-level form.
    """
    texts = {str(path): str(text) for path, text in dict(sources).items()}
    problems = []
    for path in sorted(texts):
        found = _READS.check((str(root), path), texts[path]).problem
        if found is not None:
            problems.append(
                Diagnostic(path, found.line, found.column, "error", found.message)
            )
    return SyntaxResult.of(LANGUAGE, tuple(problems), len(texts))


def _failure(fault):
    """One failing test as a contract `TestFailure`."""
    name = str(fault.get("test") or fault.get("ns") or "")
    return TestFailure(
        name,
        str(fault.get("file") or ""),
        int(fault.get("line") or 0),
        str(fault.get("message") or ""),
    )


def _gap(one):
    """A library coverage gap as a contract `CoverageGap`."""
    line = int(one.get("line") or 0)
    return CoverageGap(
        line,
        int(one.get("end_line") or line),
        str(one.get("kind") or "expression"),
        str(one.get("detail") or ""),
    )


def _coverage(measured, root):
    """A library coverage answer as a contract `CoverageResult`, or None without one."""
    if not measured or measured.get("error"):
        return None
    files = tuple(
        FileCoverage(
            str(one.get("path") or ""),
            int(one.get("covered") or 0),
            int(one.get("total") or 0),
            branches_covered=int(one.get("branches_covered") or 0),
            branches_total=int(one.get("branches_total") or 0),
            gaps=tuple(_gap(gap) for gap in one.get("gaps") or ()),
        )
        for one in measured.get("files") or ()
    )
    report = str(measured.get("report") or "")
    return CoverageResult.of(
        LANGUAGE,
        str(measured.get("unit") or "expressions"),
        files,
        report=str(Path(root) / report) if report else "",
    )


def _test_result(result, elapsed, root=""):
    """A library test answer as a contract `TestResult`, with its coverage when measured."""
    failures = tuple(_failure(one) for one in result.get("failures") or ())
    total = int(result.get("total") or result.get("selected") or 0)
    skipped = int(result.get("skipped") or 0)
    failed = int(result.get("fail") or 0)
    output = str(result.get("output") or "")
    error = str(result.get("error") or "")
    if error and error not in output:
        output = f"{error}\n\n{output}" if output else error
    # A run that stopped with an error before any test ran is a setup error,
    # not one failed test: raise why, with the runner's own output. A run that
    # timed out stays a red result, because its tests started.
    if error and not (total or failed or failures or result.get("timed_out")):
        raise bridge.ClojureError(output)
    # A runner can fail without leaving countable failures — a compile error,
    # a non-zero exit. Its own verdict decides, so a red run never reads green.
    if not result.get("is_pass") and not failed:
        failed = max(len(failures), 1)
    measured = result.get("coverage")
    coverage = _coverage(measured, root)
    if measured is not None and coverage is None:
        # The tests ran but recorded no coverage: keep their result, say why.
        why = (measured or {}).get("error") or "the library returned no coverage"
        output = f"{output}\n\nNo coverage: {why}" if output else f"No coverage: {why}"
    return TestResult.of(
        LANGUAGE,
        total=max(total, failed),
        # Skipped tests never ran, so `total` already leaves them out.
        passed=max(total, failed) - failed,
        failed=failed,
        skipped=skipped,
        duration_ms=elapsed,
        failures=failures,
        output=output,
        coverage=coverage,
    )


def _session(result, directory):
    """A REPL lifecycle result as a contract `ReplSession`, its detail in plain words."""
    is_running = result.get("status") == "up"
    happened = str(result.get("result") or "")
    if happened == "status":
        happened = "running" if is_running else "not running"
    detail = [happened.replace("-", " ")]
    if result.get("port"):
        detail.append(f"port {result['port']}")
    if result.get("pid"):
        detail.append(f"pid {result['pid']}")
    if result.get("message"):
        detail.append(str(result["message"]))
    if result.get("status") == "starting" and result.get("log"):
        detail.append(f"log {result['log']}")
    failure = result.get("last_failure")
    if failure and not is_running:
        code = failure.get("exit")
        detail.append(
            "last start failed" + (f" (exit {code})" if code is not None else "")
        )
    words = " · ".join(part for part in detail if part)
    if failure and not is_running:
        words = "\n".join([words, *_log_lines(failure)])
    return ReplSession(
        LANGUAGE,
        str(result.get("id") or directory),
        str(result.get("cwd") or directory),
        tuple(str(part) for part in result.get("cmd") or ()),
        is_running,
        words,
    )


def _log_lines(fields):
    """Where the launcher log is, then its last lines."""
    lines = [f"Log: {fields['log']}"] if fields.get("log") else []
    tail = fields.get("log_tail")
    if tail:
        lines.append("Last output of the launcher:")
        lines.extend(str(line) for line in tail)
    return lines


def _start_failure(result):
    """The error text of a failed REPL start: the cause, the command and the log."""
    lines = [str(result.get("message") or "The nREPL did not start.")]
    command = result.get("cmd")
    if command:
        lines.append(f"Command: {' '.join(str(part) for part in command)}")
    return "\n".join([*lines, *_log_lines(result)])


def _refused(code, problem, why, root):
    """The answer for code the REPL did not get: where it stops reading, and why."""
    status = {}
    if bridge.serves(root):
        status = bridge.call("repl", {}, root=root, op="status")
    session = _session(status, root)
    return ReplResult(
        LANGUAGE,
        session.id,
        "",
        "",
        f"Line {problem.line}, column {problem.column}: {problem.message}. "
        "The code was not evaluated.\n"
        f"No safe repair exists: {why}.\n"
        "Balance the delimiters, then evaluate again.",
        0,
        session.is_running,
        code,
    )


class ClojureTools:
    """Format, lint, syntax-check and test Clojure, and evaluate in a project nREPL."""

    def __init__(self, *, workspace_root=Path.cwd):
        """Keep a live root provider. Hosted tools receive the SDK function."""
        self._workspace_root = workspace_root

    def _root(self, cwd, paths=()):
        return _root(cwd, paths, self._workspace_root)

    def _eval_root(self, cwd):
        """The project an evaluation runs in.

        A REPL lives in the process of its own project. A call without `cwd`
        uses the workspace project. When that project has no REPL and exactly
        one other project has one, the evaluation runs there.
        """
        root = self._root(cwd)
        if cwd or _has_repl(root):
            return root
        others = [one for one in bridge.served() if one != root and _has_repl(one)]
        if len(others) > 1:
            names = ", ".join(_home(one) for one in others)
            raise bridge.ClojureError(
                f"no REPL running in {_home(root)}; REPLs run in {names} — "
                "pass cwd to choose one"
            )
        return others[0] if others else root

    def _shown_code(self, code, cwd=""):
        """`code` in the layout that the result of its evaluation shows.

        Only a live process formats it, so showing a call never starts a JVM.
        Without one, the code comes back as written.
        """
        root = self._root(cwd)
        if not code.strip() or not bridge.serves(root):
            return code
        result = bridge.call(
            "format", {"code": code}, root=root, timeout_s=SHOWN_FORMAT_TIMEOUT_S
        )
        return str(result.get("text") or code).rstrip()

    def format_code(
        self,
        paths: Annotated[Sequence[str], "Files or directories to format."] = (),
        *,
        source: Annotated[str | None, "Format this text instead of files."] = None,
        cwd: Annotated[
            str, "Base directory for paths; defaults to the workspace."
        ] = "",
        is_written: Annotated[bool, "Rewrite the files that differ."] = False,
    ) -> FormatResult:
        """Format Clojure with zprint, or cljfmt when the project has no zprint config.

        Give paths or source, not both. With source, no file changes. With paths,
        the result lists the files that differ, and is_written rewrites them.
        Give a directory to format the Clojure files in it and its subdirectories.
        """
        paths = string_list(paths)
        if bool(paths) == (source is not None):
            raise ValueError("format_code requires paths or source, not both")
        if source is not None and is_written:
            raise ValueError("is_written requires paths")
        if any(not path.strip() for path in paths):
            raise ValueError("format_code paths must not be blank")
        base = (Path(self._workspace_root()) / Path(cwd or ".").expanduser()).resolve()
        named = [base / Path(path).expanduser() for path in paths]
        root = self._root(str(base) if cwd or not named else "", named)
        if source is not None:
            result = bridge.call("format", {"code": source}, root=root)
            text = str(result.get("text") or "")
            added, removed = line_changes(source, text)
            return FormatResult(LANGUAGE, (), (), text, False, added, removed)
        targets = [
            str(path.relative_to(root)) if path.is_relative_to(root) else str(path)
            for path in named
        ]
        result = bridge.call(
            "format", {"paths": targets, "write": is_written}, root=root
        )
        files = result.get("files") or ()
        changed = [one for one in files if one.get("changed")]
        counts = [line_changes(one["before"], one["after"]) for one in changed]
        return FormatResult(
            LANGUAGE,
            tuple(str(one.get("path")) for one in changed),
            tuple(str(one.get("path")) for one in files if not one.get("changed")),
            "",
            any(one.get("wrote") for one in changed),
            sum(added for added, _ in counts),
            sum(removed for _, removed in counts),
        )

    @aliased(**PATH_ALIASES, code="source")
    def lint_code(
        self,
        paths: Annotated[Sequence[str], "Files or directories to lint."] = (),
        *,
        source: Annotated[str, "Lint this text instead of files."] = "",
        cwd: Annotated[str, "Project directory; inferred from paths when empty."] = "",
    ) -> LintResult:
        """Lint Clojure with clj-kondo, plus the compiler's reflection warnings.

        Findings keep clj-kondo's own rule names. Reflection and boxed-math
        warnings only exist while code is compiled, so the code being linted is
        compiled in a namespace that is thrown away afterwards. With no paths
        and no source, the project's own source roots are linted.
        """
        paths = string_list(paths)
        root = self._root(cwd, paths)
        arg = {"code": source} if source else ({"paths": list(paths)} if paths else {})
        result = bridge.call("lint", arg, root=root)
        findings = tuple(_diagnostic(one) for one in result.get("findings") or ())
        return LintResult.of(LANGUAGE, findings, result.get("files") or 0)

    @aliased(
        **PATH_ALIASES,
        namespace="namespaces",
        ns="namespaces",
        var="vars",
        alias="aliases",
        prefix="prefixes",
    )
    def run_tests(
        self,
        paths: Annotated[Sequence[str], "Test files, directories or namespaces."] = (),
        *,
        cwd: Annotated[str, "Project directory; inferred from paths when empty."] = "",
        include: Annotated[
            Sequence[str], "Run only tests carrying these metadata keys."
        ] = (),
        exclude: Annotated[
            Sequence[str], "Skip tests carrying these metadata keys."
        ] = (),
        namespaces: Annotated[Sequence[str], "Test namespaces to run."] = (),
        vars: Annotated[Sequence[str], "Individual test names to run."] = (),
        aliases: Annotated[Sequence[str], "deps.edn aliases to run under."] = (),
        build: Annotated[str, "shadow-cljs build, for ClojureScript tests."] = "",
        coverage: Annotated[
            bool, "Also measure coverage: expressions, branches and gaps."
        ] = False,
        prefixes: Annotated[
            Sequence[str],
            "Namespace prefixes to measure; the project's source namespaces by default.",
        ] = (),
        timeout_s: Annotated[int, "Seconds before the run is abandoned."] = 900,
    ) -> TestResult:
        """Run the project's own tests, Lazytest or clojure.test, JVM or ClojureScript.

        The project's test command runs in a clean JVM, unless this session
        already has a REPL for the project, which is reused. The command can
        use the Cognitect test-runner, Kaocha or Lazytest. Selecting a source
        file runs its test namespace. A selection that spans both runtimes is
        refused rather than silently trimmed. Counts are tests, not assertions.

        With `coverage=True`, the tests run once in a clean JVM under the
        ClojureStorm compiler and Clofidence, never in a live REPL. This needs
        a deps.edn Lazytest runner and JVM tests. The result's `coverage` gives
        each file's covered expressions and branches, and its gaps: the code
        and the branches that never ran. The run also writes
        `target/coverage/clofidence.json`, which `graphify crap` reads.

        The tests get the variables that a `before` op hook on `clj.run_tests`
        adds with `hooks.env`. A live REPL is reused only when it was started
        with the same variables; otherwise the tests run in a clean JVM.
        """
        paths = string_list(paths)
        root = self._root(cwd, paths)
        arg = {}
        if paths:
            arg["paths"] = list(paths)
        listed = {
            "include": include,
            "exclude": exclude,
            "namespaces": namespaces,
            "vars": vars,
            "aliases": aliases,
        }
        for key, value in listed.items():
            if value:
                arg[key] = list(string_list(value))
        if build:
            arg["build"] = build
        if coverage:
            arg["coverage"] = {"prefixes": list(string_list(prefixes))}
        margin = min(TEST_ANSWER_MARGIN_S, timeout_s / 10)
        arg["timeout_ms"] = max(1, int((timeout_s - margin) * 1000))
        env = call_env()
        if env:
            arg["env"] = env
        started = time.monotonic()
        result = bridge.call("test", arg, root=root, timeout_s=timeout_s)
        return _test_result(result, int((time.monotonic() - started) * 1000), root)

    @aliased(alias="aliases")
    def repl_start(
        self,
        cwd: Annotated[str, "Project directory to run the REPL in."] = "",
        *,
        aliases: Annotated[
            Sequence[str], "deps.edn aliases; dev and test by default."
        ] = (),
    ) -> ReplSession:
        """Start a project nREPL, or keep the live one.

        The REPL is a child of the Clojure process that this extension keeps for
        the project, so it survives between calls. A live REPL is never
        replaced, because its state is the work. Stop it first when you want a
        new classpath. The REPL JVM gets the variables that a `before` op hook
        on `clj.repl_start` adds with `hooks.env`. Raises RuntimeError when
        the nREPL cannot start, with the cause, the command and the end of the
        launcher log.
        """
        root = self._root(cwd)
        arg: dict[str, object] = (
            {"aliases": list(string_list(aliases))} if aliases else {}
        )
        env = call_env()
        if env:
            arg["env"] = env
        result = bridge.call("repl", arg, root=root, op="start")
        if result.get("result") in ("failed", "no-launcher"):
            raise RuntimeError(_start_failure(result))
        return _session(result, root)

    def repl_status(
        self,
        cwd: Annotated[str, "Project directory the REPL runs in."] = "",
    ) -> ReplSession:
        """Whether this project has a live REPL, and what launched it."""
        root = self._root(cwd)
        return _session(bridge.call("repl", {}, root=root, op="status"), root)

    def repl_stop(
        self,
        cwd: Annotated[str, "Project directory the REPL runs in."] = "",
        *,
        build: Annotated[str, "Detach this shadow-cljs build instead."] = "",
    ) -> ReplSession:
        """Stop this project's REPL, or detach an nREPL it only attached to.

        Safe when none is running. An external REPL is let go, never killed.
        """
        root = self._root(cwd)
        arg = {"build": build} if build else {}
        return _session(bridge.call("repl", arg, root=root, op="stop"), root)

    def repl_connect(
        self,
        cwd: Annotated[str, "Project directory the external REPL belongs to."] = "",
        *,
        port: Annotated[int, "Port the external nREPL listens on."] = 0,
        host: Annotated[str, "Host it listens on; localhost by default."] = "",
        build: Annotated[str, "shadow-cljs build to evaluate ClojureScript in."] = "",
    ) -> ReplSession:
        """Attach to an nREPL you started yourself, without owning it.

        Give the port, or a shadow-cljs build whose watch publishes its own port.
        An attachment lives beside the managed REPL for the same project, so
        attaching to a ClojureScript build never costs you the JVM REPL.
        """
        root = self._root(cwd)
        arg = {}
        if port:
            arg["port"] = int(port)
        if host:
            arg["host"] = host
        if build:
            arg["build"] = build
        return _session(bridge.call("repl", arg, root=root, op="connect"), root)

    def repl_eval(
        self,
        code: Annotated[str, "Clojure to evaluate."],
        *,
        cwd: Annotated[str, "Project directory the REPL runs in."] = "",
        ns: Annotated[str, "Namespace to evaluate in."] = "",
        timeout_ms: Annotated[int, "Milliseconds to wait for the answer."] = 30000,
    ) -> ReplResult:
        """Evaluate code in the project's live REPL, keeping its state between calls.

        Start the REPL first: evaluating without one is an error naming the
        project that has none. Without `cwd`, the evaluation uses the workspace
        project, or else the one other project with a running REPL. Reload a changed namespace yourself — a REPL
        serves the code it has loaded. Code with unbalanced delimiters is
        repaired first when its indentation shows the missing closers. When no
        repair is safe, the code is not evaluated and the error says why.
        """
        root = self._eval_root(cwd)
        repairs = ()
        problem = reader.problem(code)
        if problem and problem.message.startswith(UNBALANCED):
            repaired, why = repair.repair_code(code, parses_clean=reader.parses_clean)
            if repaired is None:
                return _refused(code, problem, why, root)
            code, repairs = repaired.source, repaired.notes
        arg = {"code": code, "timeout_ms": int(timeout_ms)}
        if ns:
            arg["ns"] = ns
        result = bridge.call(
            "repl-eval", arg, root=root, timeout_s=max(timeout_ms / 1000 + 30, 60)
        )
        printed = str(result.get("out") or "")
        stderr = str(result.get("err") or "")
        # A REPL prints an exception to stderr and names it separately. A failed
        # evaluation reports that as the error, with the line it points at; a
        # healthy one that merely wrote to stderr keeps it as output.
        broke = bool(result.get("error_message")) or "eval-error" in (
            result.get("status") or ()
        )
        named = " ".join(
            part
            for part in (
                str(result.get("error_message") or ""),
                str(result.get("context") or ""),
            )
            if part.strip()
        )
        timed_out = bool(result.get("timed_out"))
        error = (named or stderr) if broke else ""
        if timed_out and not error:
            error = f"Timed out after {int(timeout_ms)} ms."
        return ReplResult(
            LANGUAGE,
            str(result.get("repl") or root),
            str(result.get("value") or ""),
            printed if broke else printed + stderr,
            error,
            int(result.get("ms") or 0),
            not timed_out,
            str(result.get("code") or code),
            repairs,
        )
