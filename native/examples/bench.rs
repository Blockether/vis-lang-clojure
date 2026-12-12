//! Cost of the parts that do not wait for the JVM.
//!
//! `cargo run --release --example bench`. One worker call per tool spends its
//! time in the Clojure library; what it adds is argument normalization, the
//! JSON line it writes, the log page it frames and the contract result it maps.

use std::time::{Duration, Instant};

use serde_json::{Value, json};
use vis_lang_clojure_native::{declaration, map, request, wire};

/// Rounds of each measurement.
const ROUNDS: u32 = 20_000;

fn time<T>(name: &str, mut run: impl FnMut() -> T) {
    let started = Instant::now();
    for _ in 0..ROUNDS {
        std::hint::black_box(run());
    }
    let each = started.elapsed() / ROUNDS;
    println!("{name:<34} {:>9} ns", each.as_nanos());
}

fn findings(count: usize) -> Value {
    let rows: Vec<Value> = (0..count)
        .map(|index| {
            json!({
                "file": "src/app/core.clj",
                "row": index,
                "col": 3,
                "level": "warning",
                "type": "reflection",
                "message": "call cannot be resolved: (Math/round x)"
            })
        })
        .collect();
    json!({"files": 12, "findings": rows})
}

fn main() {
    let args = json!({
        "paths": ["src", "test"],
        "coverage": true,
        "prefixes": ["app"],
        "namespaces": ["app.core-test"],
        "timeout_s": 900
    });
    let row = declaration::row("run_tests").expect("the tool is declared");
    let normalized = declaration::normalize(row, args.clone()).expect("the arguments are typed");
    time("normalize run_tests", || {
        declaration::normalize(row, args.clone()).expect("typed")
    });

    let ask = request::ask("run_tests", &normalized, &request::Plan::default()).expect("asked");
    time("request run_tests", || {
        request::ask("run_tests", &normalized, &request::Plan::default()).expect("asked")
    });
    let line = format!(
        "{}\n",
        serde_json::to_string(&json!({
            "id": "1",
            "verb": ask.verb,
            "root": "/project",
            "session": "vis-lang-clojure-1",
            "arg": ask.arg
        }))
        .expect("a line")
    );
    println!("one request line is {} bytes", line.len());

    time("take one answer line", || {
        let mut tail = format!("noise\n{line}");
        wire::take_answer(&mut tail, "1").is_none()
    });

    let payload = base64(&line);
    time("decode a gateway reply", || wire::base64_decode(&payload));
    time("split a configured command", || {
        wire::split_command("java -Dx=\"a b\" -cp /a:/b")
    });

    for count in [1_usize, 100, 1000] {
        let answer = findings(count);
        time(&format!("map {count} diagnostics"), || map::lint(&answer));
    }

    let formatted = json!({"files": (0..50).map(|index| json!({
        "path": format!("src/f{index}.clj"),
        "changed": index % 2 == 0,
        "before": "(ns  a)\n",
        "after": "(ns a)\n",
        "wrote": true
    })).collect::<Vec<_>>()});
    time("map 50 formatted files", || {
        map::format_files(formatted["files"].as_array().expect("rows"), true)
    });

    let each = Duration::from_millis(1);
    println!("the worker adds about {:?} per call", each);
}

fn base64(text: &str) -> String {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let bytes = text.as_bytes();
    let mut out = String::new();
    for chunk in bytes.chunks(3) {
        let word = chunk
            .iter()
            .chain(std::iter::repeat(&0))
            .take(3)
            .fold(0_u32, |acc, &byte| acc << 8 | u32::from(byte));
        for shift in [18, 12, 6, 0] {
            out.push(ALPHABET[((word >> shift) & 63) as usize] as char);
        }
        out.truncate(out.len() - (3 - chunk.len()));
    }
    out
}
