"""The one door to the checked-in configuration documents.

Every module that needs a configuration document names it — `config_io.load_yaml("warmup")` — and
never spells out where that file lives. The mapping from a document key to a location is the only
knowledge of the repository layout in the configuration path, and it lives here. `paths` stays the
authority for the layout itself; this module is the single place allowed to ask it for a config
path, so a compute module cannot reach the filesystem by accident and the package-wide import guard
has an allow-list with one entry rather than forty.

The read helpers return the document together with the path it came from, because a loader must
record that path as its provenance without re-deriving the layout. Parsing is delegated to
`yaml_files`, which caches on each file stamp: repeated calls in one process re-parse only what
changed, and a test that stubs the loader still sees the read.

Adapters that read the machine (`prescribe.gather`) go through these helpers
too, so the document key list below is the complete inventory of runtime configuration reads.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

from strength_coach.utils import paths, yaml_files


class UnknownDocumentError(KeyError):
    """A caller named a configuration document that has no registered location."""

    code = "config.document"


#: Document key -> the function that locates it. Adding a configuration file means adding one
#: entry here; no caller learns anything else about the layout. Each entry looks the location up
#: when it is asked, so a test that redirects a `paths` helper redirects this map too.
_DOCUMENTS: Mapping[str, Callable[[], Path]] = MappingProxyType({
    "catalogue": lambda: paths.config_dir("catalogue.v1.yaml"),
    "catalogue_exceptions": lambda: paths.config_dir("catalogue-exceptions.yaml"),
    "continuity_calibration": lambda: paths.continuity_calibration_yaml(),
    "deload": lambda: paths.config_dir("deload.v1.yaml"),
    "derived_structure": lambda: paths.config_dir("derived-structure.v1.yaml"),
    "e1rm_decay": lambda: paths.e1rm_decay_yaml(),
    "exercise_demands": lambda: paths.exercise_demands_yaml(),
    "exercise_demands_local": lambda: paths.exercise_demands_yaml().with_name(
        "demands.local.yaml"
    ),
    "exposure": lambda: paths.exposure_yaml(),
    "fatigue_fitness": lambda: paths.fatigue_fitness_yaml(),
    "recovery_guard": lambda: paths.config_dir("recovery-guard.v1.yaml"),
    "injuries": lambda: paths.injuries_yaml(),
    "injury_preference": lambda: paths.injury_preference_yaml(),
    "minimum_session": lambda: paths.config_dir("minimum-session.v1.yaml"),
    "monitoring": lambda: paths.config_dir("monitoring.v1.yaml"),
    "observations": lambda: paths.config_dir("observations.v1.yaml"),
    "patterns": lambda: paths.config_dir("patterns.v1.yaml"),
    "programme_rules": lambda: paths.programme_rules_yaml(),
    "reviews": lambda: paths.config_dir("reviews.v1.yaml"),
    "role_quality": lambda: paths.config_dir("resolver-role-quality.v1.yaml"),
    "schemes": lambda: paths.schemes_yaml(),
    "selection": lambda: paths.selection_yaml(),
    "selection_comparability": lambda: paths.config_dir("selection-comparability.v1.yaml"),
    "selection_tax": lambda: paths.config_dir("selection-tax.v1.yaml"),
    "session_types": lambda: paths.session_types_yaml(),
    "settings_defaults": lambda: paths.config_dir("settings-defaults.v1.yaml"),
    "settings_registry": lambda: paths.config_dir("settings-registry.v1.yaml"),
    "shadow": lambda: paths.shadow_yaml(),
    "spinal_heavy_exposure": lambda: paths.config_dir("spinal-heavy-exposure.v1.yaml"),
    "stress": lambda: paths.stress_yaml(),
    "strength_relationships": lambda: paths.config_dir("strength-relationships.v1.yaml"),
    "taxonomy": lambda: paths.taxonomy_yaml(),
    "technique_throttle": lambda: paths.config_dir("technique-throttle.v1.yaml"),
    "template_resolver": lambda: paths.template_resolver_yaml(),
    "thresholds": lambda: paths.thresholds_yaml(),
    "undulation": lambda: paths.undulation_yaml(),
    "volume": lambda: paths.volume_yaml(),
    "volume_indirect": lambda: paths.config_dir("volume-indirect.v1.yaml"),
    "volume_local": lambda: paths.volume_yaml().with_name("volume.local.yaml"),
    "warmup": lambda: paths.config_dir("warmup.v1.yaml"),
})


#: Documents a checkout may lack: the athlete's local overlays are git-ignored by design, so a
#: reader of one always tolerates absence.
OPTIONAL_DOCUMENTS: frozenset[str] = frozenset({
    "exercise_demands_local", "volume_local",
})


def document_keys() -> tuple[str, ...]:
    """Every registered document key, sorted, for inventory and admin tooling."""
    return tuple(sorted(_DOCUMENTS))


def document_path(key: str) -> Path:
    """Locate a registered document by key, whether or not it exists."""
    try:
        locate = _DOCUMENTS[key]
    except KeyError:
        raise UnknownDocumentError(
            f"unknown configuration document {key!r}; registered: {document_keys()}"
        ) from None
    return locate()


def _source(key: str, path: str | Path | None) -> Path:
    """The caller's override when given, else the registered location of the key."""
    return Path(path) if path is not None else document_path(key)


