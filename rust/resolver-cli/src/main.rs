//! `resolver-cli`: thin JSON stdin -> JSON stdout shell over `resolver-core`.
//!
//! Exit codes: 0 when an output document was produced (including
//! `infeasible`, a successful typed outcome), 2 when the input was rejected with
//! a typed error document, 1 on I/O failure. The document always goes to
//! stdout; human diagnostics go to stderr.

use std::io::{Read, Write};
use std::process::ExitCode;

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let vbt_only = match args.as_slice() {
        [] => false,
        [arg] if arg == "--vbt-only" => true,
        _ => {
            eprintln!("usage: resolver-cli [--vbt-only]");
            return ExitCode::from(2);
        }
    };
    let mut stdin = String::new();
    if let Err(e) = std::io::stdin().read_to_string(&mut stdin) {
        eprintln!("resolver-cli: failed to read stdin: {e}");
        return ExitCode::from(1);
    }
    let (document, code) = if vbt_only {
        match resolver_core::run_vbt_json(&stdin) {
            Ok(output) => (serde_json::to_string(&output), 0),
            Err(error) => (serde_json::to_string(&error), 2),
        }
    } else {
        match resolver_core::run_json(&stdin) {
            Ok(output) => (serde_json::to_string(&output), 0),
            Err(error) => (serde_json::to_string(&error), 2),
        }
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
