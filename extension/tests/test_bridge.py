"""One process per project, and a failure that says what happened."""

import json
import os
import sys
from pathlib import Path

import pytest
from vis_lang_interface import ToolMissing, ToolRun, ToolTimeout, process

from vis_lang_clojure import bridge, jail


def test_a_call_names_the_project_and_its_owner(fake):
    bridge.call("ping", root=fake.cwd)
    request = fake.sent("ping")
    assert request["root"] == fake.cwd
    assert request["session"] == bridge.SESSION


# The process and its REPLs outlived every call: one JVM stayed for hours.
def test_the_project_process_gets_the_shared_idle_limit(tmp_path):
    environment = bridge.project_environment(str(tmp_path))
    assert environment["VIS_LANG_CLOJURE_IDLE_MINUTES"] == "15"
    assert environment["VIS_CLJ_REPL_IDLE_MS"] == "900000"


def test_one_process_serves_a_project(fake):
    first = bridge.process_for(fake.cwd)
    bridge.call("ping", root=fake.cwd)
    assert bridge.process_for(fake.cwd) is first


def test_a_stopped_process_is_started_again(fake):
    first = bridge.process_for(fake.cwd)
    bridge.stop(fake.cwd)
    assert first.is_running is False
    assert bridge.process_for(fake.cwd) is not first


def test_a_process_outlives_a_sandbox_restart(fake):
    # A sandbox restart ended the Python process, and with it the JVM and every
    # REPL it owned. Now the next process attaches to the same JVM.
    first = bridge.process_for(fake.cwd)
    bridge.detach_all()
    assert first.is_running is True
    assert bridge.serves(fake.cwd) is True
    again = bridge.process_for(fake.cwd)
    assert again is not first
    assert again.live.pid == first.live.pid
    assert bridge.call("ping", root=fake.cwd) == {"pong": True}
    assert len({request["id"] for request in fake.requests()}) == len(fake.requests())
    bridge.stop(fake.cwd)
    assert again.is_running is False
    assert bridge.serves(fake.cwd) is False


def test_a_kept_process_is_found_with_strict_shell_attach(fake, monkeypatch):
    first = bridge.process_for(fake.cwd)
    bridge.detach_all()

    def attach(shell_id, *, is_jailed=False):
        assert not is_jailed
        assert shell_id == bridge.shell_id(fake.cwd)
        return first.live.shell

    try:
        with monkeypatch.context() as patched:
            patched.setattr(process.bash_entity(), "attach", attach)
            assert bridge.serves(fake.cwd)
    finally:
        bridge.process_for(fake.cwd)
        bridge.stop(fake.cwd)


def test_a_refusal_carries_the_message_and_the_hint(fake):
    fake.script(
        {
            "lint": {
                "ok": False,
                "error": {"message": "no such path", "hint": "name one that exists"},
            }
        }
    )
    with pytest.raises(
        bridge.ClojureError, match="no such path — name one that exists"
    ):
        bridge.call("lint", {"paths": ["nowhere"]}, root=fake.cwd)


def test_a_process_that_dies_is_reported(fake):
    fake.script({"format": "exit"})
    with pytest.raises(bridge.ClojureError, match="stopped before answering"):
        bridge.call("format", {}, root=fake.cwd)


def test_a_silent_process_times_out(fake):
    fake.script({"format": "silence"})
    with pytest.raises(ToolTimeout, match="did not answer"):
        bridge.call("format", {}, root=fake.cwd, timeout_s=0.5)


def test_a_busy_process_turns_a_short_call_away(fake):
    # A library that names no lanes answers one call at a time. A short call,
    # such as a format, must still not wait out a long test run.
    process = bridge.process_for(fake.cwd)
    process.lock.acquire()
    try:
        with pytest.raises(ToolTimeout, match="busy"):
            bridge.call("format", {}, root=fake.cwd, timeout_s=0.2)
    finally:
        process.lock.release()
    assert bridge.call("ping", {}, root=fake.cwd) == {"pong": True}