def load_yaml(key: str, path: str | Path | None = None) -> tuple[Any, Path]:
    """Parse one document, returning what YAML loaded and the path it came from.

    A missing file raises, exactly as reading it would; callers that want "missing means empty"
    use `load_optional_yaml`. An empty file parses to `None`, which every `from_document` accepts.
    """
    source = _source(key, path)
    return yaml_files.load_yaml_file(source), source


def load_optional_yaml(key: str, path: str | Path | None = None) -> tuple[Any, Path]:
    """Parse one document, treating a missing file as an empty document (`{}`)."""
    source = _source(key, path)
    if not source.is_file():
        return {}, source
    return yaml_files.load_yaml_file(source), source


def read_text(key: str, path: str | Path | None = None) -> tuple[str, Path]:
    """Read one document as its exact text; provenance digests are computed over these bytes."""
    source = _source(key, path)
    return source.read_text(encoding="utf-8"), source


def read_bytes(key: str, path: str | Path | None = None) -> tuple[bytes, Path]:
    """Read one document as its exact bytes, for digests taken over the file as shipped."""
    source = _source(key, path)
    return source.read_bytes(), source


def document_digest(key: str, path: str | Path | None = None) -> str:
    """SHA-256 of one document's bytes, so an edit to it moves the fingerprint that names it."""
    body, _source_path = read_bytes(key, path)
    return hashlib.sha256(body).hexdigest()


def source_digest(keys: Iterable[str], *, length: int = 16) -> str:
    """One digest over several documents, in the order given.

    Each document is followed by a NUL byte so two files cannot collide by concatenation. The
    result is truncated to `length` characters (the programme summary fingerprints with 16).
    """
    digest = hashlib.sha256()
    for key in keys:
        digest.update(read_bytes(key)[0])
        digest.update(b"\0")
    return digest.hexdigest()[:length]


def source_stamp(keys: Iterable[str]) -> tuple[int, ...]:
    """The modification stamp of each document, in order, `0` for one that cannot be read.

    This is what makes a cache safe when it holds a document parsed from disk: an edit changes
    the stamp and the cached value is abandoned.
    """
    stamps: list[int] = []
    for key in keys:
        try:
            stamps.append(int(document_path(key).stat().st_mtime_ns))
        except OSError:
            stamps.append(0)
    return tuple(stamps)


def config_root() -> Path:
    """The directory every registered document lives under."""
    return paths.config_dir()


def data_dir(*parts: str) -> Path:
    """A data directory for adapter-owned writes such as config backups."""
    return paths.data_dir(*parts)


def repo_root() -> Path:
    """The repository root; the base for a path a document writes relative to it."""
    return paths.repo_root()


def resolve_repo_path(relative_text: str) -> Path:
    """Resolve a repository-relative path written inside a document.

    The text must be relative and must stay inside the repository: a document cannot point the
    reader at an absolute path or climb out with `..`, and a symlink that resolves outside is
    refused after resolution.
    """
    relative = Path(relative_text)
    root = repo_root().resolve()
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"{relative_text!r} must be a relative path inside the repository")
    resolved = (root / relative).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"{relative_text!r} resolves outside the repository")
    return resolved
