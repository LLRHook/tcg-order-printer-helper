//! Browser-facing transport and validation. PDF, ledger and CUPS processing
//! stay in one persistent Python worker, with no per-message process launch.
use base64::{alphabet, engine::GeneralPurpose, engine::GeneralPurposeConfig, Engine as _};
use serde_json::{json, Value};
use std::env;
use std::fs;
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{self, Receiver, SyncSender};
use std::thread::{self, JoinHandle};
use std::time::Duration;

const MAX_MESSAGE: usize = 24 * 1024 * 1024;
const MAX_PDF: usize = 16 * 1024 * 1024;
const MAX_REPLY: usize = 1024 * 1024;
const VERSION: &str = env!("CARGO_PKG_VERSION");

#[derive(Debug, PartialEq)]
enum FrameError {
    Truncated,
    TooLarge,
    Io,
}

fn read_frame(input: &mut impl Read, limit: usize) -> Result<Option<Vec<u8>>, FrameError> {
    let mut header = [0; 4];
    loop {
        match input.read(&mut header[..1]) {
            Ok(0) => return Ok(None),
            Ok(_) => break,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(_) => return Err(FrameError::Io),
        }
    }
    input
        .read_exact(&mut header[1..])
        .map_err(|_| FrameError::Truncated)?;
    let length = u32::from_ne_bytes(header) as usize;
    if length == 0 || length > limit {
        return Err(FrameError::TooLarge);
    }
    let mut body = vec![0; length];
    input
        .read_exact(&mut body)
        .map_err(|_| FrameError::Truncated)?;
    Ok(Some(body))
}

fn write_frame(output: &mut impl Write, value: &Value, limit: usize) -> io::Result<()> {
    let data = serde_json::to_vec(value)?;
    if data.len() > limit {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "reply too large",
        ));
    }
    output.write_all(&(data.len() as u32).to_ne_bytes())?;
    output.write_all(&data)?;
    output.flush()
}

fn rejection(code: &str) -> Value {
    json!({"ok":false,"error":code})
}

fn origin_id(origin: &str) -> Option<&str> {
    let id = origin.strip_prefix("chrome-extension://")?;
    let id = id.strip_suffix('/').unwrap_or(id);
    (id.len() == 32 && id.bytes().all(|b| (b'a'..=b'p').contains(&b))).then_some(id)
}

fn config(state: &Path) -> Option<Value> {
    // Settings are small. Do not allocate based on an unbounded local file.
    let file = fs::File::open(state.join("config.json")).ok()?;
    let mut bytes = Vec::new();
    file.take(65537).read_to_end(&mut bytes).ok()?;
    if bytes.len() > 65536 {
        return None;
    }
    serde_json::from_slice(&bytes).ok()
}

fn origin_allowed(origin: &str, conf: &Value) -> bool {
    let Some(id) = origin_id(origin) else {
        return false;
    };
    conf.get("extension_ids")
        .and_then(Value::as_array)
        .is_some_and(|ids| ids.iter().any(|value| value.as_str() == Some(id)))
}

fn config_error(conf: &Value) -> Option<&'static str> {
    if !conf.is_object() {
        return Some("SETUP_REQUIRED");
    }
    if conf["printer"].as_str().is_none_or(|s| s.is_empty()) {
        return Some("PRINTER_NOT_CONFIGURED");
    }
    if !conf["return_address"].as_array().is_some_and(|lines| {
        (2..=4).contains(&lines.len())
            && lines
                .iter()
                .all(|v| v.as_str().is_some_and(|s| !s.trim().is_empty()))
    }) {
        return Some("RETURN_ADDRESS_NOT_CONFIGURED");
    }
    if let Some(options) = conf.get("lp_options") {
        if !options.as_array().is_some_and(|values| {
            values
                .iter()
                .all(|v| v.as_str().is_some_and(|s| !s.trim().is_empty()))
        }) {
            return Some("SETUP_REQUIRED");
        }
    }
    if conf
        .get("retention_days")
        .is_some_and(|days| days.as_u64().is_none())
    {
        return Some("SETUP_REQUIRED");
    }
    None
}

fn order_id(value: &str) -> bool {
    value.len() == 21
        && value.bytes().enumerate().all(|(i, b)| {
            if i == 8 || i == 15 {
                b == b'-'
            } else {
                b.is_ascii_uppercase() || b.is_ascii_digit()
            }
        })
}

