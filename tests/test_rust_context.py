from strength_coach.prescribe import rust_prescriber


def test_context_cli_uses_narrow_mode(monkeypatch):
    calls = []

    def run(cli_path, timeout_seconds, document, *args):
        calls.append((cli_path, timeout_seconds, document, args))
        return {"schema_version": 25}

    monkeypatch.setattr(rust_prescriber, "_run_rust_process", run)
    document = {"schema_version": 25, "date": "2026-12-31"}
    result = rust_prescriber.run_rust_context_cli("resolver-cli", 4, document)

    assert result == {"schema_version": 25}
    assert calls == [("resolver-cli", 4, document, ("--context-only",))]
