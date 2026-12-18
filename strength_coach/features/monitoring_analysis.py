"""Reusable read-only exploratory monitoring analysis.

The CLI and HTTP API both call this service. It describes dose, lagged associations and
calibration transparency; it never writes, fits a model, changes a prescription or alters
calibration state.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from strength_coach.domain.e1rm import E1RM_METHOD_VERSION
from strength_coach.features import (
    calibration_observations,
    derived,
    exposure,
    monitoring,
    strength_trend,
)
from strength_coach.features import session_feedback as feedback_feature
from strength_coach.store import queries
from strength_coach.utils import exercises as exercise_taxonomy

ANALYSIS_VERSION = "monitoring-analysis-v1"
SEED = 0
MIN_CORRELATION_PAIRS = 3


def database_path(conn: sqlite3.Connection) -> Path | None:
    for row in conn.execute("PRAGMA database_list"):
        if str(row[1]) == "main" and row[2]:
            return Path(str(row[2]))
    return None


def fingerprint_connection(conn: sqlite3.Connection) -> str | None:
    path = database_path(conn)
    if path is None or not path.exists():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _corr(pairs: list[tuple[float, float]]) -> dict[str, Any]:
    if len(pairs) < MIN_CORRELATION_PAIRS:
        return {"n": len(pairs), "r": None, "status": "insufficient"}
    x, y = zip(*pairs, strict=True)
    if np.std(x) == 0 or np.std(y) == 0:
        return {"n": len(pairs), "r": None, "status": "no_variation"}
    return {"n": len(pairs), "r": round(float(np.corrcoef(x, y)[0, 1]), 3), "status": "descriptive"}


def _session_tonnage(group: pd.DataFrame, work: pd.DataFrame) -> tuple[float | None, str]:
    """Distinguish a genuine zero-dose session from absent/unclassifiable tonnage."""
    if work.empty and group.empty:
        return 0.0, "zero_no_sets"
    if work.empty:
        return None, "unavailable_no_working_sets"
    values = pd.to_numeric(work["tonnage_kg"], errors="coerce").dropna()
    if values.empty:
        return None, "unavailable_missing_tonnage"
    total = float(values.sum())
    return total, ("observed_zero" if total == 0 else "observed")


def build_analysis(
    conn: sqlite3.Connection,
    *,
    as_of: str,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Build the read-only monitoring analysis for one date.

    Produces per-session dose rows, per-exercise e1RM-trend and lagged associations, and the
    calibration context. Only exercises with at least two observed sessions are considered,
    and every association is descriptive: nothing here is causal or feeds a prescription.
    """
    sessions = queries.sessions(conn, end=as_of)
    from strength_coach.analytics import core as derived_core

    derived_sets = derived_core.ensure(conn)
    sets = (
        derived_core.set_frame(conn, end=as_of)
        if derived_sets
        else queries.clean_sets(conn, end=as_of)
    )
    exercise_session_counts = (
        sets.groupby("exercise_id")["session_id"].nunique()
        if not sets.empty else pd.Series(dtype="int64")
    )
    # An association needs at least two observed sessions; skipping impossible cases avoids
    # rescanning every accessory and does not change any calculable association.
    taxonomy_entities = exercise_taxonomy.taxonomy().entities
    exercises = sorted(
        str(value) for value in exercise_session_counts[
            exercise_session_counts >= 2
        ].index
        if derived.e1rm_applicable(dict(taxonomy_entities.get(str(value), {})))
    )
    dose_rows: list[dict[str, Any]] = []
    feedback_count = 0
    exposure_config = exposure.ExposureConfig.load()
    empty_sets = sets.iloc[0:0]
    # Pre-group once so each session's and exercise's rows are not rescanned per iteration.
    sets_by_session = (
        {str(key): group for key, group in sets.groupby("session_id", sort=False)}
        if not sets.empty else {}
    )
    sets_by_exercise = (
        {str(key): group for key, group in sets.groupby("exercise_id", sort=False)}
        if not sets.empty else {}
    )
    allowed_sessions = strength_trend._session_ids(
        conn, "1900-01-01", as_of, None, True
    )
    excluded_sets = strength_trend._excluded_sets(conn)
    # Feedback is merged once per session. A session with no feedback is unavailable below,
    # never treated as zero load.
    feedback_by_session = {
        str(session["session_id"]): feedback_feature.merged(
            conn, str(session["session_id"])
        )
        for _, session in sessions.iterrows()
    }
    for _, session in sessions.iterrows():
        session_id = str(session["session_id"])
        group = sets_by_session.get(session_id, empty_sets)
        work = group[group["is_working_set"].fillna(False).astype(bool)] if not group.empty else group
        feedback = feedback_by_session.get(session_id)
        if feedback:
            feedback_count += 1
        load = (
            monitoring.session_load(feedback) if feedback
            else monitoring.Unavailable("no feedback")
        )
        tonnage, tonnage_status = _session_tonnage(group, work)
        dose_rows.append({
            "session_id": session_id,
            "date": str(session["occurred_on"])[:10],
            "session_type": str(session.get("session_type") or ""),
            "working_sets": int(len(work)),
            "hard_sets": monitoring.hard_sets(work, exposure_config),
            "tonnage_kg": None if tonnage is None else round(tonnage, 1),
            "tonnage_status": tonnage_status,
            "session_load_au": None if isinstance(load, monitoring.Unavailable) else round(float(load), 1),
        })

    associations: list[dict[str, Any]] = []
    for exercise_id in exercises:
        observations = strength_trend.observations(
            conn, exercise_id, "1900-01-01", as_of,
            frame=None if derived_sets else sets_by_exercise.get(exercise_id, empty_sets),
            session_ids=allowed_sessions,
            excluded=excluded_sets,
        )
        if len(observations) < 2:
            continue
        dates = [item.date for item in observations]
        hard_pairs: list[tuple[float, float]] = []
        load_pairs: list[tuple[float, float]] = []
        for index, observation in enumerate(observations[:-1]):
            next_observation = observations[index + 1]
            session_id = observation.session_id
            group = sets_by_session.get(str(session_id), empty_sets)
            work = group[group["is_working_set"].fillna(False).astype(bool)] if not group.empty else group
            hard_pairs.append((
                float(monitoring.hard_sets(work, exposure_config)),
                next_observation.estimate.kg,
            ))
            feedback = feedback_by_session.get(str(session_id))
            load = monitoring.session_load(feedback) if feedback else monitoring.Unavailable("no feedback")
            if not isinstance(load, monitoring.Unavailable):
                load_pairs.append((float(load), next_observation.estimate.kg))
        exercise_sets = sets_by_exercise.get(exercise_id, empty_sets)
        exercise_work = (
            exercise_sets[exercise_sets["is_working_set"].fillna(False).astype(bool)]
            if not exercise_sets.empty else exercise_sets
        )
        dose = []
        if not exercise_work.empty:
            for day, day_sets in exercise_work.groupby("date", sort=True):
                dose.append({
                    "date": str(day)[:10],
                    "working_sets": int(len(day_sets)),
                    "hard_sets": int(monitoring.hard_sets(day_sets, exposure_config)),
                })
        associations.append({
            "exercise_id": exercise_id,
            "observations": len(observations),
            "first": dates[0],
            "last": dates[-1],
            "dose": dose,
            "hard_sets_vs_next_e1rm": _corr(hard_pairs),
            "session_load_vs_next_e1rm": _corr(load_pairs),
            "hard_sets_points": [
                {"x": round(x, 1), "y": round(y, 1)} for x, y in hard_pairs
            ],
            "session_load_points": [
                {"x": round(x, 1), "y": round(y, 1)} for x, y in load_pairs
            ],
        })

    calibration = calibration_observations.observations(conn, to_date=as_of)
    calibration_block = {
        "as_of": as_of,
        "method_version": E1RM_METHOD_VERSION,
        "historical_state_reconstructable": False,
        "note": (
            "The factor and CI are the state available as of the selected date. "
            "They are not necessarily the factor that was available on each historical test date."
        ),
        "observations": [item.as_dict() for item in calibration],
    }
    return {
        "meta": {
            "analysis_version": ANALYSIS_VERSION,
            "as_of": as_of,
            "database_fingerprint": (
                fingerprint_connection(conn) if db_path is None
                else _fingerprint_path(db_path)
            ),
            "read_only": True,
            "seed": SEED,
            "basis": "raw formula-derived e1RM",
            "note": "Descriptive associations only; no causal claim or model adoption.",
        },
        "missingness": {
            "sessions": int(len(sessions)),
            "sessions_with_feedback": feedback_count,
            "sets": int(len(sets)),
            "exercises": len(exercises),
        },
        "dose": dose_rows,
        "associations": associations,
        "calibration": calibration_block,
        "limitations": [
            "Dose-response and lagged associations are observational and descriptive.",
            "Small n and missing feedback make many associations insufficient.",
            "Correlation does not establish causation or validate a predictive model.",
            "No model, prescription recommendation or causal claim is produced.",
            "Calibration context is current-as-of; historical factor state is not reconstructed.",
        ],
    }