fn request_id(value: &str) -> Option<String> {
    // Match the old UUID parser: 36 ASCII hex/hyphen characters representing
    // 32 hex digits, normalized to the canonical 8-4-4-4-12 form.
    if value.len() != 36 || !value.bytes().all(|b| b.is_ascii_hexdigit() || b == b'-') {
        return None;
    }
    let hex: String = value
        .chars()
        .filter(|c| *c != '-')
        .collect::<String>()
        .to_ascii_lowercase();
    if hex.len() != 32 {
        return None;
    }
    Some(format!(
        "{}-{}-{}-{}-{}",
        &hex[..8],
        &hex[8..12],
        &hex[12..16],
        &hex[16..20],
        &hex[20..]
    ))
}

fn validate(mut message: Value, conf: &Value) -> Result<Value, &'static str> {
    if !message.is_object() {
        return Err("INVALID_MESSAGE");
    }
    if let Some(code) = config_error(conf) {
        return Err(code);
    }
    match message["command"].as_str() {
        Some("ping") => return Ok(json!({"command":"ping"})),
        Some("print") => (),
        _ => return Err("UNSUPPORTED_COMMAND"),
    }
    if !message["orderId"].as_str().is_some_and(order_id) {
        return Err("INVALID_ORDER_REQUEST");
    }
    let token = message["requestId"]
        .as_str()
        .and_then(request_id)
        .ok_or("INVALID_ORDER_REQUEST")?;
    let encoded = message["pdfBase64"]
        .as_str()
        .filter(|s| s.len() <= MAX_MESSAGE)
        .ok_or("PDF_BYTES_REQUIRED")?;
    // Python's strict decoder accepts nonzero unused trailing bits; keep that
    // compatibility while rejecting whitespace, wrong padding and extra bytes.
    let decoder = GeneralPurpose::new(
        &alphabet::STANDARD,
        GeneralPurposeConfig::new().with_decode_allow_trailing_bits(true),
    );
    let raw = decoder
        .decode(encoded)
        .map_err(|_| "INVALID_PDF_ENCODING")?;
    if raw.len() > MAX_PDF
        || !raw.starts_with(b"%PDF-")
        || !raw[raw.len().saturating_sub(1024)..]
            .windows(5)
            .any(|w| w == b"%%EOF")
    {
        return Err("INVALID_OR_INCOMPLETE_PDF");
    }
    message["requestId"] = Value::String(token);
    // Unknown browser fields never become worker commands or responses.
    Ok(
        json!({"command":"print","orderId":message["orderId"],"requestId":message["requestId"],"pdfBase64":message["pdfBase64"]}),
    )
}

fn stable_error(code: &str) -> bool {
    matches!(
        code,
        "SETUP_REQUIRED"
            | "PRINTER_NOT_CONFIGURED"
            | "RETURN_ADDRESS_NOT_CONFIGURED"
            | "PRINTER_QUEUE_UNAVAILABLE"
            | "INVALID_MESSAGE"
            | "INVALID_ORDER_REQUEST"
            | "INVALID_PRINT_REQUEST"
            | "PDF_BYTES_REQUIRED"
            | "INVALID_PDF_ENCODING"
            | "INVALID_OR_INCOMPLETE_PDF"
            | "UNSUPPORTED_PACKING_SLIP"
            | "PDF_ORDER_MISMATCH"
            | "REQUEST_ID_ORDER_MISMATCH"
            | "REQUEST_ID_PDF_MISMATCH"
            | "PREVIOUS_SUBMISSION_NEEDS_QUEUE_CHECK"
            | "PRINTER_JOB_CANCELLED_OR_ABORTED"
            | "LOCAL_PRINT_HELPER_ERROR"
            | "UNSUPPORTED_COMMAND"
            | "MESSAGE_TOO_LARGE"
    )
}

