# vis-lang-clojure

Clojure tools for [Vis](https://github.com/Blockether/vis): zprint and cljfmt formatting,
clj-kondo lint, reader syntax checks, test runs and an nREPL.

## Install

```bash
vis-agent extension install blockether/vis-lang-clojure --subdirectory extension --global --trust
```

Install the [Clojure CLI](https://clojure.org/guides/install_clojure) and put it and a JDK on
`PATH`. The first tool call fetches the library from Clojars. Syntax checks and repairs do not
need the CLI or the JDK. Use Vis 0.8.0 or later.

## Runtimes

Use `vis-agent set runtime python` or `vis-agent set runtime babashka` before you
install the extension. Vis installs the implementation for that runtime. Both
implementations use the Clojure CLI and a JDK. The Babashka implementation does
not use Python.

In a Babashka session, for example, run:

```clojure
(clj/run-tests {:paths ["test/app/core_test.clj::adds"]})
```

Both runtimes check delimiters before `repl_eval`. The Python implementation
also checks changed Clojure files through its edit hooks. Babashka does not run
these hooks. Use a version of Vis that supports Clojure and JDK read grants
for Babashka extension processes. An alternate `VIS_LANG_CLOJURE_COMMAND` must
also handle the `repl-check` request before Babashka can evaluate REPL code.

## Use in `py3`

| Tool | Purpose |
| --- | --- |
| `clj.format_code` | Format files or a snippet. Set `is_written=True` to write the changes. |
| `clj.lint_code` | Run clj-kondo and report reflection warnings as failures. |
| `clj.run_tests` | Run project tests. Set `coverage=True` to get coverage for Lazytest. |
| `clj.repl_start` | Start a project nREPL for this session. |
| `clj.repl_status` | Check if the project's REPL is active. |
| `clj.repl_connect` | Attach to an nREPL that is already active. |
| `clj.repl_eval` | Evaluate Clojure in the active REPL. |
| `clj.repl_stop` | Stop a managed nREPL or detach from an external nREPL. |

In a Vis session, run this in `py3`:

```python
await clj.run_tests(["test/app/core_test.clj::adds"])
```

Edit hooks check changed files and repair structural errors when safe. See the
[Clojure toolchain reference](../docs/toolchain.md) for supported test runners, syntax checks and
classpath details. Results follow the [language contract](https://github.com/Blockether/vis-lang-interface).

## From your code

In a synchronous Vis extension callback, format a Clojure snippet without writing a file:

```python
from blockether import vis

result = vis.tools.clj.format_code(source="(defn add [a b] (+ a b))")
print(result.source)
```

## Development

From the repository root, run the Clojure tests. Then run the Python tests from `extension/`:

```bash
clojure -M:test
cd extension
uv run --with pytest --with pyright==1.1.414 pytest tests -q
```

From `extension/babashka/`, run `bb test` for the Babashka tests. Set
`VIS_CLOJURE_BB_JVM_TESTS=1` to also test the released Clojure library. To run
the contract schema check, set `VIS_CONTRACT_SCHEMA_DIR` to the Vis schema
directory and add `--with jsonschema` to the `uv run` command.
