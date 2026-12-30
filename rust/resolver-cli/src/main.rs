//! `resolver-cli`: thin JSON shell over `resolver-core`.
//!
//! Two modes, one binary (the server's `rust_resolver.cli_path`
//! names it for both):
//!
//! * **One-shot** (no arguments): one full session document on
//!   stdin, one output document on stdout, then exit. This is the
//!   prescription path; a long selection search occupies its own
//!   process and blocks nothing else. Exit codes: 0 when an output
//!   document was produced (including `infeasible`, a successful
//!   typed outcome), 2 when the input was rejected with a typed
//!   error document, 1 on I/O failure. The document always goes to
//!   stdout; human diagnostics go to stderr.
//! * **Daemon** (`daemon` argument): a long-running process
//!   speaking newline-delimited JSON on stdin/stdout for read-only
//!   derivations that must answer at display latency (issue #126
//!   item 1). The host spawns it once, handshakes, and reuses the
//!   warm process; it exits when stdin closes, so it cannot outlive
//!   its host. Protocol below.
//!
//! # Daemon protocol (version 1)
//!
//! One JSON object per line each way. Requests carry a host-chosen
//! `id` the response echoes, so a desynchronised stream is
//! detectable rather than silently misattributed:
//!
//! ```text
//! {"id":1,"op":"hello"}
//! {"id":1,"ok":true,"result":{"protocol":1,"schema_version":24,"operations":["deload"]}}
//! {"id":2,"op":"deload","document":{...narrow deload document...}}
//! {"id":2,"ok":true,"result":{...derived deload facts...}}
//! {"id":3,"op":"deload","document":{...malformed...}}
//! {"id":3,"ok":false,"error":{"code":"invalid_input","message":"..."}}
//! ```
//!
//! `hello` states the protocol version, the document schema
//! version this build understands and the operations it serves;
//! the host compares both versions before trusting a derivation
//! and fails clear on a stale binary instead of guessing. A
//! rejected document is a typed `ok:false` response and the
//! daemon stays alive — rejection is an answer, not a crash. A
//! line that is not a well-formed request gets an
//! `invalid_request` response with `id:null` (the id could not be
//! read) and the daemon stays alive; the host treats an
//! unmatchable response as a broken stream. Blank lines are
//! ignored. Nothing but protocol lines goes to stdout.

use std::io::{BufRead, Read, Write};
use std::process::ExitCode;

use serde::{Deserialize, Serialize};

/// Daemon framing version. Mechanism, not policy: it names the
/// request/response shapes above and moves only when they do.
const DAEMON_PROTOCOL: u32 = 1;

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match args.as_slice() {
        [] => one_shot(),
        [mode] if mode == "daemon" => daemon(),
        _ => {
            eprintln!("resolver-cli: usage: resolver-cli [daemon]");
            ExitCode::from(1)
        }
    }
}

fn one_shot() -> ExitCode {
    let mut stdin = String::new();
    if let Err(e) = std::io::stdin().read_to_string(&mut stdin) {
        eprintln!("resolver-cli: failed to read stdin: {e}");
        return ExitCode::from(1);
    }
    let (document, code) = match resolver_core::run_json(&stdin) {
        Ok(output) => (serde_json::to_string(&output), 0),
        Err(error) => (serde_json::to_string(&error), 2),
    };
    match document {
        Ok(json) => {
            let mut stdout = std::io::stdout().lock();
            if writeln!(stdout, "{json}").is_err() {
                return ExitCode::from(1);
            }
            ExitCode::from(code)
        }
        Err(e) => {
            eprintln!("resolver-cli: failed to serialise output: {e}");
            ExitCode::from(1)
        }
    }
}

// No deny_unknown_fields here: the flattened tagged operation
// owns the remaining fields and denies unknown ones itself.
#[derive(Debug, Deserialize)]
struct Request {
    id: u64,
    #[serde(flatten)]
    op: Operation,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Operation {
    Hello,
    Deload {
        // Boxed: the document dwarfs the hello variant.
        document: Box<resolver_core::DeloadDocument>,
    },
}

#[derive(Debug, Serialize)]
struct Response {
    id: Option<u64>,
    ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    result: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    error: Option<ErrorBody>,
}

#[derive(Debug, Serialize)]
struct ErrorBody {
    code: String,
    message: String,
}

impl Response {
    fn ok(id: u64, result: serde_json::Value) -> Self {
        Self {
            id: Some(id),
            ok: true,
            result: Some(result),
            error: None,
        }
    }

    fn err(id: Option<u64>, code: &str, message: String) -> Self {
        Self {
            id,
            ok: false,
            result: None,
            error: Some(ErrorBody {
                code: code.to_string(),
                message,
            }),
        }
    }
}

/// Decode one request line. Unknown top-level fields are
/// rejected explicitly: the flattened tagged operation cannot
/// deny them itself, and a misspelled field must not read as a
/// well-formed request.
fn parse_request(line: &str) -> Result<Request, String> {
    let value: serde_json::Value =
        serde_json::from_str(line).map_err(|e| format!("malformed daemon request: {e}"))?;
    if let Some(object) = value.as_object() {
        for key in object.keys() {
            if !matches!(key.as_str(), "id" | "op" | "document") {
                return Err(format!("malformed daemon request: unknown field `{key}`"));
            }
        }
    }
    serde_json::from_value(value).map_err(|e| format!("malformed daemon request: {e}"))
}

fn handle(request: Request) -> Response {
    match request.op {
        Operation::Hello => Response::ok(
            request.id,
            serde_json::json!({
                "protocol": DAEMON_PROTOCOL,
                "schema_version": resolver_core::SUPPORTED_SCHEMA_VERSION,
                "operations": ["deload"],
            }),
        ),
        Operation::Deload { document } => match resolver_core::derive_deload_document(&document) {
            Ok(facts) => match serde_json::to_value(&facts) {
                Ok(result) => Response::ok(request.id, result),
                Err(e) => Response::err(
                    Some(request.id),
                    "invalid_input",
                    format!("failed to serialise deload facts: {e}"),
                ),
            },
            Err(error) => Response::err(Some(request.id), error.code(), error.to_string()),
        },
    }
}

fn daemon() -> ExitCode {
    let stdin = std::io::stdin();
    let mut lines = stdin.lock().lines();
    let mut stdout = std::io::stdout().lock();
    loop {
        let line = match lines.next() {
            None => return ExitCode::SUCCESS, // host closed stdin: exit with it
            Some(Ok(line)) => line,
            Some(Err(e)) => {
                eprintln!("resolver-cli daemon: failed to read stdin: {e}");
                return ExitCode::from(1);
            }
        };
        if line.trim().is_empty() {
            continue;
        }
        let response = match parse_request(&line) {
            Ok(request) => handle(request),
            Err(message) => Response::err(None, "invalid_request", message),
        };
        let json = match serde_json::to_string(&response) {
            Ok(json) => json,
            Err(e) => {
                eprintln!("resolver-cli daemon: failed to serialise response: {e}");
                return ExitCode::from(1);
            }
        };
        if writeln!(stdout, "{json}").is_err() || stdout.flush().is_err() {
            return ExitCode::from(1);
        }
    }
}
