from strength_coach.prescribe import rust_prepare


def test_prepare_document_uses_prepare_only_mode(monkeypatch):
    seen = {}

    def run(cli_path, timeout_seconds, document, *args):
        seen.update(
            cli_path=cli_path,
            timeout_seconds=timeout_seconds,
            document=document,
            args=args,
        )
        return {"schema_version": 25, "session": {"date": "2026-12-31"}}

    monkeypatch.setattr(rust_prepare, "_run_rust_process", run)
    document = {"schema_version": 25}

    result = rust_prepare.prepare_document("/tmp/resolver-cli", 8, document)

    assert result["schema_version"] == 25
    assert seen == {
        "cli_path": "/tmp/resolver-cli",
        "timeout_seconds": 8,
        "document": document,
        "args": ("--prepare-only",),
    }
