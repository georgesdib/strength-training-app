"""The configuration adapter: one key map, honest errors, digests that follow the file."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from strength_coach.utils import config_io


def test_every_registered_document_resolves_under_the_config_root() -> None:
    """A key names a real file in `config/`; a typo in the map fails here, not at runtime."""
    root = config_io.config_root()
    for key in config_io.document_keys():
        path = config_io.document_path(key)
        assert path.parent == root or root in path.parents, f"{key}: {path}"
        if key not in config_io.OPTIONAL_DOCUMENTS:
            assert path.is_file(), f"{key}: {path} is missing"


def test_an_unregistered_key_is_refused() -> None:
    """A caller cannot invent a document name and hope it lands somewhere."""
    with pytest.raises(config_io.UnknownDocumentError, match="unknown configuration document"):
        config_io.document_path("no-such-document")


def test_load_yaml_returns_the_document_and_the_path_it_came_from(tmp_path) -> None:
    """The source travels with the document, which is how a loader records provenance."""
    source = tmp_path / "warmup.v1.yaml"
    source.write_text("percents: [0.5]\nreps: [5]\n", encoding="utf-8")
    raw, loaded_from = config_io.load_yaml("warmup", source)
    assert raw == {"percents": [0.5], "reps": [5]}
    assert loaded_from == source
    assert config_io.read_text("warmup", source)[0] == source.read_text(encoding="utf-8")


def test_an_absent_optional_document_reads_as_empty(tmp_path) -> None:
    """A missing overlay is not an error; a missing required document still raises."""
    missing = tmp_path / "volume.local.yaml"
    raw, source = config_io.load_optional_yaml("volume_local", missing)
    assert raw == {}
    assert source == missing
    with pytest.raises(FileNotFoundError):
        config_io.load_yaml("volume_local", missing)


def test_the_digest_follows_the_document(tmp_path) -> None:
    """One hash per document, and it moves when the document is edited."""
    source = tmp_path / "thresholds.v1.yaml"
    source.write_text("load: {}\n", encoding="utf-8")
    first_digest = config_io.document_digest("thresholds", source)
    assert first_digest == hashlib.sha256(source.read_bytes()).hexdigest()

    source.write_text("load: {increment_kg: 2.5}\n", encoding="utf-8")
    assert config_io.document_digest("thresholds", source) != first_digest


def test_the_stamp_is_one_stat_per_document_and_zero_when_unreadable(monkeypatch) -> None:
    """The stamp is what makes a cache safe, so an unreadable document counts as changed."""
    shipped = config_io.document_path("warmup")
    assert config_io.source_stamp(("warmup",)) == (shipped.stat().st_mtime_ns,)

    monkeypatch.setattr(config_io, "document_path", lambda key: Path("/nonexistent/absent.yaml"))
    assert config_io.source_stamp(("warmup",)) == (0,)


def test_the_source_digest_covers_several_documents_in_order(tmp_path) -> None:
    """A combined fingerprint is short, ordered and separator-safe."""
    first = tmp_path / "a.yaml"
    second = tmp_path / "b.yaml"
    first.write_text("a: 1\n", encoding="utf-8")
    second.write_text("b: 2\n", encoding="utf-8")
    combined = config_io.source_digest(("warmup", "thresholds"), length=16)
    assert len(combined) == 16
    assert combined == config_io.source_digest(("warmup", "thresholds"), length=16)
    assert combined != config_io.source_digest(("thresholds", "warmup"), length=16)


def test_a_repository_relative_path_cannot_escape_the_repository() -> None:
    """A document may name a file inside the repository and nothing else."""
    resolved = config_io.resolve_repo_path("config/catalogue.v1.yaml")
    assert resolved.is_file()
    assert resolved.is_relative_to(config_io.repo_root().resolve())
    for escaping in ("/etc/passwd", "../outside.yaml"):
        with pytest.raises(ValueError, match="relative path inside the repository"):
            config_io.resolve_repo_path(escaping)
