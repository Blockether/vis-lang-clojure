(ns vis-lang-clojure.shell-test
  "Exercise the released JVM through the test SDK and real FIFOs."
  (:require [babashka.fs :as fs]
            [babashka.process :as proc]
            [clojure.string :as str]
            [clojure.test :refer [deftest is]]
            [vis-lang-clojure.bridge :as bridge]
            [vis-lang-clojure.core :as clj]
            [vis.extension :as vis])
  (:import [java.util.concurrent TimeUnit]))

(defn- snapshot
  [tasks id seconds]
  (when-let [{:keys [proc] :as child} (get @tasks id)]
    (if (.waitFor ^Process proc (long (* 1000 seconds)) TimeUnit/MILLISECONDS)
      (let [{:keys [exit out]} @child]
        {"id" id "status" "finished" "exit" exit "out" out})
      {"id" id "status" "running"})))

(defn- test-host
  [tasks root state scratch]
  (fn [op payload]
    (case op
      :caller
      {"session_id" (str root) "turn" 1 "is_child" true}

      :workspace-root
      (str root)

      :state-dir
      (str state)

      :host-env
      (System/getenv payload)

      :hook-env
      {"VIS_SESSION_TMPDIR" (str scratch) "TMPDIR" (str scratch)}

      :temp-dir
      (str scratch)

      :shell-attach
      (snapshot tasks payload 0)

      :shell-wait
      (let [[id wait] payload]
        (snapshot tasks id wait))

      :shell-cancel
      (when-let [child (get @tasks payload)]
        (proc/destroy-tree child))

      :shell
      (let [[line {:keys [cwd env shell-id timeout-secs read-only read-write]}]
            payload

            id
            (or shell-id (str (random-uuid)))

            child
            (proc/process ["/bin/sh" "-c" line]
                          (cond-> {:dir cwd :out :string :err :out}
                            env
                            (assoc :extra-env env)))]

        (swap! tasks assoc
          id
          (assoc child
            ::read-only read-only
            ::read-write read-write))
        (snapshot tasks id (or timeout-secs 0)))

      (throw (ex-info (str "Unexpected test SDK call " op) {})))))

(defn- wait-for-repl
  [started]
  (loop [status
         started

         attempts
         100]

    (if (or (:is-running status)
            (zero? attempts)
            (str/includes? (:detail status) "last start failed"))
      status
      (do (Thread/sleep 100) (recur (clj/repl-status {}) (dec attempts))))))

(deftest real-jvm-tools-share-a-jailed-shell
  (when (= "1" (System/getenv "VIS_CLOJURE_BB_JVM_TESTS"))
    (let [temp
          (fs/real-path (fs/create-temp-dir))

          root
          (fs/create-dir (fs/path temp "project"))

          state
          (fs/create-dir (fs/path temp "state"))

          scratch
          (fs/create-dir (fs/path temp "scratch"))

          tasks
          (atom {})]

      (try
        (spit (str (fs/path root "deps.edn")) "{}\n")
        (binding [vis/*host-call* (test-host tasks root state scratch)]
          (is (= "(defn f []\n  1)"
                 (str/trim (:source (clj/format-code {:source "(defn f []\n1)"})))))
          (is (false? (:is-running (clj/repl-status {}))))
          (let [launches (filter #(seq (::read-only %)) (vals @tasks))]
            (is (every? #(some #{(str (fs/which "clojure"))} (::read-only %)) launches))
            (is (<= 2 (count launches)))
            (is (not-any? #(some #{(str (fs/which "clojure"))} (::read-write %)) launches)))
          (is (= {:code "(defn twice [x]\n  (let [y (inc x)]\n    (* y 2)))\n"
                  :repairs ["line 3 added `)` → `(* y 2)))`"]}
                 (bridge/check-source! (str root)
                                       "(defn twice [x]\n  (let [y (inc x)]\n    (* y 2))\n")))
          (let [refused (clj/repl-eval "(println \"hi)" {})]
            (is (not (:is-running refused)))
            (is (str/starts-with? (:error refused) "Line 1, column 14: EOF while reading string.")))
          (is (= "#=(+ 1 2)" (:code (bridge/check-source! (str root) "#=(+ 1 2)"))))
          (is (= {:code "(list ::app/value)" :repairs ["line 1 added `)` → `(list ::app/value)`"]}
                 (bridge/check-source! (str root) "(list ::app/value")))
          (let [started (wait-for-repl (clj/repl-start {}))]
            (is (:is-running started) (:detail started))
            (when (:is-running started)
              (let [value (clj/repl-eval "(+ 20 22" {})]
                (is (= "42" (:value value)) (:error value))
                (is (= ["line 1 added `)` → `(+ 20 22)`"] (:repairs value))))))
          (is (false? (:is-running (clj/repl-stop {})))))
        (finally (doseq [[_ child] @tasks]
                   (when (.isAlive ^Process (:proc child)) (proc/destroy-tree child)))
                 (fs/delete-tree temp))))))