LANES = {
    "format": "format",
    "lint": "lint",
    "test": "repl",
    "repl-eval": "repl",
    "repl": "repl",
}
"""The lanes the library names in its greeting."""


def process_with_lanes(fake):
    """Start a process for a library that names its lanes."""
    fake.script(
        {
            "ping": {"ok": True, "result": {"pong": True, "lanes": LANES}},
            "lint": {"ok": True, "result": {"files": 1, "findings": []}},
            "format": {"ok": True, "result": {"changed": 0}},
        }
    )
    return bridge.process_for(fake.cwd)


def test_a_test_run_does_not_hold_up_a_lint_or_a_format(fake):
    process = process_with_lanes(fake)
    process.lanes["test"].acquire()
    try:
        lint = bridge.call("lint", {}, root=fake.cwd, timeout_s=0.5)
        assert lint == {"files": 1, "findings": []}
        assert bridge.call("format", {}, root=fake.cwd, timeout_s=0.5) == {"changed": 0}
    finally:
        process.lanes["test"].release()


def test_a_repl_eval_waits_for_a_test_run(fake):
    # Both can use the same managed nREPL.
    process = process_with_lanes(fake)
    process.lanes["test"].acquire()
    try:
        with pytest.raises(ToolTimeout, match="busy"):
            bridge.call("repl-eval", {}, root=fake.cwd, timeout_s=0.2)
    finally:
        process.lanes["test"].release()


def test_a_late_answer_is_not_mistaken_for_the_next_one(fake):
    fake.script(
        {
            "format": "silence",
            "lint": {"ok": True, "result": {"files": 1, "findings": []}},
        }
    )
    with pytest.raises(ToolTimeout):
        bridge.call("format", {}, root=fake.cwd, timeout_s=0.5)
    assert bridge.call("lint", {}, root=fake.cwd) == {"files": 1, "findings": []}


def clojure_shim(
    tmp_path,
    monkeypatch,
    *,
    classpath="/jars/library.jar",
    code=0,
    says="",
    start_java=False,
):
    """Put a `clojure` on PATH that records where it ran, and answer its record.

    The shim prints `classpath` the way `-Spath` does, writes `says` to stderr
    and exits with `code`, so a test can drive both halves of a resolution
    without a JVM.
    """
    record = tmp_path / "resolutions.jsonl"
    binaries = tmp_path / "bin"
    binaries.mkdir()
    shim = binaries / "clojure"
    shim.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys\n"
        + (
            "subprocess.run([os.environ['JAVA_CMD'], 'resolver'], check=True)\n"
            "subprocess.run(['java', 'child'], check=True)\n"
            if start_java
            else ""
        )
        + f"with open({str(record)!r}, 'a') as handle:\n"
        "    handle.write(json.dumps({'cwd': os.getcwd(), 'argv': sys.argv[1:], 'env': {name: os.environ.get(name) for name in ('CLJ_CONFIG', 'CLJ_CACHE', 'GITLIBS', 'VIS_LANG_CLOJURE_MAVEN_REPO')}}) + chr(10))\n"
        f"sys.stderr.write({says!r})\n"
        f"sys.stdout.write({classpath!r} + chr(10))\n"
        f"sys.exit({code})\n",
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(binaries), prepend=os.pathsep)
    monkeypatch.setenv("VIS_HOME", str(tmp_path / "vis-home"))
    monkeypatch.delenv("VIS_LANG_CLOJURE_COMMAND", raising=False)
    monkeypatch.setattr(bridge, "_CLASSPATH", None)
    return record


def resolutions(record):
    """Every resolution the shim recorded, newest last."""
    if not record.exists():
        return []
    return [json.loads(line) for line in record.read_text().splitlines()]


