(ns vis-lang-clojure.bridge
  "Call the released Clojure CLI library inside the session jail."
  (:require [babashka.fs :as fs]
            [clojure.java.io :as io]
            [clojure.string :as str]
            [clojure.walk :as walk]
            [vis-lang-interface.host :as host]
            [vis-lang-interface.process :as process]
            [vis-lang-interface.runtime :as runtime]
            [vis.extension :as vis]))

(def ^:private version "2.1.1")
(def ^:private boot-timeout 300)
(def ^:private default-timeout 900)
(def ^:private processes (atom {}))
(def ^:private classpaths (atom {}))
(def ^:private process-lock (Object.))
(def ^:private boot-lock (Object.))
(def ^:private defaults {:timeout-s default-timeout})

(defn- configured
  [name]
  ;; Workspace .env values must never determine a tool executable or a jail grant.
  (when-let [host-env (ns-resolve 'vis.extension 'host-env)]
    (not-empty (str/trim (or (host-env name) "")))))

(defn call-env
  "Return the call's hook environment when the SDK provides it."
  []
  (if-let [read-env (ns-resolve 'vis.extension 'hook-env)]
    (or (read-env) {})
    {}))

(defn- home-path [& xs] (str (apply fs/path (fs/home) xs)))

(defn- configuration
  []
  (or (configured "CLJ_CONFIG")
      (when-let [xdg (configured "XDG_CONFIG_HOME")]
        (str (fs/path xdg "clojure")))
      (home-path ".clojure")))

(defn- cache-paths
  []
  {:repository (or (configured "MAVEN_LOCAL_REPO") (home-path ".m2" "repository"))
   :gitlibs (or (configured "GITLIBS") (home-path ".gitlibs"))
   :configuration (configuration)})

(defn- grantable?
  [state path]
  (and (fs/absolute? path)
       (let [p (fs/canonicalize path)]
         (and (fs/parent p) (not (fs/starts-with? (fs/home) p)) (not (fs/starts-with? state p))))))