fn worker_reply(reply: Value, request: &Value) -> Option<Value> {
    if reply["ok"] == false {
        if [
            "state",
            "orderId",
            "requestId",
            "job",
            "pages",
            "sheets",
            "reusedRequest",
            "printer",
            "helperVersion",
            "protocolVersion",
            "clickIdempotency",
        ]
        .iter()
        .any(|key| reply.get(*key).is_some())
        {
            return None;
        }
        let code = reply["error"].as_str()?;
        return stable_error(code).then(|| rejection(code));
    }
    if reply["ok"] != true || reply.get("error").is_some() {
        return None;
    }
    let keys: &[&str] = if request["command"] == "ping" {
        if reply["state"] != "ready"
            || reply["protocolVersion"] != 2
            || !reply["printer"].as_str().is_some_and(|s| {
                !s.trim().is_empty()
                    && s.len() <= 255
                    && !s.chars().any(|c| c.is_control() || c == '/' || c == '\\')
            })
            || reply.get("helperVersion").is_some_and(|v| {
                !v.as_str().is_some_and(|s| {
                    !s.is_empty()
                        && s.len() <= 80
                        && s.bytes()
                            .all(|b| b.is_ascii_alphanumeric() || b".-+_".contains(&b))
                })
            })
            || reply
                .get("clickIdempotency")
                .is_some_and(|v| v != "request-id")
        {
            return None;
        }
        &[
            "ok",
            "state",
            "printer",
            "helperVersion",
            "protocolVersion",
            "clickIdempotency",
        ]
    } else {
        if reply["orderId"] != request["orderId"]
            || reply["requestId"] != request["requestId"]
            || !matches!(
                reply["state"].as_str(),
                Some("completed" | "submitted" | "duplicate")
            )
            || reply["job"].as_str().is_none_or(|s| {
                s.is_empty()
                    || s.len() > 255
                    || s.chars()
                        .any(|c| c.is_control() || c.is_whitespace() || c == '/' || c == '\\')
            })
            || reply["pages"].as_u64().is_none_or(|n| n == 0)
            || reply
                .get("sheets")
                .is_some_and(|v| !v.is_null() && v.as_u64().is_none())
            || reply.get("reusedRequest").is_some_and(|v| !v.is_boolean())
        {
            return None;
        }
        &[
            "ok",
            "state",
            "orderId",
            "requestId",
            "job",
            "pages",
            "sheets",
            "reusedRequest",
        ]
    };
    let mut result = serde_json::Map::new();
    for key in keys {
        if let Some(value) = reply.get(key) {
            result.insert((*key).to_string(), value.clone());
        }
    }
    if request["command"] == "ping" {
        result.insert("nativeHost".into(), json!("rust"));
    }
    Some(Value::Object(result))
}

struct Worker {
    child: Child,
    requests: Option<SyncSender<Value>>,
    replies: Receiver<Result<Value, ()>>,
    writer: Option<JoinHandle<()>>,
    reader: Option<JoinHandle<()>>,
}

impl Worker {
    fn start(python: &Path, state: &Path, origin: &str) -> io::Result<Self> {
        let mut child = Command::new(python)
            .args(["-m", "tcg_order_printer_helper", "--state"])
            .arg(state)
            .args(["worker", origin])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            // Only validated replies reach the browser. Suppress processor
            // diagnostics too, so dependency errors cannot disclose paths.
            .stderr(Stdio::null())
            .spawn()?;
        let mut input = child
            .stdin
            .take()
            .ok_or_else(|| io::Error::other("worker pipe unavailable"))?;
        let mut output = child
            .stdout
            .take()
            .ok_or_else(|| io::Error::other("worker pipe unavailable"))?;
        let (requests, pending) = mpsc::sync_channel::<Value>(1);
        // Keep a single writer for this worker's lifetime. A stalled pipe must
        // not prevent the caller from reaching the exchange deadline.
        let writer = thread::spawn(move || {
            while let Ok(request) = pending.recv() {
                if write_frame(&mut input, &request, MAX_MESSAGE).is_err() {
                    break;
                }
            }
        });
        let (sender, replies) = mpsc::sync_channel(1);
        let reader = thread::spawn(move || loop {
            let reply = read_frame(&mut output, MAX_REPLY)
                .ok()
                .flatten()
                .and_then(|data| serde_json::from_slice(&data).ok())
                .ok_or(());
            let failed = reply.is_err();
            if sender.try_send(reply).is_err() || failed {
                break;
            }
        });
        Ok(Self {
            child,
            requests: Some(requests),
            replies,
            writer: Some(writer),
            reader: Some(reader),
        })
    }

    fn call(&mut self, request: &Value) -> Option<Value> {
        self.call_with_timeout(request, Duration::from_secs(120))
    }