@pytest.mark.parametrize("has_scratch", [False, True])
def test_the_default_command_runs_the_library_on_its_own_classpath(
    tmp_path, monkeypatch, has_scratch
):
    monkeypatch.setenv("VIS_HOME", str(tmp_path / "vis-home"))
    monkeypatch.delenv("VIS_LANG_CLOJURE_COMMAND", raising=False)
    monkeypatch.setattr(bridge, "java_command", lambda: "/jdk/bin/java")
    monkeypatch.setattr(bridge, "library_classpath", lambda: "/jars/library.jar")
    scratch = tmp_path / "session scratch"
    if has_scratch:
        monkeypatch.setenv("VIS_SESSION_TMPDIR", str(scratch))
    else:
        monkeypatch.delenv("VIS_SESSION_TMPDIR", raising=False)
    command = bridge.boot_command()
    # Confined or not, the JVM starts behind the preamble: only the sandbox
    # knows whether its proxy needs preparing, and only from inside it.
    assert command[1] == jail.preamble(bridge.boot_directory())
    assert command[2:] == (
        "/jdk/bin/java",
        *((f"-Djava.io.tmpdir={scratch}",) if has_scratch else ()),
        "-cp",
        "/jars/library.jar",
        "-Dclojure.main.report=stderr",
        "clojure.main",
        "-m",
        bridge.MAIN,
    )


def test_the_classpath_is_resolved_outside_the_project(tmp_path, monkeypatch):
    # A project's deps.edn must not reach the library's classpath: the Clojure
    # CLI merges the deps.edn of the directory it runs in, so a project on an
    # older Clojure — or with a dependency only its own repository serves —
    # used to break every Clojure tool before the first call.
    project = tmp_path / "project"
    project.mkdir()
    (project / "deps.edn").write_text(
        '{:deps {org.clojure/clojure {:mvn/version "1.10.3"}}}'
    )
    record = clojure_shim(tmp_path, monkeypatch)
    monkeypatch.chdir(project)

    assert bridge.library_classpath() == "/jars/library.jar"

    ran = resolutions(record)[-1]
    assert os.path.realpath(ran["cwd"]) == os.path.realpath(bridge.boot_directory())
    assert os.path.realpath(ran["cwd"]) != os.path.realpath(project)
    assert "-Spath" in ran["argv"]
    assert f'{{:mvn/version "{bridge.LIBRARY_VERSION}"}}' in " ".join(ran["argv"])
    assert not (project / ".cpcache").exists()


@pytest.mark.parametrize("has_scratch", [False, True])
def test_the_cli_and_its_child_java_use_session_scratch(
    tmp_path, monkeypatch, has_scratch
):
    clojure_shim(tmp_path, monkeypatch, start_java=True)
    java_log = tmp_path / "java.jsonl"
    java = tmp_path / "bin" / "java"
    java.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"with open({str(java_log)!r}, 'a') as output:\n"
        "    output.write(json.dumps(sys.argv[1:]) + chr(10))\n",
    )
    java.chmod(0o755)
    monkeypatch.setenv("JAVA_CMD", str(java))
    scratch = tmp_path / "session scratch"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.delenv("VIS_SESSION_TMPDIR", raising=False)
    call_env = {"VIS_SESSION_TMPDIR": str(scratch), "TMPDIR": str(scratch)}
    monkeypatch.setattr(bridge, "call_env", lambda: call_env if has_scratch else {})

    assert bridge.library_classpath() == "/jars/library.jar"

    args = [f"-Djava.io.tmpdir={scratch}"] if has_scratch else []
    assert resolutions(java_log) == [[*args, "resolver"], [*args, "child"]]


def test_the_classpath_is_resolved_once(tmp_path, monkeypatch):
    record = clojure_shim(tmp_path, monkeypatch)
    assert bridge.library_classpath() == bridge.library_classpath()
    assert len(resolutions(record)) == 1
    assert bridge.library_classpath(refresh=True) == "/jars/library.jar"
    assert len(resolutions(record)) == 2


