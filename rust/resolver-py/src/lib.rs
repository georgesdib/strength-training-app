//! `resolver-py`: the native shell over `resolver-core` for
//! read-only server surfaces (issue #126 item 1).
//!
//! Boundary only: JSON text in, JSON text out, the same documents
//! the CLI shell exchanges. No policy, no derivation and no copy
//! live here; the core derives and the adapter composes wording.
//! A typed input rejection is returned as the core error document
//! (`{"status":"error",...}`), never raised across the boundary as
//! an opaque exception, so the adapter can fail with the core's
//! own reason named.

use pyo3::prelude::*;

/// The input-document schema version this build understands. The
/// adapter checks it against the exporter's version before any
/// call, so a stale extension fails clear instead of misreading a
/// newer document.
#[pyfunction]
fn schema_version() -> u32 {
    resolver_core::SUPPORTED_SCHEMA_VERSION
}

/// Resolve one input document: output document JSON, or the typed
/// error document JSON when the input is rejected.
#[pyfunction]
fn run_json(py: Python<'_>, json: &str) -> PyResult<String> {
    let document = py.allow_threads(|| match resolver_core::run_json(json) {
        Ok(output) => serde_json::to_string(&output),
        Err(error) => serde_json::to_string(&error),
    });
    document.map_err(|error| {
        pyo3::exceptions::PyRuntimeError::new_err(format!(
            "resolver core output could not be serialised: {error}"
        ))
    })
}

/// Derive only the deload decision/preview facts for one input
/// document (no selection search): derived-facts JSON, or the
/// typed error document JSON when the input is rejected.
#[pyfunction]
fn deload_json(py: Python<'_>, json: &str) -> PyResult<String> {
    let document = py.allow_threads(|| match resolver_core::run_deload_json(json) {
        Ok(derived) => serde_json::to_string(&derived),
        Err(error) => serde_json::to_string(&error),
    });
    document.map_err(|error| {
        pyo3::exceptions::PyRuntimeError::new_err(format!(
            "resolver core deload facts could not be serialised: {error}"
        ))
    })
}

#[pymodule]
fn strength_resolver_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(schema_version, module)?)?;
    module.add_function(wrap_pyfunction!(run_json, module)?)?;
    module.add_function(wrap_pyfunction!(deload_json, module)?)?;
    Ok(())
}
