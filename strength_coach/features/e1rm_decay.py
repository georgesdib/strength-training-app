"""Age decay for an e1RM estimate or a measured override.

The 84-day window selects a best estimate, but a test from eight weeks ago is not today's
capacity. The decay is bounded and conservative; the rate is an assumption, not a finding.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from strength_coach.utils import config_io, yaml_files


@dataclass(frozen=True)
class DecayConfig:
    """Configuration for estimating and applying e1RM decay over time."""

    apply: bool
    grace_days: float
    weekly_decay: float
    max_decay: float
    source_path: Path = Path()

    @classmethod
    def from_document(
        cls, raw: Mapping[str, Any] | None, *, source: Path | None = None,
    ) -> DecayConfig:
        """Build from an already-parsed document.

        The core-boundary path uses this: the document is part of the input, so the engine never
        reads a file. `load` delegates here so the two paths cannot validate differently.
        """
        # YAML is authoritative and fail-fast (issue #98 PR 3): the
        # core derives decay from these supplied values, so a missing
        # key is malformed configuration, never a code default.
        raw = raw or {}
        def req(key: str) -> Any:
            if key not in raw or raw[key] is None:
                raise ValueError(f"e1rm-decay config missing required key: {key}")
            return raw[key]
        return cls(
            apply=bool(req("apply")),
            grace_days=float(req("grace_days")),
            weekly_decay=float(req("weekly_decay")),
            max_decay=float(req("max_decay")),
            source_path=source or Path(),
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> DecayConfig:
        source = config_io.document_path("e1rm_decay") if path is None else Path(path)
        stat = source.stat()
        return _load_stamped(str(source), stat.st_mtime_ns, stat.st_size)

    def factor(self, age_days: float) -> float:
        if not self.apply or age_days <= self.grace_days:
            return 1.0
        weeks = (float(age_days) - self.grace_days) / 7.0
        return max(1.0 - self.max_decay, 1.0 - self.weekly_decay * weeks)


@lru_cache(maxsize=8)
def _load_stamped(source: str, _mtime_ns: int, _size: int) -> DecayConfig:
    """Parse the decay file once per path/mtime/size stamp.

    The decay factor is asked for for every item of every candidate build (899 parses per
    resolver build before this cache). DecayConfig holds only scalars, so one instance can be
    shared by every caller and cannot be mutated. A config edit changes the stamp and
    re-parses; a profile write does not touch the file set and cannot make the values stale.
    """
    path = Path(source)
    raw = yaml_files.load_yaml_text(path.read_text(encoding="utf-8")) or {}
    return DecayConfig.from_document(raw, source=path)


def factor(age_days: float, config: DecayConfig | None = None) -> float:
    return (config if config is not None else DecayConfig.load()).factor(age_days)


def as_dict(config: DecayConfig | None = None) -> dict:
    cfg = config if config is not None else DecayConfig.load()
    return {
        "apply": cfg.apply,
        "grace_days": cfg.grace_days,
        "weekly_decay": cfg.weekly_decay,
        "max_decay": cfg.max_decay,
    }
