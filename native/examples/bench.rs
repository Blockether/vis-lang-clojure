//! Cost of the parts that do not wait for the JVM.
//!
//! `cargo run --release --example bench`. One worker call per tool spends its
//! time in the Clojure library; what it adds is argument normalization, the
//! JSON line it writes, the log page it frames and the contract result it maps.

use std::time::{Duration, Instant};

use serde_json::{Value, json};
use vis_lang_clojure_native::{declaration, map, request, wire};

/// Rounds of a measurement that does `work` items, at least one.
///
/// One round costs about as much as one item, so a heavy answer runs fewer
/// rounds and the whole bench stays under a minute.
fn rounds(work: u32) -> u32 {
    (2_000_000 / work.max(1)).clamp(200, 20_000)
}

fn time<T>(name: &str, work: u32, mut run: impl FnMut() -> T) {
    let rounds = rounds(work);
    let started = Instant::now();
    for _ in 0..rounds {
        std::hint::black_box(run());
    }
    let each = started.elapsed() / rounds;
    println!("{name:<34} {:>9} ns  ({rounds} rounds)", each.as_nanos());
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
    time("normalize run_tests", 1, || {
        declaration::normalize(row, args.clone()).expect("typed")
    });

    let ask = request::ask("run_tests", &normalized, &request::Plan::default()).expect("asked");
    time("request run_tests", 1, || {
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

    let log = format!("WARNING: implicit use\n{line}");
    time("find the answer in the log", 1, || {
        wire::find_answer(&log, "1").is_some()
    });

    let payload = base64(&line);
    time("decode a gateway reply", 1, || {
        wire::base64_decode(&payload)
    });
    time("split a configured command", 1, || {
        wire::split_command("java -Dx=\"a b\" -cp /a:/b")
    });

    for count in [1_usize, 100, 1000] {
        let answer = findings(count);
        time(&format!("map {count} diagnostics"), count as u32, || {
            map::lint(&answer)
        });
    }

    let formatted = json!({"files": (0..50).map(|index| json!({
        "path": format!("src/f{index}.clj"),
        "changed": index % 2 == 0,
        "before": "(ns  a)\n",
        "after": "(ns a)\n",
        "wrote": true
    })).collect::<Vec<_>>()});
    time("map 50 formatted files", 50, || {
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
