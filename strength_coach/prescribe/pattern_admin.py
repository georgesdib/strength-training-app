"""Web-UI administration for the pattern registry.

Reads/writes ``config/patterns.v1.yaml`` through the config-write lock with the
same backup convention as the template/resolver editors. Reachability is
reported from the live templates and their collections so
the panel can warn about patterns no slot can select.
"""

from __future__ import annotations

import datetime
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from strength_coach.prescribe import templates
from strength_coach.utils import config_io, config_write, exercises, pattern_registry

BACKUP_KEEP = 20


def _path(path: str | Path | None = None) -> Path:
    return Path(path) if path is not None else config_io.document_path("patterns")


def _backup(source: Path, directory: Path | None = None) -> None:
    directory = directory or config_io.data_dir("pattern-backups")
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    (directory / f"patterns-{stamp}.yaml").write_bytes(source.read_bytes())
    backups = sorted(directory.glob("patterns-*.yaml"))
    for old in backups[:-BACKUP_KEEP]:
        old.unlink(missing_ok=True)


def reachable_patterns(
    *,
    entities: Mapping[str, Any] | None = None,
) -> set[str]:
    """Patterns selectable through at least one slot in at least one session.

    A pattern is reachable when a referenced collection contains an exercise
    of that pattern; collection membership is the permission, so no separate
    allowed-pattern map is consulted.
    """
    taxonomy = entities if entities is not None else exercises.taxonomy().entities
    reachable: set[str] = set()
    for session in templates.SESSION_TYPES:
        template = templates.SessionTemplate.load(session)
        for slot in template.slots:
            for item in slot.members:
                pattern = taxonomy.get(item, {}).get("pattern")
                if pattern:
                    reachable.add(str(pattern))
    return reachable

def state(path: str | Path | None = None) -> dict[str, Any]:
    """Registry rows with power policy, enablement and reachability for the panel."""
    registry = pattern_registry.PatternRegistry.load(path)
    try:
        reachable = reachable_patterns()
    except Exception:  # panel must still render if templates/collections are broken
        reachable = set()
    rows = [
        {
            "pattern": entry.pattern,
            "power": entry.power,
            "enabled": entry.enabled,
            "volume_key": entry.volume_key,
            "reachable": entry.pattern in reachable,
        }
        for entry in sorted(registry.entries.values(), key=lambda e: e.pattern)
    ]
    return {
        "patterns": rows,
        "unreachable": [row["pattern"] for row in rows if not row["reachable"]],
    }


def save(
    updates: Mapping[str, Any],
    *,
    path: str | Path | None = None,
    backups: str | Path | None = None,
) -> dict[str, Any]:
    """Apply {pattern: {enabled, volume_key}} updates after full validation.

    A partial update preserves the pattern's other fields: toggling
    enablement never drops the configured `volume_key`, and editing the
    volume key never flips enablement.

    The whole document is re-validated before anything is written; an invalid
    save leaves the file untouched.
    """
    source = _path(path)
    with config_write.CONFIG_WRITE_LOCK:
        current, _ = config_io.load_yaml("patterns", source)
        document = dict(current or {})
        body = dict(document.get("patterns") or {})
        for pattern, entry in updates.items():
            if not isinstance(entry, Mapping):
                raise pattern_registry.PatternRegistryError(
                    f"patterns.{pattern}: entry must be a mapping"
                )
            extra = sorted(set(entry) - {"enabled", "volume_key"})
            if extra:
                raise pattern_registry.PatternRegistryError(
                    f"patterns.{pattern}: unknown keys {extra}; "
                    "the panel edits enabled and volume_key only"
                )
            merged = dict(body.get(str(pattern)) or {})
            merged.update(entry)
            body[str(pattern)] = merged
        document["patterns"] = body
        document.setdefault("schema_version", "2.0.0")
        pattern_registry.PatternRegistry.from_document(document)
        text = yaml.safe_dump(document, sort_keys=False)
        if source.exists():
            _backup(source, Path(backups) if backups else None)
        config_write.atomic_write_text(source, text)
    return state(source)
