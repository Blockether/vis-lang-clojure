;; Generate vis-extension.json with Vis implementation/print-manifest!.
(ns vis-lang-clojure.extension
  (:require [vis-lang-clojure.core :as tools]))

(defn- format-code
  "Format Clojure with zprint, or cljfmt when the project has no zprint config.

Give paths or source, not both. With source, no file changes. With paths, the result lists the files that differ, and is_written rewrites them. Give a directory to format the Clojure files in it and its subdirectories."
  [opts]
  (tools/format-code opts))

(defn- lint-code
  "Lint Clojure with clj-kondo, plus the compiler's reflection warnings.

Findings keep clj-kondo's own rule names. Reflection and boxed-math warnings only exist while code is compiled, so the code being linted is compiled in a namespace that is thrown away afterwards. With no paths and no source, the project's own source roots are linted."
  [opts]
  (tools/lint-code opts))

(defn- run-tests
  "Run the project's own tests, Lazytest or clojure.test, JVM or ClojureScript.

The project's test command runs in a clean JVM, unless this session already has a REPL for the project, which is reused. The command can use the Cognitect test-runner, Kaocha or Lazytest. Selecting a source file runs its test namespace. A selection that spans both runtimes is refused rather than silently trimmed. Counts are tests, not assertions.

With `coverage=True`, the tests run once in a clean JVM under the ClojureStorm compiler and Clofidence, never in a live REPL. This needs a deps.edn Lazytest runner and JVM tests. The result's `coverage` gives each file's covered expressions and branches, and its gaps: the code and the branches that never ran. The run also writes `target/coverage/clofidence.json`, which `graphify crap` reads.

The tests get the environment variables added by a before hook, when Vis provides hook variables. A live REPL is reused only when it was started with the same variables; otherwise the tests run in a clean JVM."
  [opts]
  (tools/run-tests opts))

(defn- repl-start
  "Start a project nREPL, or keep the live one.

The REPL is a child of the Clojure process that this extension keeps for the project, so it survives between calls. A live REPL is never replaced, because its state is the work. Stop it first when you want a new classpath. The REPL gets the environment variables added by a before hook, when Vis provides hook variables. Raises RuntimeError when the nREPL cannot start, with the cause, the command and the end of the launcher log."
  [opts]
  (tools/repl-start opts))

(defn- repl-status
  "Whether this project has a live REPL, and what launched it."
  [opts]
  (tools/repl-status opts))

(defn- repl-stop
  "Stop this project's REPL, or detach an nREPL it only attached to.

Safe when none is running. An external REPL is let go, never killed."
  [opts]
  (tools/repl-stop opts))

(defn- repl-connect
  "Attach to an nREPL you started yourself, without owning it.

Give the port, or a shadow-cljs build whose watch publishes its own port. An attachment lives beside the managed REPL for the same project, so attaching to a ClojureScript build never costs you the JVM REPL."
  [opts]
  (tools/repl-connect opts))

(defn- repl-eval
  "Evaluate code in the project's live REPL, keeping its state between calls.

Start the REPL first: evaluating without one is an error naming the project that has none. Without `cwd`, the evaluation uses the workspace project, or else the one other project with a running REPL. Reload a changed namespace yourself — a REPL serves the code it has loaded. Code with unbalanced delimiters is repaired first when its indentation shows the missing closers. When no repair is safe, the code is not evaluated and the error says why."
  [code opts]
  (tools/repl-eval code opts))

