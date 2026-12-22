"""Periodic review reminders.

These are prompts to inspect evidence, not controllers. The only write is an append-only
human acknowledgement (completed/snoozed); no threshold or prescription is changed here.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

from strength_coach.domain.symptoms import flare_from
from strength_coach.features import afc_gate, injury_signal, test_cadence
from strength_coach.store import queries
from strength_coach.utils import config_io


@dataclass(frozen=True)
class ReviewTask:
    """A pending review item with the evidence needed for human assessment."""

    key: str
    label: str
    kind: str
    status: str
    due_on: str | None
    summary: str
    why: str
    steps: tuple[str, ...]
    dont: tuple[str, ...]
    doc: str
    periodic: bool = False
    details: dict[str, Any] | None = None

    def as_dict(self) -> dict:
        return {
            "key": self.key, "label": self.label, "kind": self.kind,
            "status": self.status, "due_on": self.due_on, "summary": self.summary,
            "why": self.why, "steps": list(self.steps), "dont": list(self.dont),
            "doc": self.doc, "periodic": self.periodic, "details": self.details or {},
        }


def _config() -> dict:
    raw, _source = config_io.load_yaml("reviews")
    return raw or {}


def _latest(conn, task_key: str) -> dict | None:
    row = conn.execute(
        """
        SELECT * FROM maintenance_review
         WHERE task_key = ?
         ORDER BY reviewed_on DESC, rowid DESC LIMIT 1
        """,
        (task_key,),
    ).fetchone()
    return dict(row) if row is not None else None


#: Tasks whose snooze is a human decision; every other review is state-driven and not snoozable.
SNOOZE_KEYS = (
    "readiness_thresholds", "exercise_substitution", "fatigue_signals",
    "phase5a_review", "afc_device_acceptance",
)


def snooze_days(task_key: str) -> int:
    config = _config()
    if task_key in SNOOZE_KEYS:
        return int((config.get(task_key) or {}).get("snooze_days", 14))
    raise ValueError(f"no snooze policy for {task_key!r}")


def _task(conn, key: str, on_date: str, config: dict) -> ReviewTask:
    cfg = config.get(key) or {}
    if key == "readiness_thresholds":
        return _readiness_task(conn, on_date, cfg)
    if key == "exercise_substitution":
        return _substitution_task(conn, on_date, cfg)
    if key == "fatigue_signals":
        return _periodic_task(conn, on_date, "fatigue_signals", cfg, "Fatigue signals")
    if key == "strength_test":
        return _test_task(conn, on_date, cfg)
    if key == "srpe_coverage":
        return _srpe_task(conn, on_date, cfg)
    if key == "back_pattern":
        return _back_task(conn, on_date, cfg)
    if key == "phase5a_review":
        return _phase5a_task(conn, on_date, cfg)
    if key == "afc_5a_historical":
        return _afc5a_task(conn, on_date, cfg)
    if key == "afc_device_acceptance":
        return _followup_task(conn, on_date, key, cfg)
    raise ValueError(f"unknown review task {key!r}")


def _periodic_task(
    conn, on_date: str, key: str, cfg: dict, default_label: str,
) -> ReviewTask:
    last = _latest(conn, key)
    interval = dt.timedelta(weeks=int(cfg.get("interval_weeks", 12)))
    if last and last["action"] == "snoozed" and str(last["snoozed_until"]) >= on_date:
        return ReviewTask(
            key, str(cfg.get("label", default_label)), "periodic", "snoozed",
            str(last["snoozed_until"]),
            f"Snoozed until {last['snoozed_until']}.", str(cfg.get("why", "")),
            tuple(cfg.get("steps") or ()), tuple(cfg.get("dont") or ()),
            str(cfg.get("doc", "")), True,
            {"last_completed": last.get("reviewed_on")},
        )
    completed = str(last["reviewed_on"]) if last and last["action"] == "completed" else None
    sessions_since = None
    if completed is not None:
        sessions_since = conn.execute(
            "SELECT COUNT(*) AS n FROM session WHERE occurred_on > ? AND occurred_on <= ? AND voided = 0",
            (completed, on_date),
        ).fetchone()[0]
    if completed is None:
        due_on = on_date
        status, summary = "due", f"No {default_label.lower()} recorded."
    else:
        due_on = (dt.date.fromisoformat(completed) + interval).isoformat()
        by_sessions = sessions_since is not None and sessions_since >= int(cfg.get("interval_sessions", 40))
        status = "due" if (on_date >= due_on or by_sessions) else "not_due"
        summary = (
            f"{default_label} are due for review."
            if status == "due" else f"Next review {due_on}."
        )
    return ReviewTask(
        key, str(cfg.get("label", default_label)), "periodic", status, due_on,
        summary, str(cfg.get("why", "")), tuple(cfg.get("steps") or ()),
        tuple(cfg.get("dont") or ()), str(cfg.get("doc", "")), True,
        {"last_completed": completed, "interval_weeks": cfg.get("interval_weeks", 12),
         "sessions_since": sessions_since},
    )


def _followup_task(conn, on_date: str, key: str, cfg: dict) -> ReviewTask:
    """A dated follow-up that never starts work by itself.

    It is a reminder with a precondition date: before that date it waits, after it it is due,
    and a recorded completion hides it. It never changes a prescription or a configuration.
    """
    label = str(cfg.get("label", key.replace("_", " ").title()))
    last = _latest(conn, key)
    if last and last["action"] == "completed":
        return ReviewTask(
            key, label, "followup", "done", None,
            f"Completed {last['reviewed_on']}.", str(cfg.get("why", "")),
            tuple(cfg.get("steps") or ()), tuple(cfg.get("dont") or ()),
            str(cfg.get("doc", "")),
        )
    not_before = cfg.get("not_before")
    if not_before and on_date < str(not_before):
        return ReviewTask(
            key, label, "followup", "waiting", str(not_before),
            f"Waits until {not_before}.", str(cfg.get("why", "")),
            tuple(cfg.get("steps") or ()), tuple(cfg.get("dont") or ()),
            str(cfg.get("doc", "")),
        )
    return ReviewTask(
        key, label, "followup", str(cfg.get("status", "due")), on_date,
        "Ready; this follow-up does not start any work by itself.", str(cfg.get("why", "")),
        tuple(cfg.get("steps") or ()), tuple(cfg.get("dont") or ()),
        str(cfg.get("doc", "")), True,
    )


def _afc5a_task(conn, on_date: str, cfg: dict) -> ReviewTask:
    """Read-only rolling count-only gate for the AFC-5a pre-registration."""
    gate = afc_gate.status(conn, on_date=on_date)
    label = str(cfg.get("label", "AFC-5a — rolling gate"))
    if gate["met"]:
        status = "attention"
        summary = (
            "Gate met — freeze this 12-week window and record owner approval in the "
            "pre-registration."
        )
    else:
        status = "waiting"
        best = gate.get("best_lift")
        if best:
            lift = (
                f"best main lift {best['display']} has {best['sessions']}/"
                f"{gate['required_lift_sessions']} sessions"
            )
        else:
            lift = (
                f"no main lift has {gate['required_lift_sessions']} sessions yet"
            )
        summary = (
            f"Rolling 12-week gate not met: {gate['eligible_sessions']}/"
            f"{gate['required_sessions']} gate-eligible sessions; {lift}."
        )
    return ReviewTask(
        "afc_5a_historical", label, "followup", status, None, summary,
        str(cfg.get("why", "")), tuple(cfg.get("steps") or ()),
        tuple(cfg.get("dont") or ()), str(cfg.get("doc", "")), False,
        {"gate": gate},
    )


def _phase5a_task(conn, on_date: str, cfg: dict) -> ReviewTask:
    """Explicit Phase 5A gate; never starts Phase 5B or changes monitoring."""
    start = str(cfg.get("start_date", "2026-10-30"))
    due = str(cfg.get("due_date", "2026-12-18"))
    last = _latest(conn, "phase5a_review")
    if last and last["action"] == "completed":
        return ReviewTask(
            "phase5a_review", str(cfg.get("label", "Phase 5A — Prospective validation review")),
            "roadmap", "completed", due,
            f"Completed {last['reviewed_on']}; decision {last.get('decision')}.",
            str(cfg.get("why", "")), tuple(cfg.get("steps") or ()),
            tuple(cfg.get("dont") or ()), str(cfg.get("doc", "")), True,
            {"start_date": start, "due_date": due, "last_completed": last.get("reviewed_on"),
             "decision": last.get("decision")},
        )
    if last and last["action"] == "snoozed" and str(last["snoozed_until"]) >= on_date:
        return ReviewTask(
            "phase5a_review", str(cfg.get("label", "Phase 5A — Prospective validation review")),
            "roadmap", "snoozed", str(last["snoozed_until"]),
            f"Snoozed until {last['snoozed_until']}.",
            str(cfg.get("why", "")), tuple(cfg.get("steps") or ()),
            tuple(cfg.get("dont") or ()), str(cfg.get("doc", "")), True,
            {"start_date": start, "due_date": due, "last_completed": None},
        )
    if on_date < start:
        status = "planned"
        summary = f"Planned to start {start}; due {due}."
    elif on_date >= due:
        status = "attention"
        summary = f"Phase 5A review is due (window ended {due})."
    else:
        status = "due"
        summary = f"Phase 5A observation window is active until {due}; review remains pending."
    return ReviewTask(
        "phase5a_review", str(cfg.get("label", "Phase 5A — Prospective validation review")),
        "roadmap", status, due, summary, str(cfg.get("why", "")),
        tuple(cfg.get("steps") or ()), tuple(cfg.get("dont") or ()),
        str(cfg.get("doc", "")), True,
        {"start_date": start, "due_date": due, "last_completed": None},
    )


def _readiness_task(conn, on_date: str, cfg: dict) -> ReviewTask:
    return _periodic_task(conn, on_date, "readiness_thresholds", cfg,
                          "Readiness thresholds")


def _substitution_task(conn, on_date: str, cfg: dict) -> ReviewTask:
    return _periodic_task(conn, on_date, "exercise_substitution", cfg,
                          "Substitution suggestions")


def _test_task(conn, on_date: str, cfg: dict) -> ReviewTask:
    report = test_cadence.status(conn, on_date)
    status = "due" if report.get("due") else "not_due"
    summary = (
        f"{report.get('next_scheme')} due by {report.get('next_due')}."
        if status == "due" else f"Not due; next {report.get('next_scheme')} by {report.get('next_due')}."
    )
    return ReviewTask(
        "strength_test", str(cfg.get("label", "3RM/5RM strength test")),
        "data", status, report.get("next_due"), summary, str(cfg.get("why", "")),
        tuple(cfg.get("steps") or ()), tuple(cfg.get("dont") or ()),
        str(cfg.get("doc", "")), False, report,
    )


def _srpe_task(conn, on_date: str, cfg: dict) -> ReviewTask:
    days = int(cfg.get("window_days", 56))
    start = (dt.date.fromisoformat(on_date) - dt.timedelta(days=days)).isoformat()
    sessions = conn.execute(
        "SELECT COUNT(*) AS n FROM session WHERE occurred_on BETWEEN ? AND ? AND voided = 0",
        (start, on_date),
    ).fetchone()[0]
    covered = conn.execute(
        """
        SELECT COUNT(DISTINCT f.session_id) AS n
          FROM session_feedback f
          JOIN session s ON s.session_id = f.session_id
         WHERE s.occurred_on BETWEEN ? AND ?
           AND f.srpe IS NOT NULL AND f.duration_min IS NOT NULL
        """,
        (start, on_date),
    ).fetchone()[0]
    pct = round(100 * covered / sessions, 1) if sessions else 0.0
    target = float(cfg.get("target_pct", 80))
    minimum = int(cfg.get("minimum_sessions", 6))
    status = "ok" if (sessions >= minimum and pct >= target) else "attention"
    return ReviewTask(
        "srpe_coverage", str(cfg.get("label", "sRPE/duration coverage")),
        "data", status, None,
        f"{covered}/{sessions} recent sessions with sRPE + duration ({pct}%).",
        str(cfg.get("why", "")), tuple(cfg.get("steps") or ()),
        tuple(cfg.get("dont") or ()), str(cfg.get("doc", "")), False,
        {"sessions": sessions, "covered": covered, "pct": pct, "target_pct": target},
    )


def _back_task(conn, on_date: str, cfg: dict) -> ReviewTask:
    symptom = queries.latest_symptom(conn, on_date)
    recent = int(cfg.get("recent_days", 14))
    # A clean level-0 reading is not an episode; only an actual flare asks for a review.
    # Use the shared flare definition so a settled level-1 reading is also not a false alarm.
    is_flare = bool(
        symptom
        and flare_from(int(symptom["level"])) is True
    )
    status = "attention" if is_flare and symptom.get("logged_on") and (
        dt.date.fromisoformat(on_date) - dt.date.fromisoformat(str(symptom["logged_on"]))
    ).days <= recent else "ok"
    summary = (
        f"Recent back flare logged {symptom['logged_on']} (level {symptom['level']}/3)."
        if status == "attention" else "No recent back flare logged."
    )
    return ReviewTask(
        "back_pattern", str(cfg.get("label", "Back-pattern review")),
        "data", status, None, summary, str(cfg.get("why", "")),
        tuple(cfg.get("steps") or ()), tuple(cfg.get("dont") or ()),
        str(cfg.get("doc", "")), False,
        {"latest_symptom": symptom.get("logged_on") if symptom else None,
         "level": symptom.get("level") if symptom else None},
    )


def _injury_region_tasks(conn, on_date: str, config: dict) -> list[ReviewTask]:
    """One review prompt per flaring region, other than the back.

    The back keeps its own `back_pattern` task because its rules are special-cased and its
    key is already in use. A region appears only while it is flaring: eleven permanent "no
    flare" rows would bury the tasks that need attention, and a resolved region needs no
    prompt. Nothing here changes a rating.
    """
    cfg = config.get("injury_region") or {}
    signal = injury_signal.compute(conn, on_date)
    tasks: list[ReviewTask] = []
    for region in signal.regions:
        if region.region == "low_back":
            continue
        if region.status != injury_signal.STATUS_ACTIVE:
            continue
        template = str(cfg.get("label") or "{label} flare review")
        tasks.append(
            ReviewTask(
                key=f"injury_{region.region}",
                label=template.replace("{label}", region.label),
                kind="data",
                status="attention",
                due_on=region.last_flare_on,
                summary=(
                    f"A flare is logged for {region.label} (level {region.latest_level}/3); "
                    f"{len(region.linked_exercises)} configured lifts load this region"
                ),
                why=str(cfg.get("why", "")),
                steps=tuple(cfg.get("steps") or ()),
                dont=tuple(cfg.get("dont") or ()),
                doc=str(cfg.get("doc", "docs/technical/readiness/INJURY-SIGNAL.md")),
                details={
                    "region": region.region,
                    "latest_level": region.latest_level,
                    "last_flare_on": region.last_flare_on,
                    "linked_exercises": list(region.linked_exercises),
                },
            )
        )
    return tasks


def status(conn, on_date: str) -> dict:
    config = _config()
    tasks = []
    for key in (
        "readiness_thresholds", "exercise_substitution", "fatigue_signals",
        "strength_test", "srpe_coverage",
        "back_pattern", "phase5a_review",
        "afc_device_acceptance", "afc_5a_historical",
    ):
        task = _task(conn, key, on_date, config).as_dict()
        # The UI labels its snooze button from this, so the button cannot promise two weeks
        # while the policy snoozes a quarter.
        task["snooze_days"] = (
            int((config.get(key) or {}).get("snooze_days", 14)) if key in SNOOZE_KEYS else None
        )
        tasks.append(task)
    # One extra prompt per flaring region, appended here because the key is data-driven.
    tasks.extend(task.as_dict() for task in _injury_region_tasks(conn, on_date, config))
    # The former "Volume review (standing)" reminder was removed on 2026-11-22: it had no clock
    # and no acknowledgement, so it read as a permanent warning on Today. The budget is inspected
    # in the Prescribe volume panels; enabling it must not re-add a reminder here.
    due = [task for task in tasks if task["status"] in {"due", "attention"}]
    return {"on_date": on_date, "due_count": len(due), "tasks": tasks}
