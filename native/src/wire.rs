//! Framing of the JSON-lines protocol the Clojure CLI speaks.
//!
//! Request: `{"id","verb","root","session","op","arg"}` on one line in.
//! Answer:  `{"id","ok","result"|"error"}` on one line out.
//! Other lines the JVM writes stay in the log and are not answers.

use serde_json::Value;

/// The id of one request. It is unique inside a worker run.
#[must_use]
pub fn request_id(counter: u64, nanos: u128) -> String {
    format!("{nanos:x}-{counter}")
}

/// Take the answer with `id` out of `tail`, keeping the bytes after it.
///
/// Lines that are not that answer are dropped: a request is answered once, and
/// one worker sends one request at a time to a process.
pub fn take_answer(tail: &mut String, id: &str) -> Option<Value> {
    let mut start = 0;
    while let Some(end) = tail[start..].find('\n') {
        let line = &tail[start..start + end];
        if let Some(answer) = answer(line, id) {
            *tail = tail[start + end + 1..].to_owned();
            return Some(answer);
        }
        start += end + 1;
    }
    None
}

/// One answer line, when it answers `id`.
fn answer(line: &str, id: &str) -> Option<Value> {
    let line = line.trim();
    if !line.starts_with('{') {
        return None;
    }
    let value: Value = serde_json::from_str(line).ok()?;
    let matches = value.get("id").and_then(Value::as_str) == Some(id)
        && value.get("ok").and_then(Value::as_bool).is_some();
    matches.then_some(value)
}

/// Split a configured command into words, keeping quoted runs whole.
#[expect(
    clippy::excessive_nesting,
    reason = "one loop walks the text: quotes, escapes and word ends"
)]
pub fn split_command(text: &str) -> Vec<String> {
    let mut words = Vec::new();
    let mut word = String::new();
    let mut quote: Option<char> = None;
    let mut started = false;
    let mut chars = text.chars();
    while let Some(ch) = chars.next() {
        if let Some(open) = quote {
            match ch {
                ch if ch == open => {
                    quote = None;
                    started = true;
                }
                '\\' => {
                    if let Some(next) = chars.next() {
                        word.push(next);
                    }
                }
                ch => word.push(ch),
            }
        } else if ch.is_whitespace() {
            if started {
                words.push(std::mem::take(&mut word));
                started = false;
            }
        } else if ch == '"' || ch == '\'' {
            quote = Some(ch);
            started = true;
        } else if ch == '\\' {
            if let Some(next) = chars.next() {
                word.push(next);
                started = true;
            }
        } else {
            word.push(ch);
            started = true;
        }
    }
    if started {
        words.push(word);
    }
    words
}

const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

/// Decode the standard base64 that a gateway reply carries.
#[must_use]
pub fn base64_decode(text: &str) -> Option<Vec<u8>> {
    let mut sextets = Vec::new();
    for byte in text.bytes().filter(|byte| !byte.is_ascii_whitespace()) {
        if byte == b'=' {
            break;
        }
        sextets.push(u32::try_from(ALPHABET.iter().position(|&c| c == byte)?).ok()?);
    }
    let mut out = Vec::new();
    for quad in sextets.chunks(4) {
        let keep = match quad.len() {
            4 => 3,
            3 => 2,
            2 => 1,
            _ => return None,
        };
        let word = quad
            .iter()
            .chain(std::iter::repeat(&0))
            .take(4)
            .fold(0_u32, |acc, &sextet| acc << 6 | sextet);
        let [_, first, second, third] = word.to_be_bytes();
        out.extend([first, second, third].into_iter().take(keep));
    }
    Some(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_answer_keeps_the_bytes_that_follow_it() {
        let mut tail = String::new();
        assert!(take_answer(&mut tail, "a").is_none());
        tail.push_str(
            "noise\n{\"id\":\"a\",\"ok\":true,\"result\":{\"ping\":true}}\n{\"id\":\"b\"",
        );
        let answer = take_answer(&mut tail, "a").unwrap();
        assert_eq!(answer["result"]["ping"], serde_json::json!(true));
        assert_eq!(tail, "{\"id\":\"b\"");
    }

    #[test]
    fn another_requests_answer_is_not_ours() {
        let mut tail = "{\"id\":\"b\",\"ok\":true}\n".to_owned();
        assert!(take_answer(&mut tail, "a").is_none());
        assert!(tail.starts_with("{\"id\":\"b\""));
    }

    #[test]
    fn an_incomplete_line_waits_for_its_end() {
        let mut tail = "{\"id\":\"a\",\"ok\":tr".to_owned();
        assert!(take_answer(&mut tail, "a").is_none());
        tail.push_str("ue}\n");
        assert!(take_answer(&mut tail, "a").is_some());
        assert!(tail.is_empty());
    }

    #[test]
    fn a_gateway_reply_decodes_padded_and_bare_base64() {
        assert_eq!(base64_decode("eyJpZCI6MX0=").unwrap(), br#"{"id":1}"#);
        assert_eq!(base64_decode("aGk").unwrap(), b"hi");
        assert_eq!(base64_decode("").unwrap(), b"");
        assert!(base64_decode("a$b").is_none());
    }

    #[test]
    fn a_command_splits_on_quotes_and_escapes() {
        assert_eq!(split_command("java -Xmx1g"), ["java", "-Xmx1g"]);
        assert_eq!(
            split_command("java -Dx=\"a b\" 'c d'"),
            ["java", "-Dx=a b", "c d"]
        );
        assert_eq!(split_command("a\\ b"), ["a b"]);
    }
}