def _fingerprint_path(db_path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(db_path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Monitoring exploratory analysis",
        "",
        "Read-only descriptive analysis. Personal output is local-only and must not be committed.",
        "",
        "## Method",
        "",
        f"- Analysis version: {report['meta']['analysis_version']}",
        f"- As of: {report['meta']['as_of']}",
        f"- Database fingerprint: {report['meta']['database_fingerprint']}",
        f"- Seed: {report['meta']['seed']}",
        f"- Note: {report['meta']['note']}",
        "",
        "## Coverage",
        "",
        "| metric | count |",
        "|---|---|",
    ]
    for key, value in report["missingness"].items():
        lines.append(f"| {key} | {value} |")
    lines.extend([
        "",
        "## Dose by session",
        "",
        "| date | type | working sets | hard sets | tonnage kg | session load AU |",
        "|---|---|---|---|---|---|",
    ])
    for row in report["dose"]:
        load = row["session_load_au"] if row["session_load_au"] is not None else "Unavailable"
        tonnage = (
            "Unavailable" if row["tonnage_kg"] is None
            else f"{row['tonnage_kg']} ({row['tonnage_status']})"
        )
        lines.append(
            f"| {row['date']} | {row['session_type']} | {row['working_sets']} | "
            f"{row['hard_sets']} | {tonnage} | {load} |"
        )
    lines.extend([
        "",
        "## Lagged associations",
        "",
        "| exercise | observations | hard sets vs next e1RM | session load vs next e1RM |",
        "|---|---|---|---|",
    ])
    for row in report["associations"]:
        hard = row["hard_sets_vs_next_e1rm"]
        load = row["session_load_vs_next_e1rm"]
        lines.append(
            f"| {row['exercise_id']} | {row['observations']} | "
            f"{hard['status']} (n={hard['n']}, r={hard['r']}) | "
            f"{load['status']} (n={load['n']}, r={load['r']}) |"
        )
    lines.extend([
        "",
        "## Calibration transparency",
        "",
        f"- As of: {report['calibration']['as_of']}",
        f"- Method version: {report['calibration']['method_version']}",
        f"- Historical state reconstructable: {report['calibration']['historical_state_reconstructable']}",
        f"- {report['calibration']['note']}",
        "",
        "| test date | exercise | measured | prior raw | factor | applied | CI |",
        "|---|---|---|---|---|---|---|",
    ])
    for row in report["calibration"]["observations"]:
        ci = (
            "Unavailable" if row["calibration_ci_low"] is None
            else f"{row['calibration_ci_low']}–{row['calibration_ci_high']}"
        )
        prior = "Unavailable" if row["prior_raw_e1rm_kg"] is None else row["prior_raw_e1rm_kg"]
        lines.append(
            f"| {row['performed_on']} | {row['exercise_id']} | {row['measured_kg']} | "
            f"{prior} | {row['existing_calibration_factor']} | "
            f"{row['existing_factor_applied']} | {ci} |"
        )
    lines.extend(["", "## Limitations", ""])
    lines.extend(f"- {item}" for item in report["limitations"])
    lines.append("")
    return "\n".join(lines)
