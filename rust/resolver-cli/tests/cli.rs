//! CLI contract: JSON stdin -> JSON stdout, typed errors, exit codes.

#![allow(clippy::pedantic)]

use std::io::Write;
use std::process::{Command, Stdio};

fn run_cli(stdin: &str) -> (i32, serde_json::Value) {
    let mut child = Command::new(env!("CARGO_BIN_EXE_resolver-cli"))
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
fn valid_fixture_input_yields_not_implemented_document() {
    let fixture = include_str!("../../fixtures/session-input.json");
    let (code, document) = run_cli(fixture);
    assert_eq!(code, 0);
    assert_eq!(document["status"], "not_implemented");
    assert_eq!(document["diagnostics"]["exclusions"], serde_json::json!([]));
    assert_eq!(document["diagnostics"]["search"]["budget_bound"], false);
}

#[test]
fn unknown_schema_version_yields_typed_error_and_exit_2() {
    let (code, document) = run_cli(r#"{"schema_version": 99}"#);
    assert_eq!(code, 2);
    assert_eq!(document["status"], "error");
    assert_eq!(document["error"]["code"], "unsupported_schema_version");
    assert_eq!(document["error"]["found"], 99);
    assert_eq!(document["error"]["supported"], serde_json::json!([1]));
}

#[test]
fn malformed_json_yields_invalid_input_error() {
    let (code, document) = run_cli("not json");
    assert_eq!(code, 2);
    assert_eq!(document["error"]["code"], "invalid_input");
}