def test_the_resolution_writes_only_where_a_confined_tool_may(tmp_path, monkeypatch):
    # A confined tool may write to the workspace it was given, to Vis' own
    # directory, and to the paths the call that starts it grants. The CLI's own
    # configuration and classpath cache stay in the boot area; downloaded
    # artifacts go to the shared caches the run is granted, and nothing else of
    # `$HOME` is reachable.
    monkeypatch.setenv("HOME", str(tmp_path / "person"))
    monkeypatch.delenv("MAVEN_LOCAL_REPO", raising=False)
    monkeypatch.delenv("GITLIBS", raising=False)
    record = clojure_shim(tmp_path, monkeypatch)
    assert bridge.library_classpath() == "/jars/library.jar"

    boot = os.path.realpath(bridge.boot_directory())
    assert boot.startswith(os.path.realpath(str(tmp_path / "vis-home")))

    ran = resolutions(record)[-1]
    assert os.path.realpath(ran["cwd"]) == boot
    assert f'"{bridge.maven_repository()}"' in " ".join(ran["argv"])
    for name in ("CLJ_CONFIG", "CLJ_CACHE"):
        assert os.path.realpath(ran["env"][name]).startswith(boot)
    assert ran["env"]["GITLIBS"] == bridge.git_libraries()
    assert ran["env"][jail.REPOSITORY_VARIABLE] == bridge.maven_repository()


def test_the_shared_caches_are_the_ones_a_person_already_has(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "person"))
    monkeypatch.delenv("MAVEN_LOCAL_REPO", raising=False)
    monkeypatch.delenv("GITLIBS", raising=False)
    assert bridge.maven_repository() == str(tmp_path / "person" / ".m2" / "repository")
    assert bridge.git_libraries() == str(tmp_path / "person" / ".gitlibs")
    monkeypatch.setenv("MAVEN_LOCAL_REPO", "/srv/artifacts")
    monkeypatch.setenv("GITLIBS", "/srv/gitlibs")
    # A configuration directory the host happens to keep must not leak into the
    # grants this test is about, so name one that is not there.
    monkeypatch.setenv("CLJ_CONFIG", str(tmp_path / "person" / ".clojure"))
    assert bridge.shared_paths() == ("/srv/artifacts", "/srv/gitlibs")