{:vis/extension
 {:name "vis-lang-clojure"
  :version "2.0.2"
  :description "Clojure tools: zprint and cljfmt formatting, clj-kondo lint, reader syntax checks, test runs and an nREPL."
  :category :tools
  :alias :clj
  :prompts {:python "- Clojure format, lint and test -> use these verbs, not shell.
- Format -> clj.format_code (`is_written=True` to write).
- Lint -> clj.lint_code (includes reflection warnings).
- Test -> clj.run_tests (`coverage=True` lists gaps per file). With a live REPL, reload changed namespaces with `(require ... :reload)` or stop it first.
- Evaluate -> clj.repl_eval after clj.repl_start or clj.repl_connect.
- REPL stays alive between calls -> clj.repl_status to check, clj.repl_stop to end."
            :babashka "- Use the Clojure tools to format, lint and run tests. Do not use the shell for these tasks.
- Format -> `(clj/format-code {:paths [\"src\"] :is-written true})` to write the changes.
- Lint -> `(clj/lint-code {})` (includes reflection warnings).
- Test -> `(clj/run-tests {:coverage true})` to list gaps per file. With a live REPL, reload changed namespaces with `(require ... :reload)` or stop the REPL first.
- Evaluate -> `(clj/repl-eval code {})` after `(clj/repl-start {})` or `(clj/repl-connect {:port port})`.
- A REPL stays active between calls. Check it with `(clj/repl-status {})`. Stop it with `(clj/repl-stop {})`."}
  :env ["VIS_LANG_CLOJURE_COMMAND"
        "MAVEN_LOCAL_REPO"
        "GITLIBS"
        "CLJ_CONFIG"
        "XDG_CONFIG_HOME"
        "JAVA_CMD"
        "JAVA_HOME"
        "SDKMAN_CANDIDATES_DIR"
        "SDKMAN_DIR"]
  :implementations {:python {:entry "extension.py"}}
  :tools [{:id :format_code
           :fn #'format-code
           :tag :mutation
           :activity {:presenter :format :label "Format Clojure code" :show-start false}
           :parameters [{:name :paths
                         :type [:array :string :null]
                         :required false
                         :default []
                         :doc "Files or directories to format."}
                        {:name :source
                         :type [:string :null]
                         :required false
                         :default nil
                         :doc "Format this text instead of files."}
                        {:name :cwd
                         :type :string
                         :required false
                         :default ""
                         :doc "Base directory for paths; defaults to the workspace."}
                        {:name :is_written
                         :type :boolean
                         :required false
                         :default false
                         :doc "Rewrite the files that differ."}]
           :result {"$ref" "https://vis.blockether.com/schema/language-result.json#/$defs/format_result"}}
          {:id :lint_code
           :fn #'lint-code
           :tag :verification
           :activity {:presenter :lint :label "Lint Clojure code"}
           :parameters [{:name :paths
                         :type [:array :string :null]
                         :required false
                         :default []
                         :aliases ["path" "file" "files"]
                         :doc "Files or directories to lint."}
                        {:name :source
                         :type :string
                         :required false
                         :default ""
                         :aliases ["code"]
                         :doc "Lint this text instead of files."}
                        {:name :cwd
                         :type :string
                         :required false
                         :default ""
                         :doc "Project directory; inferred from paths when empty."}]
           :result {"$ref" "https://vis.blockether.com/schema/language-result.json#/$defs/lint_result"}}
          {:id :run_tests
           :fn #'run-tests
           :tag :verification
           :activity {:presenter :tests :label "Run Clojure tests"}
           :parameters [{:name :paths
                         :type [:array :string :null]
                         :required false
                         :default []
                         :aliases ["path" "file" "files"]
                         :doc "Test files, directories or namespaces."}
                        {:name :cwd
                         :type :string
                         :required false
                         :default ""
                         :doc "Project directory; inferred from paths when empty."}
                        {:name :include
                         :type [:array :string :null]
                         :required false
                         :default []
                         :doc "Run only tests carrying these metadata keys."}
                        {:name :exclude
                         :type [:array :string :null]
                         :required false
                         :default []
                         :doc "Skip tests carrying these metadata keys."}
                        {:name :namespaces
                         :type [:array :string :null]
                         :required false
                         :default []
                         :aliases ["namespace" "ns"]
                         :doc "Test namespaces to run."}
                        {:name :vars
                         :type [:array :string :null]
                         :required false
                         :default []
                         :aliases ["var"]
                         :doc "Individual test names to run."}
                        {:name :aliases
                         :type [:array :string :null]
                         :required false
                         :default []
                         :aliases ["alias"]
                         :doc "deps.edn aliases to run under."}
                        {:name :build
                         :type :string
                         :required false
                         :default ""
                         :doc "shadow-cljs build, for ClojureScript tests."}
                        {:name :coverage
                         :type :boolean
                         :required false
                         :default false
                         :doc "Also measure coverage: expressions, branches and gaps."}
                        {:name :prefixes
                         :type [:array :string :null]
                         :required false
                         :default []
                         :aliases ["prefix"]
                         :doc "Namespace prefixes to measure; the project's source namespaces by default."}
                        {:name :timeout_s
                         :type :integer
                         :required false
                         :default 900
                         :doc "Seconds before the run is abandoned."}]
           :result {"$ref" "https://vis.blockether.com/schema/language-result.json#/$defs/test_result"}}
          {:id :repl_start
           :fn #'repl-start
           :tag :mutation
           :activity {:presenter :generic :label "Start Clojure REPL"}
           :parameters [{:name :cwd
                         :type :string
                         :required false
                         :default ""
                         :doc "Project directory to run the REPL in."}
                        {:name :aliases
                         :type [:array :string :null]
                         :required false
                         :default []
                         :aliases ["alias"]
                         :doc "deps.edn aliases; dev and test by default."}]
           :result {"$ref" "https://vis.blockether.com/schema/language-result.json#/$defs/repl_session"}}
          {:id :repl_status
           :fn #'repl-status
           :tag :observation
           :activity {:presenter :generic :label "Check Clojure REPL" :show-start false}
           :parameters [{:name :cwd
                         :type :string
                         :required false
                         :default ""
                         :doc "Project directory the REPL runs in."}]
           :result {"$ref" "https://vis.blockether.com/schema/language-result.json#/$defs/repl_session"}}
          {:id :repl_stop
           :fn #'repl-stop
           :tag :mutation
           :activity {:presenter :generic :label "Stop Clojure REPL" :show-start false}
           :parameters [{:name :cwd
                         :type :string
                         :required false
                         :default ""
                         :doc "Project directory the REPL runs in."}
                        {:name :build
                         :type :string
                         :required false
                         :default ""
                         :doc "Detach this shadow-cljs build instead."}]
           :result {"$ref" "https://vis.blockether.com/schema/language-result.json#/$defs/repl_session"}}
          {:id :repl_connect
           :fn #'repl-connect
           :tag :mutation
           :activity {:presenter :generic :label "Attach to Clojure REPL"}
           :parameters [{:name :cwd
                         :type :string
                         :required false
                         :default ""
                         :doc "Project directory the external REPL belongs to."}
                        {:name :port
                         :type :integer
                         :required false
                         :default 0
                         :doc "Port the external nREPL listens on."}
                        {:name :host
                         :type :string
                         :required false
                         :default ""
                         :doc "Host it listens on; localhost by default."}
                        {:name :build
                         :type :string
                         :required false
                         :default ""
                         :doc "shadow-cljs build to evaluate ClojureScript in."}]
           :result {"$ref" "https://vis.blockether.com/schema/language-result.json#/$defs/repl_session"}}
          {:id :repl_eval
           :fn #'repl-eval
           :tag :mutation
           :activity {:presenter :repl :label "Evaluate in Clojure REPL"}
           :parameters [{:name :code :type :string :required true :doc "Clojure to evaluate."}
                        {:name :cwd
                         :type :string
                         :required false
                         :default ""
                         :doc "Project directory the REPL runs in."}
                        {:name :ns
                         :type :string
                         :required false
                         :default ""
                         :doc "Namespace to evaluate in."}
                        {:name :timeout_ms
                         :type :integer
                         :required false
                         :default 30000
                         :doc "Milliseconds to wait for the answer."}]
           :result {"$ref" "https://vis.blockether.com/schema/language-result.json#/$defs/repl_result"}}]}}
