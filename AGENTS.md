# vis-lang-clojure guidance

Clojure tools for Vis: Clojars library and extensions for Python and Babashka.

## Invariants

- `extension/vis-extension.json` declares the shared tools. Keep their result maps and dataclasses on the shared language contract.
- `cli.clj` uses JSON lines: `{"id","verb","root","session","op","arg"}` in, `{"id","ok","result"|"error"}` out (`cli_test.clj`, `test_bridge.py`).
- `reader.py` and `_jregex.py` match Clojure's reader and Java's `Pattern` (`test_reader.py`, `verdicts_test.clj`).
- Reflection warnings are errors for native image support (`reflection_test.clj` detects them).
- Own, reap and report each REPL or test JVM.

## Decide

- Change a result shape -> extend `vis-lang-interface`; do not add a local shape.
- Change formatting, lint, test selection or nREPL -> use Clojure; structural repair -> use `extension/src/vis_lang_clojure/` and require `reader.py` to pass before the hook accepts it. Do not add tree-sitter or syntax highlighting.
- Change the CLI contract -> update both sides and their tests.
- Change the version -> update `VERSION`, `extension/extension.py`, `extension/pyproject.toml` and `LIBRARY_VERSION` in `extension/src/vis_lang_clojure/bridge.py`, the contract, and the Babashka bridge. Publish the jar to Clojars before the extension.
- Add a reader or regex case -> add it in `extension/tests/fixtures/` and run the JVM tests.
- Run a `*_test.cljs` claimed by `shadow-cljs.edn` -> use its shadow-cljs build (`shadow_cljs.clj`); otherwise use the project's runner, not `clojure -M:test`.
- Judge shadow-cljs results -> require a full printed summary with at least one test and no failures or errors, not only exit status (`test_runner_test.clj`).

## Commands

- JVM tests -> write Lazytest tests, not `clojure.test`; run `clojure -M:test`.
- Extension tests -> in `extension/`, run `uv sync`, then `uv run --with pytest --with pyright==1.1.414 pytest tests -q`. No JVM: uses a fake `clojure`. Do not use `vis-agent python`; tests need host operations.
- Babashka extension tests -> in `extension/babashka/`, run `bb test`. Set `VIS_CLOJURE_BB_JVM_TESTS=1` to also test the released Clojars library.
- Format -> zprint with `.zprint.edn`; lint -> clj-kondo.
