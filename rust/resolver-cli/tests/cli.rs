//! CLI contract: JSON stdin -> JSON stdout, typed errors, exit codes.

#![allow(clippy::pedantic)]

use std::io::Write;
use std::process::{Command, Stdio};

fn run_cli(stdin: &str) -> (i32, serde_json::Value) {
    run_cli_args(stdin, &[])
}

fn run_cli_args(stdin: &str, args: &[&str]) -> (i32, serde_json::Value) {
    let mut child = Command::new(env!("CARGO_BIN_EXE_resolver-cli"))
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .expect("spawn resolver-cli");
    child
        .stdin
        .take()
        .expect("stdin")
        .write_all(stdin.as_bytes())
        .expect("write stdin");
    let output = child.wait_with_output().expect("wait for resolver-cli");
    let document: serde_json::Value =
        serde_json::from_slice(&output.stdout).expect("stdout is one JSON document");
    (output.status.code().expect("exit code"), document)
}

#[test]
fn vbt_only_returns_the_calibration_document() {
    let fixture = include_str!("../../fixtures/session-input.json");
    let (code, document) = run_cli_args(fixture, &["--vbt-only"]);
    assert_eq!(code, 0);
    assert_eq!(document["schema_version"], 25);
    assert_eq!(document["vbt"]["window_days"], 84);
    assert!(document["vbt"]["full"]["targets"].is_array());
    assert!(document["vbt"]["full"]["params"]["k"].is_number());
}

#[test]
fn valid_fixture_input_yields_resolved_selection() {
    let fixture = include_str!("../../fixtures/session-input.json");
    let (code, document) = run_cli(fixture);
    assert_eq!(code, 0);
    assert_eq!(document["status"], "resolved");
    assert_eq!(document["schema_version"], 25);
    let assignment: Vec<&str> = document["assignment"]
        .as_array()
        .unwrap()
        .iter()
        .map(|a| a["exercise_id"].as_str().unwrap())
        .collect();
    assert_eq!(
        assignment,
        vec![
            "synthetic_box_jump",
            "synthetic_ssb_squat",
            "synthetic_narrow_bench",
            "synthetic_dumbbell_row",
            "synthetic_ab_wheel"
        ]
    );
    // DUP week 3 (issue #96) + load reduction (PR A): SSB squat
    // e1RM 140, ceiling 0.60 band 0.95 stepped to 0.90 by the
    // triggered per-lift adjustment, at maximal reps-low 1 @
    // effective RIR 3 -> 111.0 kg; top set @ RIR 2 -> 114.5,
    // back-offs 97.0. Under-MEV adds a set to the accessory row;
    // the scheduled deload is suggestion-only.
    assert_eq!(document["assignment"][1]["load_kg"], 111.0);
    assert_eq!(document["assignment"][1]["load_reduction"]["factor"], 0.9);
    assert_eq!(
        document["diagnostics"]["deload_suggestion"]["applied"],
        false
    );
    assert_eq!(document["assignment"][1]["dup_scheme_name"], "maximal");
    assert_eq!(document["assignment"][3]["sets"], 4);
    assert_eq!(document["assignment"][3]["under_mev_added_sets"], 1);
    assert_eq!(document["assignment"][1]["needs_load_basis"], false);
    assert_eq!(document["assignment"][1]["top_set"]["status"], "applied");
    assert_eq!(
        document["assignment"][1]["top_set"]["top_set"]["load_kg"],
        114.5
    );
    assert_eq!(
        document["assignment"][1]["top_set"]["back_offs"][0]["load_kg"],
        97.0
    );
    assert!(!document["assignment"][1]["warmups"]
        .as_array()
        .unwrap()
        .is_empty());
    // Schema v11: every ramp rung states its kind as "warm_up";
    // the stored RIR 6 sentinel never appears in the document.
    for entry in document["assignment"].as_array().unwrap() {
        for rung in entry["warmups"].as_array().unwrap() {
            assert_eq!(rung["rir"], "warm_up");
        }
    }
    assert_eq!(document["diagnostics"]["search"]["budget_bound"], false);
    assert_eq!(document["diagnostics"]["search"]["exhaustive"], true);
    assert_eq!(
        document["diagnostics"]["search_order"],
        serde_json::json!([
            "power",
            "bench_support",
            "accessory_row",
            "core",
            "squat_main"
        ])
    );
}

#[test]
fn unknown_schema_version_yields_typed_error_and_exit_2() {
    let (code, document) = run_cli(r#"{"schema_version": 99}"#);
    assert_eq!(code, 2);
    assert_eq!(document["status"], "error");
    assert_eq!(document["error"]["code"], "unsupported_schema_version");
    assert_eq!(document["error"]["found"], 99);
    assert_eq!(document["error"]["supported"], serde_json::json!([25]));
}

#[test]
fn malformed_json_yields_invalid_input_error() {
    let (code, document) = run_cli("not json");
    assert_eq!(code, 2);
    assert_eq!(document["error"]["code"], "invalid_input");
}
