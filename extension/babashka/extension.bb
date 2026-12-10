(ns vis-lang-clojure.extension
  (:require [vis-lang-clojure.core :as tools]))

(def vis-prompt
  "- Use the Clojure tools to format, lint and run tests. Do not use the shell for these tasks.\n- Format -> `(clj/format-code {:paths [\"src\"] :is-written true})` to write the changes.\n- Lint -> `(clj/lint-code {})` (includes reflection warnings).\n- Test -> `(clj/run-tests {:coverage true})` to list gaps per file. With a live REPL, reload changed namespaces with `(require ... :reload)` or stop the REPL first.\n- Evaluate -> `(clj/repl-eval code {})` after `(clj/repl-start {})` or `(clj/repl-connect {:port port})`.\n- A REPL stays active between calls. Check it with `(clj/repl-status {})`. Stop it with `(clj/repl-stop {})`.")

(defn- ^:vis/async clj--format-code
  [opts]
  (future
    (tools/format-code opts)))

(defn- ^:vis/async clj--lint-code
  [opts]
  (future
    (tools/lint-code opts)))

(defn- ^:vis/async clj--run-tests
  [opts]
  (future
    (tools/run-tests opts)))

(defn- ^:vis/async clj--repl-start
  [opts]
  (future
    (tools/repl-start opts)))

(defn- ^:vis/async clj--repl-status
  [opts]
  (future
    (tools/repl-status opts)))

(defn- ^:vis/async clj--repl-stop
  [opts]
  (future
    (tools/repl-stop opts)))

(defn- ^:vis/async clj--repl-connect
  [opts]
  (future
    (tools/repl-connect opts)))

(defn- ^:vis/async clj--repl-eval
  [code opts]
  (future
    (tools/repl-eval code opts)))
