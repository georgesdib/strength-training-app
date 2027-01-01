"""Rust-owned continuity calibration (issue #145)."""

from __future__ import annotations

from typing import Any

from strength_coach.features import continuity_calibration as feature
from strength_coach.prescribe import rust_export, rust_prescriber, rust_read_only

_NAME = "continuity"
_NUMBER = (int, float)
_OPTIONAL = (int, float, type(None))
# Core statuses onto the report's existing vocabulary. A band that passed
# every gate is "ok" whether or not its factor replaced the fixed one.
_STATUS = {
    "applied": "ok",
    "equals_fixed": "ok",
    "relax_blocked": "ok",
    "insufficient": "insufficient",
    "uncertain": "uncertain",
    "disabled": "disabled",
    "report_only": "report_only",
}


def read_only_continuity(conn: Any, on_date: str) -> feature.Calibration:
    """The core's fit through `on_date`, as the report type consumers render."""
    result = rust_read_only.run(
        conn,
        on_date,
        name=_NAME,
        build=rust_export.build_read_only_continuity_document,
        runner=rust_prescriber.run_rust_continuity_cli,
    )
    rust_read_only.require(
        _NAME, result, {"n_total": int, "applied": bool, "bands": dict}
    )
    bands: dict[str, feature.BandEstimate] = {}
    for band in ("short", "medium", "long"):
        row = rust_read_only.require(_NAME, result["bands"].get(band), {
            "n": int, "median": _OPTIONAL, "ci_low": _OPTIONAL,
            "ci_high": _OPTIONAL, "fixed": _NUMBER, "factor": _NUMBER,
            "status": str, "applied": bool, "reason": str,
        })
        if row["status"] not in _STATUS:
            raise rust_read_only.fail(_NAME, f"unknown status {row['status']!r}")
        bands[band] = feature.BandEstimate(
            band=band,
            n=row["n"],
            median=row["median"],
            low=row["ci_low"],
            high=row["ci_high"],
            fixed=row["fixed"],
            factor=round(float(row["factor"]), 4),
            status=_STATUS[row["status"]],
            applied=row["applied"],
            reason=row["reason"],
        )
    return feature.Calibration(
        bands=bands,
        n_total=result["n_total"],
        applied=result["applied"],
        note=feature.NOTE,
    )