def test_the_configuration_is_the_one_the_clojure_command_reads(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "person"))
    monkeypatch.delenv("CLJ_CONFIG", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert bridge.user_configuration() == str(tmp_path / "person" / ".clojure")
    # Where XDG_CONFIG_HOME is set, the usual Linux arrangement, the CLI reads
    # its configuration from there instead.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "person" / ".config"))
    assert bridge.user_configuration() == str(
        tmp_path / "person" / ".config" / "clojure"
    )
    monkeypatch.setenv("CLJ_CONFIG", "/srv/clojure")
    assert bridge.user_configuration() == "/srv/clojure"


def test_a_configuration_is_granted_only_when_the_machine_has_one(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MAVEN_LOCAL_REPO", "/srv/artifacts")
    monkeypatch.setenv("GITLIBS", "/srv/gitlibs")
    configuration = tmp_path / "person" / ".clojure"
    monkeypatch.setenv("CLJ_CONFIG", str(configuration))
    assert bridge.shared_paths() == ("/srv/artifacts", "/srv/gitlibs")
    configuration.mkdir(parents=True)
    assert bridge.shared_paths() == (
        "/srv/artifacts",
        "/srv/gitlibs",
        str(configuration),
    )


def test_a_resolution_asks_for_no_grant_of_its_own(tmp_path, monkeypatch):
    # The shared caches sit outside the session's roots. The grants that the
    # extension declares reach them, so this call hands over nothing.
    asked = {}

    def recorded(command, **options):
        asked.update(options)
        return ToolRun(
            command=tuple(command),
            exit_code=0,
            out="/jars/library.jar",
            err="",
            duration_ms=1,
        )

    monkeypatch.setenv("VIS_HOME", str(tmp_path / "vis-home"))
    monkeypatch.setattr(bridge, "tool_path", lambda *arguments: "/bin/clojure")
    monkeypatch.setattr(bridge, "run", recorded)
    monkeypatch.setattr(bridge, "_CLASSPATH", None)
    assert bridge.library_classpath(refresh=True) == "/jars/library.jar"
    assert not asked["read_write"]


def test_a_project_process_reads_the_person_s_configuration(tmp_path, monkeypatch):
    # The boot resolution keeps the tools clear of a project's ambient setup.
    # The process serving the project must not: a REPL asked for an alias a
    # cross-project `deps.edn` defines has to find it, the way a terminal does.
    started = {}

    class Live:
        is_running = True

    def recorded(command, **options):
        started.update(options)
        return Live()

    monkeypatch.setenv("VIS_HOME", str(tmp_path / "vis-home"))
    monkeypatch.setenv("CLJ_CONFIG", "/srv/clojure")
    monkeypatch.setattr(bridge.runtime, "start", recorded)
    bridge.Process(tmp_path / "project", ("java", "-cp", "library.jar"))
    assert not started["read_write"]
    assert started["env"]["CLJ_CONFIG"] == "/srv/clojure"
    assert started["env"]["GITLIBS"] == bridge.git_libraries()
    assert started["env"][jail.REPOSITORY_VARIABLE] == bridge.maven_repository()
    boot = os.path.realpath(bridge.boot_directory())
    assert os.path.realpath(started["env"]["CLJ_CACHE"]).startswith(boot)


def test_a_failed_resolution_says_what_it_printed(tmp_path, monkeypatch):
    clojure_shim(
        tmp_path,
        monkeypatch,
        classpath="",
        code=1,
        says="Error building classpath. Could not find artifact com.example:nope",
    )
    with pytest.raises(bridge.ClojureError, match="Could not find artifact"):
        bridge.library_classpath()


def test_a_transient_403_logs_both_attempts_without_credentials(tmp_path, monkeypatch):
    events = []
    outcomes = iter(
        [
            ToolRun(
                command=("clojure",),
                exit_code=1,
                out="",
                err="Could not transfer artifact: 403 https://repo.clojars.org/?token=secret",
                duration_ms=25,
            ),
            ToolRun(
                command=("clojure",),
                exit_code=0,
                out="/jars/library.jar",
                err="",
                duration_ms=30,
            ),
        ]
    )
    monkeypatch.setenv("VIS_HOME", str(tmp_path / "vis-home"))
    monkeypatch.setattr(bridge, "tool_path", lambda *arguments: "/bin/clojure")
    monkeypatch.setattr(bridge, "run", lambda *args, **kwargs: next(outcomes))
    monkeypatch.setattr(bridge, "_CLASSPATH", None)
    for level in ("info", "warning"):
        monkeypatch.setattr(
            bridge._LOG,
            level,
            lambda message, level=level: events.append((level, message)),
        )

    with pytest.raises(bridge.ClojureError, match="403"):
        bridge.library_classpath()
    assert bridge.library_classpath() == "/jars/library.jar"
    assert [level for level, _ in events] == ["info", "warning", "info", "info"]
    assert "status=failed" in events[1][1]
    assert "output_mentions_403=true" in events[1][1]
    assert "exit_code=1" in events[1][1]
    assert "status=ok" in events[3][1]
    assert "duration_ms=30" in events[3][1]
    assert all("secret" not in message and "?" not in message for _, message in events)


def test_resolution_timeout_logs_the_deadline_without_the_error(tmp_path, monkeypatch):
    events = []

    def timed_out(*args, **kwargs):
        raise ToolTimeout("request timed out with secret token")

    monkeypatch.setenv("VIS_HOME", str(tmp_path / "vis-home"))
    monkeypatch.setattr(bridge, "tool_path", lambda *arguments: "/bin/clojure")
    monkeypatch.setattr(bridge, "run", timed_out)
    monkeypatch.setattr(bridge, "_CLASSPATH", None)
    for level in ("info", "warning"):
        monkeypatch.setattr(
            bridge._LOG,
            level,
            lambda message, level=level: events.append((level, message)),
        )

    with pytest.raises(ToolTimeout, match="secret token"):
        bridge.library_classpath()
    assert [level for level, _ in events] == ["info", "warning"]
    assert "status=timeout" in events[1][1]
    assert f"timeout_s={bridge.BOOT_TIMEOUT_S:g}" in events[1][1]
    assert all("secret" not in message for _, message in events)


def test_the_jdk_comes_from_java_home_when_it_has_one(tmp_path, monkeypatch):
    home = tmp_path / "jdk"
    (home / "bin").mkdir(parents=True)
    java = home / "bin" / "java"
    java.write_text("#!/bin/sh\nexit 0\n")
    java.chmod(0o755)
    monkeypatch.setenv("JAVA_HOME", str(home))
    assert bridge.java_command() == str(java)


def _program(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


def test_package_bridge_uses_approved_programs_and_worker_scratch(
    tmp_path, monkeypatch
):
    scratch = tmp_path / "scratch"
    java = tmp_path / "jdk" / "bin" / "java"
    prefix = tmp_path / "homebrew" / "Cellar" / "clojure" / "1.12"
    clojure = prefix / "bin" / "clojure"
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("VIS_HOME", str(tmp_path / "host-state"))
    monkeypatch.setenv(
        "VIS_EXTENSION_EXECUTABLES",
        json.dumps({"java": str(java), "clojure": str(clojure)}),
    )
    monkeypatch.setattr(
        bridge, "call_env", lambda: {"VIS_SESSION_TMPDIR": str(scratch)}
    )
    monkeypatch.setattr(bridge, "_CLASSPATH", None)
    submitted = {}

    def run(command, **options):
        submitted.update(command=command, **options)
        return ToolRun(command, 0, "/jars/library.jar", "", 1)

    monkeypatch.setattr(bridge, "run", run)
    assert bridge.toolchain_paths() == (
        str(java),
        str(java.parent.parent),
        str(clojure),
        str(prefix),
    )
    assert bridge.library_classpath() == "/jars/library.jar"
    assert submitted["command"][0] == "/bin/sh"
    assert submitted["command"][2] == str(clojure)
    boot = Path(submitted["cwd"])
    assert boot.is_relative_to(scratch)
    assert submitted["read_write"] == [str(boot)]
    assert submitted["env"]["JAVA_CMD"] == str(java)
    assert submitted["env"][jail.REPOSITORY_VARIABLE] == str(boot / "maven")
    assert not (tmp_path / "host-state").exists()


def test_a_linked_jdk_is_granted_as_linked_and_as_resolved(tmp_path, monkeypatch):
    # Blockether/vis#394: SDKMAN runs the JDK through its `current` link.
    real = tmp_path / "candidates" / "java" / "21.0.4-tem"
    _program(real / "bin" / "java")
    (real / "release").write_text('JAVA_VERSION="21.0.4"\n')
    current = tmp_path / "candidates" / "java" / "current"
    current.symlink_to(real)
    monkeypatch.setenv("JAVA_HOME", str(current))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    resolved = os.path.realpath(real)
    assert bridge.toolchain_paths() == (
        str(current / "bin" / "java"),
        str(current),
        os.path.join(resolved, "bin", "java"),
        resolved,
    )


def _sdkman(tmp_path, monkeypatch):
    """A SDKMAN `current` JDK, the only JDK of the test."""
    java = _program(tmp_path / "candidates" / "java" / "current" / "bin" / "java")
    monkeypatch.setenv("SDKMAN_CANDIDATES_DIR", str(tmp_path / "candidates"))
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    return java


def test_the_sdkman_jdk_runs_when_path_has_no_jdk(tmp_path, monkeypatch):
    # An app that Finder opens reads no shell profile, so SDKMAN is not on PATH.
    java = _sdkman(tmp_path, monkeypatch)
    assert bridge.java_command() == str(java)
    # The Clojure CLI that resolves the library uses the same JDK.
    assert bridge.boot_environment(str(tmp_path / "boot"))["JAVA_CMD"] == str(java)


def test_the_macos_stub_is_not_a_jdk(tmp_path, monkeypatch):
    stub = _program(tmp_path / "usr" / "bin" / "java")
    jdks = tmp_path / "JavaVirtualMachines"
    monkeypatch.setattr(bridge.sys, "platform", "darwin")
    monkeypatch.setattr(bridge, "MACOS_STUB", str(stub))
    monkeypatch.setattr(bridge, "MACOS_JDK_DIRECTORIES", (str(jdks),))
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.setenv("PATH", str(stub.parent))
    with pytest.raises(ToolMissing, match="Install a JDK"):
        bridge.java_command()
    java = _sdkman(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", str(stub.parent))
    assert bridge.java_command() == str(java)
    _program(jdks / "temurin-25.jdk" / "Contents" / "Home" / "bin" / "java")
    assert bridge.java_command() == str(stub)


def test_java_cmd_selects_the_jdk_first(tmp_path, monkeypatch):
    _sdkman(tmp_path, monkeypatch)
    chosen = _program(tmp_path / "chosen" / "bin" / "java")
    monkeypatch.setenv("JAVA_CMD", str(chosen))
    assert bridge.java_command() == str(chosen)


def test_the_clojure_cli_is_granted_with_its_own_jar(tmp_path, monkeypatch):
    clojure = _program(tmp_path / "prefix" / "bin" / "clojure")
    library = tmp_path / "prefix" / "lib" / "clojure"
    library.mkdir(parents=True)
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.setenv("PATH", str(clojure.parent))
    granted = bridge.toolchain_paths()
    assert str(clojure) in granted
    assert str(library) in granted
    assert not any(path.endswith("java") for path in granted)


def test_a_grant_the_host_would_refuse_is_left_out(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".vis").mkdir(parents=True)
    tool = _program(home / "jdk" / "bin" / "java")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("VIS_HOME", raising=False)
    assert bridge.grantable(
        ["/", str(home), str(home / ".vis"), str(tmp_path), "relative", str(tool)]
    ) == (str(tool),)


def test_the_toolchain_is_read_only_and_the_caches_are_writable(
    tmp_path, monkeypatch, load_entry
):
    clojure = _program(tmp_path / "bin" / "clojure")
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.setenv("PATH", str(clojure.parent))
    for name, directory in (("MAVEN_LOCAL_REPO", "m2"), ("GITLIBS", "gitlibs")):
        cache = tmp_path / directory
        cache.mkdir()
        monkeypatch.setenv(name, str(cache))
    monkeypatch.setenv("CLJ_CONFIG", str(tmp_path / "no-configuration"))
    grants = load_entry()["extension"]._bind_reply()["grants"]
    assert all(Path(grant["path"]).exists() for grant in grants)
    assert [(str(grant["path"]), grant["mode"]) for grant in grants] == [
        (str(clojure), "read"),
        (str(tmp_path / "m2"), "read_write"),
        (str(tmp_path / "gitlibs"), "read_write"),
    ]
    assert all(grant["reason"] for grant in grants)


def test_an_override_is_run_as_written(tmp_path, monkeypatch):
    monkeypatch.setenv("VIS_HOME", str(tmp_path / "vis-home"))
    monkeypatch.setenv("VIS_LANG_CLOJURE_COMMAND", "clojure -M:dev -m other.main")
    command = bridge.boot_command()
    assert command[1] == jail.preamble(bridge.boot_directory())
    assert command[2:] == ("clojure", "-M:dev", "-m", "other.main")


class Stopping:
    """A process that dies before it answers the first thing it is asked."""

    def __init__(self, result):
        self.result = result
        self.asked = []

    def call(self, request, timeout_s):
        self.asked.append(request)
        if len(self.asked) == 1:
            raise bridge.ClojureStopped("the Clojure process stopped before answering")
        return {"ok": True, "result": self.result}


def test_a_process_that_died_before_answering_is_asked_again(monkeypatch):
    # A sandbox reclaiming the process tree of the call that spawned the JVM,
    # or a crowded machine picking it, must not lose a lint nobody ran.
    live = Stopping({"files": 1})
    monkeypatch.setattr(bridge, "process_for", lambda root: live)
    assert bridge.call("lint", root="/app") == {"files": 1}
    assert len(live.asked) == 2


def test_a_verb_that_runs_the_project_is_never_repeated(monkeypatch):
    live = Stopping({"tests": 1})
    monkeypatch.setattr(bridge, "process_for", lambda root: live)
    with pytest.raises(bridge.ClojureStopped):
        bridge.call("test", root="/app")
    assert len(live.asked) == 1
