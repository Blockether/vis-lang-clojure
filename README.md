# vis-lang-clojure

Clojure tools for [Vis](https://github.com/Blockether/vis): zprint and cljfmt formatting,
clj-kondo lint, reader syntax checks, test runs and an nREPL.

Two pieces live here:

- `src/` — the `com.blockether/vis-lang-clojure` library on
  [Clojars](https://clojars.org/com.blockether/vis-lang-clojure). It answers JSON lines and owns
  formatting, linting, test runs, the nREPL and the delimiter repair.
- `extension/` — the Vis extension: one Rust worker that talks to that library and keeps one JVM per
  project. Read [`extension/README.md`](extension/README.md).

## Install

Install the [Clojure CLI](https://clojure.org/guides/install_clojure) and a JDK, then:

```bash
vis-agent extension install Blockether/vis-lang-clojure --subdirectory extension --global
```

The install confirms the binary it reviewed before it copies it. The first tool call fetches the
library from Clojars; Vis grants the extension the Clojure and Maven caches it needs.

## Use

| Tool | Purpose |
| --- | --- |
| `clj.format_code` | Format files or a snippet. Set `is_written=True` to write the changes. |
| `clj.lint_code` | Run clj-kondo and report reflection warnings. |
| `clj.run_tests` | Run project tests. Set `coverage=True` to measure coverage. |
| `clj.repl_start` | Start a project nREPL for this session. |
| `clj.repl_status` | Check if the project's REPL is active. |
| `clj.repl_connect` | Attach to an nREPL that is already running. |
| `clj.repl_eval` | Evaluate Clojure in the live REPL. |
| `clj.repl_stop` | Stop a managed nREPL or detach from an external one. |

The REPL stays alive between calls, in the JVM of its own project. Code with unbalanced delimiters
is repaired before it reaches the REPL when the indentation shows the missing closers, and is not
evaluated when no repair is safe. Results follow the
[language contract](https://github.com/Blockether/vis/tree/main/crates/sdk/vis-lang).

## The library

`deps.edn` and `build.clj` build and publish the jar. The JSON-line protocol is
`{"id","verb","root","session","op","arg"}` in and `{"id","ok","result"|"error"}` out; verbs are
`ping`, `format`, `lint`, `test`, `repl-eval`, `repl` and `repl-check`.

```bash
clojure -M:test
clojure -T:build jar
```

## Development

```bash
cd extension
cargo test -j2
cargo clippy -j2 --all-targets -- -D warnings
cargo run -- manifest --check
```

CI builds and tests the worker on macOS (arm64, x64), Linux (arm64, x64) and Windows (arm64, x64),
and packages one archive per target.