(defn- writable-paths
  [boot {:keys [repository gitlibs configuration]}]
  (into [(str boot)]
        (filter #(grantable? boot %))
        (cond-> [repository gitlibs]
          (fs/directory? configuration)
          (conj configuration))))

(defn- asset [name] (slurp (io/resource (str "vis_lang_clojure/" name)) :encoding "UTF-8"))

(defn- copy-asset!
  [dir name]
  (let [target
        (fs/path dir name)

        content
        (asset (if (= "java" name) "java-launcher" name))]

    (when-not (and (fs/regular-file? target)
                   (not (fs/sym-link? target))
                   (= content (slurp (str target) :encoding "UTF-8")))
      (let [part (fs/create-temp-file {:dir (str (fs/parent target))})]
        (try (spit (str part) content :encoding "UTF-8")
             (fs/move part target {:replace-existing true})
             (finally (fs/delete-if-exists part)))))
    (str target)))

(defn- boot-dir
  []
  (let [dir (fs/path (vis/state-dir) version)]
    (fs/create-dirs dir)
    dir))

(defn- prepared
  [boot argv]
  (let [dir (fs/path boot "jail")]
    (fs/create-dirs (fs/path dir "bin"))
    (copy-asset! dir "VisTrust.java")
    (fs/set-posix-file-permissions (copy-asset! (fs/path dir "bin") "java") "rwx------")
    (into ["/bin/sh" (copy-asset! dir "jvm-preamble.sh")] argv)))

(defn- java-from
  [home]
  (when (seq home)
    (let [java (fs/path home "bin" "java")]
      (when (fs/executable? java) (str java)))))

(defn- macos-stub?
  [java]
  (and (= "Mac OS X" (System/getProperty "os.name"))
       (= "/usr/bin/java" (str (fs/real-path java)))
       (not-any? (fn [directory]
                   (and (fs/directory? directory)
                        (some #(java-from (fs/path % "Contents" "Home")) (fs/list-dir directory))))
                 ["/Library/Java/JavaVirtualMachines"
                  (home-path "Library" "Java" "JavaVirtualMachines")])))

(defn- java-command
  []
  (let [path-java
        (some-> (fs/which "java")
                str)

        sdkman
        (or (configured "SDKMAN_CANDIDATES_DIR")
            (str (fs/path (or (configured "SDKMAN_DIR") (home-path ".sdkman")) "candidates")))]

    (or (some-> (configured "JAVA_CMD")
                fs/which
                str)
        (java-from (configured "JAVA_HOME"))
        (when (and path-java (not (macos-stub? path-java))) path-java)
        (java-from (fs/path sdkman "java" "current"))
        (throw (ex-info "java is not on PATH. Install a JDK, or point JAVA_HOME at one." {})))))

(defn- clojure-command
  []
  (or (some-> (fs/which "clojure")
              str)
      (throw (ex-info (str "clojure is not on PATH. Install it from "
                           "https://clojure.org/guides/install_clojure.")
                      {}))))

(defn- launcher-paths
  [command install-path]
  (when command
    (let [found
          (fs/absolutize command)

          resolved
          (fs/real-path found)]

      (into [found resolved] (keep install-path) [found resolved]))))

(defn- jdk-home
  [java]
  (when-let [home (some-> java
                          fs/parent
                          fs/parent)]
    (when (fs/regular-file? (fs/path home "release")) home)))

(defn- clojure-lib
  [cli]
  (when-let [home (some-> cli
                          fs/parent
                          fs/parent)]
    (let [lib (fs/path home "lib" "clojure")]
      (when (fs/directory? lib) lib))))

(defn- read-paths
  [boot java clojure]
  (into []
        (comp (filter #(grantable? boot %)) (map str) (distinct))
        (concat (launcher-paths java jdk-home) (launcher-paths clojure clojure-lib))))

(defn- grants
  [boot paths java clojure]
  {:read-only (read-paths boot java clojure) :read-write (writable-paths boot paths)})

(defn- boot-environment
  [boot {:keys [repository gitlibs]} java scratch]
  (cond-> {"CLJ_CONFIG" (str (fs/path boot "config"))
           "CLJ_CACHE" (str (fs/path boot "cpcache"))
           "GITLIBS" gitlibs
           "VIS_LANG_CLOJURE_MAVEN_REPO" repository}
    java
    (assoc "JAVA_CMD" java)

    scratch
    (assoc "VIS_SESSION_TMPDIR"
      scratch "TMPDIR"
      scratch)))

(defn- classpath!
  [boot paths java clojure scratch]
  (locking boot-lock
    (let [cache-key [(str boot) (:repository paths) (:gitlibs paths) java clojure]]
      (or (get @classpaths cache-key)
          (let [coordinate (pr-str {:deps {'com.blockether/vis-lang-clojure {:mvn/version version}
                                           'com.blockether/parinferish {:mvn/version "0.2.4"}}
                                    :mvn/local-repo (:repository paths)})
                {:keys [is-ok out err]} (process/run
                                          (prepared boot [clojure "-Sdeps" coordinate "-Spath"])
                                          (assoc (grants boot paths java clojure)
                                            :cwd (str boot)
                                            :env (boot-environment boot paths java scratch)
                                            :timeout-s boot-timeout))
                resolved (last (remove str/blank? (map str/trim (str/split-lines out))))]

            (when-not (and is-ok resolved)
              (throw (ex-info (str "could not resolve com.blockether/vis-lang-clojure "
                                   version
                                   (when-let [said (not-empty (str/trim (or (not-empty err) out)))]
                                     (str "\n" said)))
                              {})))
            (swap! classpaths assoc cache-key resolved)
            resolved)))))

(defn- split-command
  [command]
  ;; Parse the override as arguments, not as a shell program. Quote every
  ;; resulting argument again when the shared process helper starts the JVM.
  (loop [[ch & rest]
         (seq command)

         state
         nil

         token
         nil

         argv
         []]

    (cond (nil? ch) (if state
                      (throw (ex-info "Unclosed quote in VIS_LANG_CLOJURE_COMMAND." {}))
                      (cond-> argv
                        (some? token)
                        (conj token)))
          (and (nil? state) (Character/isWhitespace ^char ch)) (recur rest
                                                                      nil
                                                                      nil
                                                                      (cond-> argv
                                                                        (some? token)
                                                                        (conj token)))
          (and (#{nil \"} state) (= ch \\))
          (let [[next-ch & tail] rest]
            (when-not next-ch (throw (ex-info "Incomplete escape in VIS_LANG_CLOJURE_COMMAND." {})))
            (if (or (nil? state) (#{\" \\} next-ch))
              (recur tail state (str token next-ch) argv)
              (recur rest state (str token ch) argv)))
          (and (nil? state) (#{\' \"} ch)) (recur rest ch (str token) argv)
          (= state ch) (recur rest nil token argv)
          :else (recur rest state (str token ch) argv))))

(defn- environment
  [boot paths java scratch]
  (assoc (boot-environment boot paths java scratch)
    "CLJ_CONFIG" (:configuration paths)
    "VIS_LANG_CLOJURE_IDLE_MINUTES" (str (quot (+ runtime/idle-limit-s 59) 60))
    "VIS_CLJ_REPL_IDLE_MS" (str (* runtime/idle-limit-s 1000))))

(defn- caller-id
  []
  (or (:session-id ((host/api 'caller)))
      (throw (ex-info "Clojure tools need a Vis session ID." {}))))

(defn- running? [live] (and live (runtime/running? (:runtime live))))

(defn serves?
  "Return true when this session has a live bridge for the project."
  [root]
  (boolean (running? (get @processes [(caller-id) root]))))

(defn served
  "List the live project bridges for the calling session."
  []
  (let [session (caller-id)]
    (sort (keep (fn [[[owner root] live]]
                  (when (and (= owner session) (running? live)) root))
                @processes))))

(defn- request!
  [live verb arg {:keys [op timeout-s] :or {timeout-s default-timeout}}]
  (let [id
        (str (random-uuid))

        payload
        (cond-> {:id id :verb verb :arg arg :root (:root live) :session (:session live)}
          (seq op)
          (assoc :op op))

        {:strs [ok result error]}
        (runtime/request (:runtime live) payload timeout-s {:wants id})]

    (if ok
      ;; The JVM API uses snake_case keys. Keep those names until the tool maps
      ;; them to the shared result records, which use kebab-case keywords.
      (walk/keywordize-keys result)
      (throw (ex-info (str (or (not-empty (get error "message")) (str verb " failed"))
                           (when (seq (get error "hint")) (str " — " (get error "hint"))))
                      {})))))

(defn- stop! [live] (when live (try (runtime/stop (:runtime live)) (catch Exception _))))

(defn- process-for
  [root]
  (locking process-lock
    (let [session
          (caller-id)

          key
          [session root]

          live
          (get @processes key)]

      (if (running? live)
        live
        (do
          (stop! live)
          (swap! processes dissoc key)
          (let [boot
                (boot-dir)

                paths
                (cache-paths)

                scratch
                (get (call-env) "VIS_SESSION_TMPDIR")

                override
                (configured "VIS_LANG_CLOJURE_COMMAND")

                java
                (if override (try (java-command) (catch Exception _ nil)) (java-command))

                clojure
                (if override
                  (some-> (fs/which "clojure")
                          str)
                  (clojure-command))

                argv
                (if override
                  (split-command override)
                  (into (cond-> [java]
                          scratch
                          (conj (str "-Djava.io.tmpdir=" scratch)))
                        ["-cp" (classpath! boot paths java clojure scratch)
                         "-Dclojure.main.report=stderr" "clojure.main" "-e"
                         (asset "repl_reader.clj")]))

                rt
                (runtime/start (prepared boot argv)
                               (assoc (grants boot paths java clojure)
                                 :cwd root
                                 :env (environment boot paths java scratch)))

                live
                {:runtime rt :root root :session (str "vis-lang-clojure-" session)}]

            (try (request! live "ping" {} {:timeout-s boot-timeout})
                 (swap! processes assoc key live)
                 live
                 (catch Exception e
                   (stop! live)
                   (throw (ex-info (str "vis-lang-clojure did not start in " root
                                        ": " (ex-message e))
                                   {}
                                   e))))))))))

(defn call!
  "Call the Clojure library. Retry only when a read or format did not reply."
  ([root verb arg] (call! root verb arg defaults))
  ([root verb arg opts]
   (try (request! (process-for root) verb arg opts)
        (catch clojure.lang.ExceptionInfo e
          (if (and (#{"ping" "format" "lint" "repl-check"} verb)
                   (= :runtime-gone (:type (ex-data e))))
            (request! (process-for root) verb arg opts)
            (throw e))))))

(defn check-source!
  "Ask the JVM reader to prove a delimiter repair before REPL evaluation."
  [root code]
  (let [checked (call! root "repl-check" {:code code})]
    (when-not (string? (:code checked))
      (throw (ex-info
               "The Clojure bridge did not return a source check. The code was not evaluated."
               {})))
    checked))
