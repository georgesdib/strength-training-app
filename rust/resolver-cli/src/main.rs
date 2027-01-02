//! `resolver-cli`: thin JSON stdin -> JSON stdout shell over `resolver-core`.
//!
//! Ten modes, one binary (the server's `rust_resolver.cli_path` names it for all):
//!
//! * **Full resolve** (no arguments): one session document on stdin, one output
//!   document on stdout, then exit. This is the prescription path; a long selection
//!   search occupies its own process and blocks nothing else.
//! * **`--config-only`** (issue #172): the raw configuration documents and saved settings on
//!   stdin, the resolved configuration on stdout.
//! * **`--vbt-only`**: the narrow VBT calibration input on stdin, the calibration
//!   document on stdout.
//! * **`--context-only`**: the narrow programme/injury context document on stdin, the core-derived context on stdout.
//! * **`--volume-only`**: the narrow read-only volume-history document on stdin,
//!   the derived volume/under-MEV/exposure facts on stdout; no selection search runs.
//! * **`--spinal-only`** / **`--continuity-only`** (issue #145): the narrow weekly
//!   spinal-cost and continuity-calibration documents. Read-only.
//! * **`--plan-only`** (issue #157 A3): an issued plan's edited items on stdin,
//!   their warm-up ramps on stdout.
//! * **`--deload-only`**: the narrow deload-only document (issue #126 item 1) on stdin,
//!   the structured deload facts on stdout. Read-only: no selection search runs. The
//!   programme header uses this one-shot mode through the Python adapter.
//!
//! Exit codes: 0 when an output document was produced (including `infeasible`, a
//! successful typed outcome), 2 when the input was rejected with a typed error
//! document, 1 on I/O failure. The document always goes to stdout; human diagnostics
//! go to stderr.

use std::io::{Read, Write};
use std::process::ExitCode;

enum Mode {
    Full,
    ConfigOnly,
    VbtOnly,
    DeloadOnly,
    ContextOnly,
    VolumeOnly,
    SpinalOnly,
    ContinuityOnly,
    PlanOnly,
    ScheduleOnly,
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mode = match args.as_slice() {
        [] => Mode::Full,
        [arg] if arg == "--config-only" => Mode::ConfigOnly,
        [arg] if arg == "--vbt-only" => Mode::VbtOnly,
        [arg] if arg == "--deload-only" => Mode::DeloadOnly,
        [arg] if arg == "--context-only" => Mode::ContextOnly,
        [arg] if arg == "--volume-only" => Mode::VolumeOnly,
        [arg] if arg == "--spinal-only" => Mode::SpinalOnly,
        [arg] if arg == "--continuity-only" => Mode::ContinuityOnly,
        [arg] if arg == "--plan-only" => Mode::PlanOnly,
        [arg] if arg == "--schedule-only" => Mode::ScheduleOnly,
        _ => {
            eprintln!(
                "usage: resolver-cli [--config-only | --vbt-only | --deload-only | --context-only | --volume-only | --spinal-only | --continuity-only | --plan-only | --schedule-only]"
            );
            return ExitCode::from(2);
        }
    };
    let mut stdin = String::new();
    if let Err(e) = std::io::stdin().read_to_string(&mut stdin) {
        eprintln!("resolver-cli: failed to read stdin: {e}");
        return ExitCode::from(1);
    }
    let (document, code) = match mode {
        Mode::Full => match resolver_core::run_json(&stdin) {
            Ok(output) => (serde_json::to_string(&output), 0),
            Err(error) => (serde_json::to_string(&error), 2),
        },
        Mode::ConfigOnly => match resolver_core::run_config_json(&stdin) {
            Ok(output) => (serde_json::to_string(&output), 0),
            Err(error) => (serde_json::to_string(&error), 2),
        },
        Mode::VbtOnly => match resolver_core::run_vbt_json(&stdin) {
            Ok(output) => (serde_json::to_string(&output), 0),
            Err(error) => (serde_json::to_string(&error), 2),
        },
        Mode::DeloadOnly => match resolver_core::run_deload_document_json(&stdin) {
            Ok(output) => (serde_json::to_string(&output), 0),
            Err(error) => (serde_json::to_string(&error), 2),
        },
        Mode::ContextOnly => match resolver_core::run_read_only_context_json(&stdin) {
            Ok(output) => (serde_json::to_string(&output), 0),
            Err(error) => (serde_json::to_string(&error), 2),
        },
        Mode::VolumeOnly => match resolver_core::run_read_only_volume_json(&stdin) {
            Ok(output) => (serde_json::to_string(&output), 0),
            Err(error) => (serde_json::to_string(&error), 2),
        },
        Mode::SpinalOnly => match resolver_core::run_read_only_spinal_json(&stdin) {
            Ok(output) => (serde_json::to_string(&output), 0),
            Err(error) => (serde_json::to_string(&error), 2),
        },
        Mode::ContinuityOnly => match resolver_core::run_read_only_continuity_json(&stdin) {
            Ok(output) => (serde_json::to_string(&output), 0),
            Err(error) => (serde_json::to_string(&error), 2),
        },
        Mode::ScheduleOnly => match resolver_core::run_schedule_json(&stdin) {
            Ok(output) => (serde_json::to_string(&output), 0),
            Err(error) => (serde_json::to_string(&error), 2),
        },
        Mode::PlanOnly => match resolver_core::run_plan_warmups_json(&stdin) {
            Ok(output) => (serde_json::to_string(&output), 0),
            Err(error) => (serde_json::to_string(&error), 2),
        },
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