    fn call_with_timeout(&mut self, request: &Value, timeout: Duration) -> Option<Value> {
        // There is only one outstanding call. Never wait on a full channel or
        // restart/resubmit after a timed-out write or reply.
        self.requests.as_ref()?.try_send(request.clone()).ok()?;
        let reply = self.replies.recv_timeout(timeout).ok()?.ok()?;
        worker_reply(reply, request)
    }
}

impl Drop for Worker {
    fn drop(&mut self) {
        self.requests.take();
        let _ = self.child.kill();
        let _ = self.child.wait();
        for handle in [self.writer.take(), self.reader.take()]
            .into_iter()
            .flatten()
        {
            // The owned worker has been reaped. An inherited pipe in a stuck
            // descendant must not turn cleanup into another unbounded wait.
            // The host exits on this failure; remaining I/O threads detach.
            if handle.is_finished() {
                let _ = handle.join();
            }
        }
    }
}

fn serve(
    input: &mut impl Read,
    output: &mut impl Write,
    state: &Path,
    python: &Path,
    origin: &str,
) -> i32 {
    if !config(state).is_some_and(|conf| origin_allowed(origin, &conf)) {
        return 2;
    }
    let mut worker = None;
    loop {
        let body = match read_frame(input, MAX_MESSAGE) {
            Ok(Some(body)) => body,
            Ok(None) => return 0,
            Err(FrameError::TooLarge) => {
                let _ = write_frame(output, &rejection("MESSAGE_TOO_LARGE"), MAX_REPLY);
                return 1;
            }
            Err(_) => return 1,
        };
        let message = serde_json::from_slice(&body)
            .map_err(|_| "INVALID_MESSAGE")
            .and_then(|message| validate(message, &config(state).unwrap_or(Value::Null)));
        let request = match message {
            Ok(request) => request,
            Err(code) => {
                if write_frame(output, &rejection(code), MAX_REPLY).is_err() {
                    return 1;
                }
                continue;
            }
        };
        if worker.is_none() {
            worker = Worker::start(python, state, origin).ok();
        }
        let reply = worker.as_mut().and_then(|w| w.call(&request));
        let failed = reply.is_none();
        if write_frame(
            output,
            &reply.unwrap_or_else(|| rejection("LOCAL_PRINT_HELPER_ERROR")),
            MAX_REPLY,
        )
        .is_err()
        {
            return 1;
        }
        // Never restart a failed worker within a session. A job may already
        // have reached CUPS; the durable Python ledger protects a later retry.
        if failed {
            return 1;
        }
    }
}

