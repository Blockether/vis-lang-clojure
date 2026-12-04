(ns vis-lang-clojure.extension
  (:require [vis-lang-clojure.core :as tools]))

(def vis-prompt
  "- Use the Clojure tools to format, lint and run tests. Do not use the shell for these tasks.\n- Format -> `(clj/format-code {:paths [\"src\"] :is-written true})` to write the changes.\n- Lint -> `(clj/lint-code {})` (includes reflection warnings).\n- Test -> `(clj/run-tests {:coverage true})` to list gaps per file. With a live REPL, reload changed namespaces with `(require ... :reload)` or stop the REPL first.\n- Evaluate -> `(clj/repl-eval code {})` after `(clj/repl-start {})` or `(clj/repl-connect {:port port})`.\n- A REPL stays active between calls. Check it with `(clj/repl-status {})`. Stop it with `(clj/repl-stop {})`.")

(defn- clj--format-code
  [opts]
  (tools/format-code opts))

(defn- clj--lint-code
  [opts]
  (tools/lint-code opts))

(defn- clj--run-tests
  [opts]
  (tools/run-tests opts))

(defn- clj--repl-start
  [opts]
  (tools/repl-start opts))

(defn- clj--repl-status
  [opts]
  (tools/repl-status opts))

(defn- clj--repl-stop
  [opts]
  (tools/repl-stop opts))

(defn- clj--repl-connect
  [opts]
  (tools/repl-connect opts))

(defn- clj--repl-eval
  [code opts]
  (tools/repl-eval code opts))
