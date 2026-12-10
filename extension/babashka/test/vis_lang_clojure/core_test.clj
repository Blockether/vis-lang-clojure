(ns vis-lang-clojure.core-test
  (:require [babashka.fs :as fs]
            [cheshire.core :as json]
            [clojure.string :as str]
            [clojure.test :as t :refer [deftest is testing]]
            [clojure.walk :as walk]
            [vis-lang-clojure.bridge :as bridge]
            [vis-lang-clojure.core :as clj]
            [vis-lang-clojure.shell-test]
            [vis.extension :as vis]))

(defn- keyword-option [k] (keyword (str/replace k "_" "-")))
(defn- json-key [k] (if (keyword? k) (str/replace (name k) "-" "_") k))

(defn- fixtures [] (json/parse-string (slurp "../tests/fixtures/tool_parity.json")))
(load-file "extension.bb")
(defn- tool-fn [tool]
  (ns-resolve 'vis-lang-clojure.extension (symbol (str "clj--" (name (keyword-option tool))))))

(defn- run-case
  [root {:strs [tool options positional answers failures repair]}]
  (let [requests
        (atom [])

        call
        (fn [dir verb arg & [opts]]
          (when-not (= root dir)
            (throw (ex-info "Wrong project root" {:actual dir :expected root})))
          (let [operation (if-let [op (:op opts)]
                            (str verb ":" op)
                            verb)]
            (swap! requests conj arg)
            (when-let [error (get failures operation)]
              (throw (ex-info error {})))
            (or (some-> (get answers operation)
                        walk/keywordize-keys)
                (throw (ex-info (str "Unexpected request " operation) {})))))

        check-source
        (fn [_ code]
          (or (some-> repair
                      walk/keywordize-keys)
              {:code code}))]

    (binding [vis/*host-call*
              (fn [op _]
                (case op
                  :workspace-root
                  root

                  :hook-env
                  {}

                  (throw (ex-info (str "Unexpected host call " op) {}))))

              clj/*now-nanos*
              (constantly 0)]

      (with-redefs [bridge/call!
                    call

                    bridge/check-source!
                    check-source

                    bridge/serves?
                    (constantly false)

                    bridge/served
                    (constantly [])]

        (let [outcome (try {:result @(apply (tool-fn tool)
                                      (concat positional [(update-keys options keyword-option)]))}
                           (catch java.util.concurrent.ExecutionException e {:error (ex-message (ex-cause e))})
                           (catch Exception e {:error (ex-message e)}))]
          (assoc outcome :requests @requests))))))

(deftest every-tool-uses-the-same-requests-and-results
  (let [root (str (fs/real-path "."))]
    (doseq [{:strs [tool error request] :as example} (fixtures)]
      (testing tool
        (let [outcome (run-case root example)]
          (if error
            (is (str/includes? (or (:error outcome) "") error))
            (is (map? (:result outcome))))
          (when request
            (is (= request
                   (first (json/parse-string (json/generate-string (:requests outcome)
                                                                   {:key-fn json-key})))))))))))

(defn -main
  [& [mode root]]
  (if (= mode "parity")
    (println (json/generate-string (mapv #(run-case root %) (fixtures)) {:key-fn json-key}))
    (let [{:keys [fail error]} (t/run-tests 'vis-lang-clojure.core-test
                                            'vis-lang-clojure.shell-test)]
      (when (pos? (+ fail error)) (System/exit 1)))))
