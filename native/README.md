# Native Clojure extension

The Vis extension for Clojure, as one Rust worker. It speaks the JSON lines of
`com.blockether/vis-lang-clojure` and keeps one JVM per project, in the session
jail, through the SDK shell service.

## Layout

| Path | Purpose |
| --- | --- |
| `src/package.json` | Package metadata: permissions, executables, the native implementation. |
| `src/tools.json` | The eight tool rows, as `vis-extension.json` declares them. |
| `src/prompt.txt` | The text shown beside the tools. |
| `src/main.rs` | The worker: three hosts bind it, `Extension` answers. |
| `src/tools.rs` | One function per tool: root, request, contract result. |
| `src/request.rs` | What each tool asks the library. No host needed. |
| `src/map.rs` | Library answers as language-contract results. |
| `src/bridge.rs` | The kept JVM per project, over the gateway Shell routes. |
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

The worker needs `java` and `clojure` on `PATH`. The first call resolves
`com.blockether:vis-lang-clojure` and `com.blockether:parinferish` from Clojars
into `~/.m2/repository` and caches the classpath in the session scratch.

## Install

```bash
vis-agent extension install Blockether/vis-lang-clojure --subdirectory native --global --trust
```

The release archives the executable and `vis-extension.json` for six targets.
