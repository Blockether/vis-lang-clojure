(ns vis-lang-clojure.core
  "Clojure tools for Vis sessions that use Babashka."
  (:require [babashka.fs :as fs]
            [clojure.string :as str]
            [vis-lang-clojure.bridge :as bridge]
            [vis-lang-interface.changes :as changes]
            [vis-lang-interface.project :as project]
            [vis-lang-interface.results :as results]))

(def ^:private language "clojure")
(def ^:private markers ["deps.edn" "project.clj" "shadow-cljs.edn" "bb.edn" "build.boot" ".git"])

(defn- root
  ([cwd] (root cwd nil))
  ([cwd paths] (str (project/project-root (if (seq cwd) cwd (or (first paths) ".")) markers))))

(defn- named-from
  [base path]
  (let [p (fs/expand-home (fs/path path))]
    (if (fs/absolute? p) p (fs/path base p))))

(defn- resolve-base
  [cwd]
  (let [p (project/absolute-path (if (seq cwd) cwd "."))]
    (if (fs/exists? p) (fs/real-path p) (fs/normalize p))))

(defn format-code
  "Format source, or report and optionally write file changes."
  [{:keys [paths source cwd is-written]}]
  (let [paths (project/string-list paths)]
    (when (= (boolean (seq paths)) (some? source))
      (throw (ex-info "format_code requires paths or source, not both" {})))
    (when (and (some? source) is-written) (throw (ex-info "is_written requires paths" {})))
    (when (some str/blank? paths) (throw (ex-info "format_code paths must not be blank" {})))
    (let [base (resolve-base cwd)
          named (mapv #(named-from base %) paths)
          dir (root (when (or (seq cwd) (empty? named)) (str base)) (mapv str named))]

      (results/format-result
        (if (some? source)
          (let [{:keys [text]} (bridge/call! dir "format" {:code source})
                text (or text "")
                [added removed] (changes/line-changes source text)]

            {:language language
             :changed []
             :unchanged []
             :source text
             :lines-added added
             :lines-removed removed})
          (let [targets (mapv (fn [path]
                                (if (fs/starts-with? path dir)
                                  (or (not-empty (str (fs/relativize dir path))) ".")
                                  (str path)))
                              named)
                {:keys [files]}
                (bridge/call! dir "format" {:paths targets :write (boolean is-written)})
                changed (filter :changed files)
                [added removed] (reduce (fn [[adds rems] {:keys [before after]}]
                                          (let [[add rem] (changes/line-changes before after)]
                                            [(+ adds add) (+ rems rem)]))
                                        [0 0]
                                        changed)]

            {:language language
             :changed (mapv :path changed)
             :unchanged (mapv :path (remove :changed files))
             :is-written (boolean (some :wrote changed))
             :lines-added added
             :lines-removed removed}))))))

(defn- diagnostic
  [{:keys [file row col level message type provider]}]
  (results/diagnostic {:path (str file)
                       :line (or row 0)
                       :column (or col 0)
                       :level (if (#{"error" "warning" "info"} level) level "warning")
                       :message (str message)
                       :rule (str (or (not-empty type) provider))}))

(defn lint-code
  "Report clj-kondo findings and compiler warnings."
  [opts]
  (let [{:keys [paths source cwd]}
        (project/aliased (assoc project/path-aliases :code :source) opts)

        paths
        (project/string-list paths)

        arg
        (cond (seq source) {:code source}
              (seq paths) {:paths paths}
              :else {})

        {:keys [findings files]}
        (bridge/call! (root cwd paths) "lint" arg)]

    (results/lint-result
      {:language language :diagnostics (mapv diagnostic findings) :files (or files 0)})))

(defn- failure
  [{:keys [test ns file line message]}]
  (results/test-failure {:test (str (or (not-empty test) ns))
                         :path (str file)
                         :line (or line 0)
                         :message (str message)}))

(defn- gap
  [{:keys [line end_line kind detail]}]
  (results/coverage-gap {:line (or line 0)
                         :end-line (or end_line line 0)
                         :kind (or (not-empty kind) "expression")
                         :detail (str detail)}))

(defn- file-coverage
  [{:keys [path covered total branches_covered branches_total gaps]}]
  {:path (str path)
   :covered (or covered 0)
   :total (or total 0)
   :branches-covered (or branches_covered 0)
   :branches-total (or branches_total 0)
   :gaps (mapv gap gaps)})

(defn- coverage
  [{:keys [unit files report error] :as measured} dir]
  (when (and (seq measured) (not (seq error)))
    (results/coverage-result {:language language
                              :unit (or (not-empty unit) "expressions")
                              :files (mapv file-coverage files)
                              :report (if (seq report) (str (named-from dir report)) "")})))

(defn- add-output [a b] (str/join "\n\n" (remove empty? [a b])))

(defn- test-result
  [{:keys [failures total selected skipped fail output error timed_out is_pass] measured :coverage}
   elapsed dir]
  (let [failures
        (mapv failure failures)

        total
        (if (and total (not (zero? total))) total (or selected 0))

        output
        (if (and (seq error) (not (str/includes? (str output) error)))
          (add-output error output)
          (str output))]

    (when (and (seq error) (zero? total) (zero? (or fail 0)) (empty? failures) (not timed_out))
      (throw (ex-info output {})))
    (let [failed
          (if (and (not is_pass) (zero? (or fail 0))) (max 1 (count failures)) (or fail 0))

          total
          (max total failed)

          measured-result
          (coverage measured dir)

          output
          (if (and (some? measured) (not measured-result))
            (add-output output
                        (str "No coverage: "
                             (or (not-empty (:error measured)) "the library returned no coverage")))
            output)]

      (results/test-result {:language language
                            :total total
                            :passed (- total failed)
                            :failed failed
                            :skipped (or skipped 0)
                            :duration-ms elapsed
                            :failures failures
                            :output output
                            :coverage measured-result}))))

(def ^:private test-aliases
  (merge project/path-aliases
         {:namespace :namespaces :ns :namespaces :var :vars :alias :aliases :prefix :prefixes}))

(defn ^:dynamic *now-nanos* [] (System/nanoTime))

(defn run-tests
  "Run JVM or ClojureScript tests, and optionally measure Lazytest coverage."
  [opts]
  (let [{:keys [cwd build prefixes timeout-s paths] cover? :coverage :or {timeout-s 900} :as opts}
        (project/aliased test-aliases opts)

        paths
        (project/string-list paths)

        dir
        (root cwd paths)

        listed
        (into {}
              (keep (fn [k]
                      (when-let [xs (seq (project/string-list (get opts k)))]
                        [k (vec xs)])))
              [:include :exclude :namespaces :vars :aliases])

        margin
        (min 15 (/ (double timeout-s) 10))

        env
        (bridge/call-env)

        arg
        (cond-> (assoc listed :timeout_ms (max 1 (long (* 1000 (- timeout-s margin)))))
          (seq paths)
          (assoc :paths paths)

          (seq build)
          (assoc :build build)

          cover?
          (assoc :coverage {:prefixes (project/string-list prefixes)})

          (seq env)
          (assoc :env env))

        start
        (*now-nanos*)

        result
        (bridge/call! dir "test" arg {:timeout-s timeout-s})]

    (test-result result (quot (- (*now-nanos*) start) 1000000) dir)))

(defn- log-lines
  [{:keys [log log_tail]}]
  (cond-> []
    (seq log)
    (conj (str "Log: " log))

    (seq log_tail)
    (into (cons "Last output of the launcher:" (map str log_tail)))))

(defn- session
  [{:keys [status result port pid message log last_failure id cwd cmd]} dir]
  (let [running?
        (= status "up")

        failed?
        (and (seq last_failure) (not running?))

        happened
        (if (= result "status") (if running? "running" "not running") (str result))

        detail
        (cond-> [(str/replace happened "-" " ")]
          (and port (not (zero? port)))
          (conj (str "port " port))

          (and pid (not (zero? pid)))
          (conj (str "pid " pid))

          (seq message)
          (conj message)

          (and (= "starting" status) (seq log))
          (conj (str "log " log))

          failed?
          (conj (str "last start failed"
                     (when-some [exit (:exit last_failure)]
                       (str " (exit " exit ")")))))

        detail
        (str/join " · " (remove empty? detail))]

    (results/repl-session
      {:language language
       :id (or (not-empty id) dir)
       :directory (or (not-empty cwd) dir)
       :command (mapv str cmd)
       :is-running running?
       :detail (if failed? (str/join "\n" (cons detail (log-lines last_failure))) detail)})))

(defn- repl [dir op arg] (bridge/call! dir "repl" arg {:op op}))

(defn repl-start
  "Start a project nREPL, or keep the one that is active."
  [opts]
  (let [{:keys [cwd aliases]}
        (project/aliased {:alias :aliases} opts)

        dir
        (root cwd)

        env
        (bridge/call-env)

        arg
        (cond-> {}
          (seq (project/string-list aliases))
          (assoc :aliases (project/string-list aliases))

          (seq env)
          (assoc :env env))

        {:keys [result message cmd] :as reply}
        (repl dir "start" arg)]

    (when (#{"failed" "no-launcher"} result)
      (throw (ex-info (str/join "\n"
                                (into (cond-> [(or (not-empty message) "The nREPL did not start.")]
                                        (seq cmd)
                                        (conj (str "Command: " (str/join " " cmd))))
                                      (log-lines reply)))
                      {})))
    (session reply dir)))

(defn repl-status
  "Report whether a project has an active nREPL."
  [{:keys [cwd]}]
  (let [dir (root cwd)]
    (session (repl dir "status" {}) dir)))

(defn repl-stop
  "Stop a managed nREPL, or detach from an external nREPL."
  [{:keys [cwd build]}]
  (let [dir (root cwd)]
    (session (repl dir
                   "stop"
                   (cond-> {}
                     (seq build)
                     (assoc :build build)))
             dir)))

(defn repl-connect
  "Attach to an nREPL without taking ownership of the process."
  [{:keys [cwd port host build]}]
  (let [dir
        (root cwd)

        arg
        (cond-> {}
          (and port (not (zero? port)))
          (assoc :port port)

          (seq host)
          (assoc :host host)

          (seq build)
          (assoc :build build))]

    (session (repl dir "connect" arg) dir)))

(defn- has-repl? [dir] (and (bridge/serves? dir) (= "up" (:status (repl dir "status" {})))))

(defn- show-home
  [path]
  (let [home (str (fs/home))]
    (if (str/starts-with? path home) (str "~" (subs path (count home))) path)))

(defn- eval-root
  [cwd]
  (let [dir (root cwd)]
    (if (or (seq cwd) (has-repl? dir))
      dir
      (let [others (filter has-repl? (remove #{dir} (bridge/served)))]
        (when (next others)
          (throw (ex-info (str "no REPL running in "
                               (show-home dir)
                               "; REPLs run in "
                               (str/join ", " (map show-home others))
                               " — pass cwd to choose one")
                          {})))
        (or (first others) dir)))))

(defn- refused
  [dir code {:keys [line column message why]}]
  (let [current (session (when (bridge/serves? dir) (repl dir "status" {})) dir)]
    (results/repl-result
      {:language language
       :id (:id current)
       :value ""
       :output ""
       :code code
       :error (str "Line "
                   line
                   ", column "
                   column
                   ": "
                   message
                   ". The code was not evaluated.\n"
                   "No safe repair exists: "
                   why
                   ".\nBalance the delimiters, then evaluate again.")
       :duration-ms 0
       :is-running (:is-running current)})))

(defn- evaluated
  [dir code timeout-ms repairs reply]
  (let [{:keys [out err error_message context status timed_out repl value ms]}
        reply

        broke?
        (or (seq error_message) (some #{"eval-error"} status))

        named
        (str/join " " (remove str/blank? [error_message context]))

        error
        (when broke? (or (not-empty named) err))]

    (results/repl-result
      {:language language
       :id (or (not-empty repl) dir)
       :value (str value)
       :output (if broke? (str out) (str out err))
       :error (or (not-empty error) (when timed_out (str "Timed out after " timeout-ms " ms.")) "")
       :duration-ms (or ms 0)
       :is-running (not timed_out)
       :code (or (not-empty (:code reply)) code)
       :repairs (or repairs [])})))

(defn repl-eval
  "Check balance and evaluate code in the active project nREPL."
  [code {:keys [cwd ns timeout-ms] :or {timeout-ms 30000}}]
  (let [dir
        (eval-root cwd)

        {:keys [code repairs problem]}
        (bridge/check-source! dir code)]

    (if problem
      (refused dir code problem)
      (let [arg (cond-> {:code code :timeout_ms timeout-ms}
                  (seq ns)
                  (assoc :ns ns))]
        (evaluated dir
                   code
                   timeout-ms
                   repairs
                   (bridge/call! dir
                                 "repl-eval"
                                 arg
                                 {:timeout-s (max (+ (/ (double timeout-ms) 1000) 30) 60)}))))))