fn main() {
    std::panic::set_hook(Box::new(|_| eprintln!("Native print helper error")));
    let mut args = env::args_os().skip(1);
    let mut state = None;
    let mut python = None;
    let mut origin = None;
    while let Some(arg) = args.next() {
        if arg == "--version" {
            println!("tcg-order-printer-host {VERSION}");
            return;
        } else if arg == "--state" {
            state = args.next().map(PathBuf::from);
        } else if arg == "--python" {
            python = args.next().map(PathBuf::from);
        } else if origin.is_none() {
            origin = arg.into_string().ok();
        }
    }
    let code = match (state, python, origin) {
        (Some(state), Some(python), Some(origin)) => serve(
            &mut io::stdin().lock(),
            &mut io::stdout().lock(),
            &state,
            &python,
            &origin,
        ),
        _ => 2,
    };
    std::process::exit(code);
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    fn conf() -> Value {
        json!({"printer":"Label","return_address":["Example Shop","1 Example St"],"extension_ids":["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]})
    }
    fn message() -> Value {
        json!({"command":"print","orderId":"ABCD1234-EF5678-9ABCD","requestId":"ABCDEFAB-1234-4ABC-8ABC-ABCDEF123456",
               "pdfBase64":base64::engine::general_purpose::STANDARD.encode(b"%PDF-1.4\n%%EOF\n")})
    }
    #[test]
    fn fragmented_frames_and_eof() {
        struct Fragmented(Cursor<Vec<u8>>);
        impl Read for Fragmented {
            fn read(&mut self, b: &mut [u8]) -> io::Result<usize> {
                self.0.read(&mut b[..1])
            }
        }
        let mut frames = Vec::new();
        write_frame(&mut frames, &json!({"command":"ping"}), MAX_MESSAGE).unwrap();
        let mut input = Fragmented(Cursor::new(frames));
        assert!(read_frame(&mut input, MAX_MESSAGE).unwrap().is_some());
        assert_eq!(read_frame(&mut input, MAX_MESSAGE), Ok(None));
    }
    #[test]
    fn truncated_and_oversized_frames() {
        assert_eq!(
            read_frame(&mut Cursor::new(vec![1, 0]), MAX_MESSAGE),
            Err(FrameError::Truncated)
        );
        assert_eq!(
            read_frame(
                &mut Cursor::new(((MAX_MESSAGE + 1) as u32).to_ne_bytes()),
                MAX_MESSAGE
            ),
            Err(FrameError::TooLarge)
        );
        assert_eq!(
            read_frame(&mut Cursor::new(0u32.to_ne_bytes()), MAX_MESSAGE),
            Err(FrameError::TooLarge)
        );
    }
    #[test]
    fn origin_is_exact_and_requires_an_array() {
        for origin in [
            "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/",
            "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        ] {
            assert!(origin_allowed(origin, &conf()));
        }
        for origin in [
            "https://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/",
            "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/extra",
            "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaq/",
        ] {
            assert!(!origin_allowed(origin, &conf()));
        }
        assert!(!origin_allowed(
            "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/",
            &json!({"extension_ids":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
        ));
    }
    #[test]
    fn valid_request_normalizes_uuid_and_removes_extra_fields() {
        let mut request = message();
        request["path"] = json!("ignored private path");
        let validated = validate(request, &conf()).unwrap();
        assert_eq!(
            validated["requestId"],
            "abcdefab-1234-4abc-8abc-abcdef123456"
        );
        assert!(validated.get("path").is_none());
    }
    #[test]
    fn invalid_order_and_uuid_are_rejected() {
        for oid in [
            "ABCD1234-EF5678-9ABCDX",
            "abcd1234-EF5678-9ABCD",
            "ABCD1234-EF5678-9ABCé",
            "",
        ] {
            let mut m = message();
            m["orderId"] = json!(oid);
            assert_eq!(validate(m, &conf()).unwrap_err(), "INVALID_ORDER_REQUEST");
        }
        for token in [
            "------------------------------------",
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "12345678-1234-1234-1234-123456789ab-",
        ] {
            let mut m = message();
            m["requestId"] = json!(token);
            assert_eq!(validate(m, &conf()).unwrap_err(), "INVALID_ORDER_REQUEST");
        }
    }
    #[test]
    fn pdf_encoding_signature_completeness_and_size() {
        let mut m = message();
        m["pdfBase64"] = json!("%%%=");
        assert_eq!(validate(m, &conf()).unwrap_err(), "INVALID_PDF_ENCODING");
        for data in [b"not a pdf".as_slice(), b"%PDF-1.4\ntruncated".as_slice()] {
            let mut m = message();
            m["pdfBase64"] = json!(base64::engine::general_purpose::STANDARD.encode(data));
            assert_eq!(
                validate(m, &conf()).unwrap_err(),
                "INVALID_OR_INCOMPLETE_PDF"
            );
        }
        let mut data = b"%PDF-".to_vec();
        data.resize(MAX_PDF + 1, b' ');
        data.extend_from_slice(b"%%EOF");
        let mut m = message();
        m["pdfBase64"] = json!(base64::engine::general_purpose::STANDARD.encode(data));
        assert_eq!(
            validate(m, &conf()).unwrap_err(),
            "INVALID_OR_INCOMPLETE_PDF"
        );
    }
    #[test]
    fn setup_errors_preserve_codes() {
        assert_eq!(
            validate(json!({"command":"ping"}), &json!({})).unwrap_err(),
            "PRINTER_NOT_CONFIGURED"
        );
        assert_eq!(
            validate(json!({"command":"ping"}), &json!({"printer":"Label"})).unwrap_err(),
            "RETURN_ADDRESS_NOT_CONFIGURED"
        );
        let mut c = conf();
        c["retention_days"] = json!(false);
        assert_eq!(
            validate(json!({"command":"ping"}), &c).unwrap_err(),
            "SETUP_REQUIRED"
        );
    }
    #[test]
    fn worker_errors_are_allowlisted_and_success_is_correlated() {
        let request = validate(message(), &conf()).unwrap();
        assert!(worker_reply(json!({"ok":false,"error":"PRIVATE_PATH"}), &request).is_none());
        assert_eq!(
            worker_reply(
                json!({"ok":false,"error":"REQUEST_ID_PDF_MISMATCH","path":"private"}),
                &request
            ),
            Some(rejection("REQUEST_ID_PDF_MISMATCH"))
        );
        let reply = json!({"ok":true,"state":"completed","orderId":request["orderId"],"requestId":request["requestId"],"job":"Label-7","pages":2,"path":"private"});
        assert!(worker_reply(reply.clone(), &request)
            .unwrap()
            .get("path")
            .is_none());
        let mut wrong = reply;
        wrong["orderId"] = json!("ZZZZ9999-XX0000-12345");
        assert!(worker_reply(wrong, &request).is_none());
    }

    #[test]
    fn malformed_worker_metadata_and_hybrid_outcomes_are_rejected() {
        let request = validate(message(), &conf()).unwrap();
        let valid = json!({"ok":true,"state":"completed","orderId":request["orderId"],"requestId":request["requestId"],"job":"Label-7","pages":2});
        for (key, value) in [
            ("error", json!("PREVIOUS_SUBMISSION_NEEDS_QUEUE_CHECK")),
            ("error", Value::Null),
            (
                "sheets",
                json!({"privatePath":"/synthetic/private/slip.pdf"}),
            ),
            ("sheets", json!(-1)),
            ("reusedRequest", json!({"retrySafe":true})),
            ("reusedRequest", Value::Null),
        ] {
            let mut bad = valid.clone();
            bad[key] = value;
            assert!(worker_reply(bad, &request).is_none(), "{key}");
        }
        let mut nullable = valid;
        nullable["sheets"] = Value::Null;
        nullable["reusedRequest"] = json!(true);
        assert!(worker_reply(nullable, &request).is_some());
        assert!(worker_reply(
            json!({"ok":false,"error":"PDF_ORDER_MISMATCH","state":"completed"}),
            &request
        )
        .is_none());
    }

    #[test]
    fn ping_metadata_must_have_protocol_types() {
        let request = json!({"command":"ping"});
        let valid = json!({"ok":true,"state":"ready","protocolVersion":2,"printer":"Label","helperVersion":"1.0.0","clickIdempotency":"request-id"});
        assert!(worker_reply(valid.clone(), &request).is_some());
        for (key, value) in [
            (
                "helperVersion",
                json!({"privatePath":"/synthetic/private/runtime"}),
            ),
            ("helperVersion", json!("/synthetic/private/runtime")),
            ("clickIdempotency", json!([])),
            ("clickIdempotency", json!("unknown")),
            ("printer", json!("")),
            ("printer", json!("/synthetic/private/printer")),
        ] {
            let mut bad = valid.clone();
            bad[key] = value;
            assert!(worker_reply(bad, &request).is_none(), "{key}");
        }
    }

    #[cfg(unix)]
    #[test]
    fn stalled_worker_writes_obey_the_exchange_deadline() {
        use std::os::unix::fs::PermissionsExt;
        use std::time::{Instant, SystemTime, UNIX_EPOCH};
        let root = env::temp_dir().join(format!(
            "tcg-host-deadline-{}-{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&root).unwrap();
        let script = root.join("nonreading-worker");
        fs::write(&script, "#!/bin/sh\nexec /bin/sleep 2\n").unwrap();
        fs::set_permissions(&script, fs::Permissions::from_mode(0o700)).unwrap();
        let mut worker = Worker::start(
            &script,
            &root,
            "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/",
        )
        .unwrap();
        let start = Instant::now();
        assert!(worker
            .call_with_timeout(
                &json!({"payload":"x".repeat(1024*1024)}),
                Duration::from_millis(100)
            )
            .is_none());
        let exchange_elapsed = start.elapsed();
        let cleanup_start = Instant::now();
        drop(worker);
        let cleanup_elapsed = cleanup_start.elapsed();
        fs::remove_dir_all(root).unwrap();
        assert!(
            exchange_elapsed < Duration::from_secs(1),
            "blocked write escaped deadline: {exchange_elapsed:?}"
        );
        assert!(
            cleanup_elapsed < Duration::from_secs(1),
            "cleanup blocked: {cleanup_elapsed:?}"
        );
    }
}
