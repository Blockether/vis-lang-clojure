# vis-lang-clojure guidance

Clojure tools for Vis: the Clojars library in `src/`, and one Rust extension worker in `extension/`.

## Invariants

- `extension/src/tools.json` declares the eight tools; `extension/vis-extension.json` is generated from
  `extension/src/package.json` by `cargo run --bin vis-lang-clojure -- manifest`. Never edit the
  generated file by hand.
- Keep result maps on the shared language contract; do not add a local shape.
- `src/com/blockether/vis/lang/clojure/cli.clj` speaks JSON lines:
  `{"id","verb","root","session","op","arg"}` in, `{"id","ok","result"|"error"}` out. Test it in
  `test/` and through `extension/tests/parity.rs`.
- `extension/src/request.rs` is what each tool asks the library. The fixtures in
  `test/fixtures/tool_parity.json` and `extension/tests/fixtures/tool_parity.json` hold the same cases.
- A REPL lives in the JVM of its own project. Every process starts through the SDK shell service, so
  the jail, the log and the exit belong to the gateway.
- A project keeps one JVM per lane, as `cli.clj` names them: the `repl` lane (evaluation, REPLs,
  tests, format) and the `lint` lane (lint, reader check). Lanes answer at the same time, so a lint
  never waits for a test run of the same project; one lane answers one request at a time. A kept JVM
  is reused only while its process runs and `boot/jail/bin/java` exists.
- Reflection warnings are errors for native image support (`reflection_test.clj` detects them).
- Own, reap and report each REPL or test JVM.

## Decide

- Change formatting, lint, test selection or nREPL -> use Clojure. Structural repair already lives in
  the library: the worker asks verb `repl-check` and never re-reads Clojure in Rust. Do not add
  tree-sitter or syntax highlighting.
- Change the CLI contract -> update the Clojure side, the Rust side and both sets of tests.
- Change the version -> update `VERSION`, `extension/Cargo.toml`, `extension/src/package.json`,
  `LIBRARY_VERSION` in `extension/src/jvm.rs`, then regenerate the manifest. Publish the jar to Clojars
  before the extension.
- Add a reader or regex case -> add it in `test/fixtures/` and run the JVM tests.

## Commands

- JVM tests -> Lazytest, run `clojure -M:test`. Lint -> `clojure -M -m clj-kondo.main --lint src test`.
- Extension tests -> in `extension/`, run `cargo test -j2`. Format -> zprint with `.zprint.edn`;
  lint -> clj-kondo.
- Manifest -> in `extension/`, run `cargo run --bin vis-lang-clojure -- manifest`, then the same with
  `--check` before a push.
- Live check -> install the package into a private `VIS_HOME` and drive it with
  `vis-agent mcp serve --db $VIS_HOME/probe.db`; see `extension/README.md`.
