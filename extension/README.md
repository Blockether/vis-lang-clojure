# Clojure extension

The Vis extension for Clojure, as one Rust worker. It speaks the JSON lines of
`com.blockether/vis-lang-clojure` and keeps its JVMs per project and lane, in the session
jail, through the SDK shell service.

## Layout

| Path | Purpose |
| --- | --- |
| `src/package.json` | Package metadata: permissions, executables, the native implementation. |
| `src/tools.json` | The tool rows, as `vis-extension.json` declares them. |
| `src/prompt.txt` | The text shown beside the tools. |
| `src/main.rs` | The worker: three hosts bind it, `Extension` answers. |
| `src/tools.rs` | One function per tool: root, request, contract result. |
| `src/request.rs` | What each tool asks the library. No host needed. |
| `src/map.rs` | Library answers as language-contract results. |
| `src/bridge.rs` | The kept JVMs, one per project and lane, over the gateway Shell routes. A lint keeps its own JVM, so it answers during a test run. |
| `src/jvm.rs` | Boot directory, classpath, variables and the shipped assets. |
| `src/declaration.rs` | The declared rows and their argument rules. |
| `src/wire.rs` | JSON-line framing, base64 replies, command splitting. |
| `assets/` | The reader shim, the JVM preamble and the launcher sandbox. |

## Build and test

```bash
cargo test -j2
cargo run --release --example bench
cargo run -- manifest           # writes vis-extension.json
cargo run -- manifest --check   # CI: fails when the file is stale
```

The worker needs `java` and `clojure` on `PATH`. The first tool call that needs the JVM resolves
`com.blockether:vis-lang-clojure` and `com.blockether:parinferish` from Clojars
into `~/.m2/repository` and caches the classpath for later sessions. Automatic warm-up and reader
hooks only use cached dependencies; they do not resolve missing dependencies.

## Refresh and affected tests

`clj.affected()` reports the gateway's dirty paths and revision. `clj.run_tests(affected=True)`
uses a fresh runner and keeps the full selected suite: changed paths alone cannot prove which tests
are independent of runtime dependencies or shared helpers.

`clj.repl_refresh()` reloads changed JVM namespaces in the managed nREPL, keeping the process and
user eval history. Use `namespaces` to give an explicit order or when the snapshot cannot be mapped
safely. Reloaded source can redefine Vars; existing instances and compiled code can remain stale.
Classpath changes need an explicit stop and start, which loses bindings. The tool never restarts.

## Live check

A private home keeps the probe away from your own Vis state. Copy the runtime in — a symlink is not
enough, the gateway reads the package tree:

```bash
export VIS_HOME=$(mktemp -d)/vis
mkdir -p "$VIS_HOME/runtimes"
cp -R ~/.vis/runtimes/python "$VIS_HOME/runtimes/python"
export VIS_GATEWAY_RESOURCES=~/.vis/install/bundles/<bundle>
export VIS_GATEWAY_START_PORT=0
vis-agent extension install <package> --global      # answers y to the trust prompt
vis-agent mcp serve --db "$VIS_HOME/probe.db"       # one tool: py3, in the current folder
```

First run `print((await clj.check())["text"])` from `py3` to cache the bridge classpath. Then write a Clojure
file with a missing closer from `py3`. `after_edit` repairs it. If the repair would delete a delimiter,
the file stays as it is and the next prompt names it. The
report lives beside the package state, one file per session:
`extension-state/native/<hash>/vis-lang-clojure/syntax-report-clojure_syntax_tree-<session>.json`.

## Install

```bash
vis-agent extension install Blockether/vis-lang-clojure --subdirectory extension --global
```

The install asks you to confirm the reviewer facts of the binary, so `--trust` alone is not enough
for a native package. The release archives the executable and `vis-extension.json` for six targets.
