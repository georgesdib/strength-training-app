"""The command line: the v0 slice.

    strength-coach import
    strength-coach run --date 2026-10-20 [--llm on]

`run` is docs/V0-SCOPE.md section 1: ingest if needed, prescribe the requested day, persist the
prescription inside a run trace, and print a rationale that cites a rule or a stored fact for
every number.

The rubric calibration loop is retired (`DEC-EVAL-09`): there is no `review` or `calibrate`
command, and historical marks are readable through `GET /api/review/<session>`.
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from dataclasses import replace
from pathlib import Path

import pandas as pd
import yaml

from strength_coach import __version__, modalities, settings_profile, workout
from strength_coach.agents import (
    build_client,
    explain_prescription,
    load_settings,
)
from strength_coach.analytics import core as derived_core
from strength_coach.critique import UnknownSessionError
from strength_coach.domain import e1rm as e1rm_mod
from strength_coach.domain.athlete_state import suitability_values
from strength_coach.features import breaks as breaks_feature
from strength_coach.features import (
    continuity_calibration,
    heavy_spinal,
    prescription_provenance,
    readiness_baseline,
    readiness_feedback,
    readiness_score,
    retrospective_validation,
)
from strength_coach.features import deload as deload_feature
from strength_coach.features import demands as demands_feature
from strength_coach.features import e1rm_calibration as e1rm_calibration_feature
from strength_coach.features import e1rm_override_ledger as e1rm_override_ledger_feature
from strength_coach.features import exposure as exposure_ratio_feature
from strength_coach.features import fatigue_fitness as fatigue_fitness_feature
from strength_coach.features import high_intensity_exposure as exposure_feature
from strength_coach.features import injury_signal as injury_signal_mod
from strength_coach.features import measurements as measurements_feature
from strength_coach.features import observations as observations_feature
from strength_coach.features import outcomes as outcomes_feature
from strength_coach.features import programme as programme_feature
from strength_coach.features import prospective as prospective_feature
from strength_coach.features import readiness as readiness_feature
from strength_coach.features import readiness_registry as readiness_registry_feature
from strength_coach.features import regime_change as regime_feature
from strength_coach.features import relative_strength as relative_strength_feature
from strength_coach.features import residual as residual_feature
from strength_coach.features import shadow_report as shadow_report_feature
from strength_coach.features import strength_trend as strength_trend_feature
from strength_coach.features import volume as volume_feature
from strength_coach.prescribe import (
    build_prescription,
    demand_scope,
    fatigue_selection,
    resolver,
    resolver_admin,
    resolver_policy,
    session_identity,
    templates,
)
from strength_coach.prescribe import config as prescribe_config
from strength_coach.prescribe import deload as deload_mod
from strength_coach.prescribe import schedule as schedule_mod
from strength_coach.prescribe import selection as selection_mod
from strength_coach.prescribe import shadow as shadow_feature
from strength_coach.prescribe import volume_budget as volume_budget_mod
from strength_coach.prescribe.evaluator import EvaluationInputs
from strength_coach.rules import RuleContext
from strength_coach.store import (
    db,
    exercise_admin,
    importer,
    ios_devices,
    queries,
    repositories,
    symptom_attribution,
)
from strength_coach.trace import RunTrace
from strength_coach.utils import io_utils, ios_credentials, paths
from strength_coach.utils import readiness as readiness_utils

READINESS_CLI_FIELDS = {field: field for field in readiness_utils.INPUT_SCORE_FIELDS}
READINESS_CLI_FIELDS.update({field: field for field in readiness_utils.MEASURE_FIELDS})



def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="strength-coach", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--db", default=None, help="database path (default: data/coach.db)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("import", help="load data/raw into the store")

    analytics = sub.add_parser("analytics", help="derived analytics families")
    analytics_sub = analytics.add_subparsers(dest="analytics_command", required=True)
    analytics_build = analytics_sub.add_parser(
        "build", help="backfill/refresh the core derived family"
    )
    analytics_build.add_argument("--batch-size", type=int, default=200)

    run = sub.add_parser("run", help="prescribe a date from the latest session")
    run.add_argument("--date", required=True, help="date to prescribe, YYYY-MM-DD")
    run.add_argument("--session-type", choices=("auto", "squat", "hinge", "bench_squat", "bench_hinge", "accessory"),
                     default="auto", help="session emphasis (default: auto rolling)")
    run.add_argument("--llm", choices=("on", "off"), default="off",
                     help="ask the configured model for a narrative (default: off)")
    run.add_argument("--force", action="store_true",
                     help="regenerate even if this date was already prescribed")
    run.add_argument("--deload", choices=("ask", "yes", "no"), default="ask",
                     help="scheduled deload: ask (interactive, default no), yes, or no")
    run.add_argument("--apply-selection", action="store_true",
                     help="apply the shadow selector's exercise substitutions")
    run.add_argument("--selection-confirm", action="store_true",
                     help="confirm a near-comparable (class B) substitution; class C is never automatic")
    run.add_argument("--minimum-session", action="store_true",
                     help="user-selected volume-only minimum session (MOD-MIN-001)")
    run.add_argument("--target-minutes", type=int, choices=(30, 45, 60), default=None,
                     help="minimum-session target; default from config (45)")
    run.add_argument("--minimum-include-main", action="store_true",
                     help="deeper tier: also reduce main-lift sets to the floor")
    run.add_argument("--technique-throttle", action="store_true",
                     help="user-declared: cap load at 90%% and floor RIR at 3 for this session "
                          "(MOD-TECH-001)")
    run.add_argument("--drop-confirm", action="store_true",
                      help="confirm a drop inside the competition window")
    run.add_argument("--throttle-pattern", action="append", default=None, metavar="PATTERN",
                     help="restrict the throttle to a movement pattern (e.g. squat, hinge); "
                          "repeat for several patterns; default is the session's main lifts")

    state = sub.add_parser("state", help="show or import athlete state (goals, limits, suitability)")
    state.add_argument("--import", dest="import_file", default=None,
                       help="YAML file of athlete state to record")
    state.add_argument("--force", action="store_true",
                       help="append a new version even if state is already recorded")
    state.add_argument("--rate", metavar="EXERCISE", default=None,
                       help="record a suitability rating for one exercise")
    state.add_argument("--retire", metavar="CONSTRAINT_ID", type=int, default=None,
                       help="end a recorded constraint with no replacement")
    state.add_argument("--evidence", default=None,
                       help="why the constraint was retired (with --retire)")
    state.add_argument("--can-do", choices=("yes", "no"), default="yes")
    state.add_argument("--will-do", choices=("yes", "no"), default="yes")
    state.add_argument("--feels-bad", choices=("yes", "no"), default="no")
    state.add_argument("--note", default=None)
    state.add_argument("--volume-budget", choices=("on", "off"), default=None,
                       help="enable or disable the accessory-only weekly volume budget")
    state.add_argument("--main-lift-policy", choices=("preserve", "reduce", "drop"),
                       default=None,
                       help="preserve keeps main lifts even when the group quota is full")
    state.add_argument("--exposure-trim", choices=("on", "off"), default=None,
                       help="opt in to the rolling hard-set exposure accessory trim "
                            "(off by default; DEC-EXPOSURE-02)")

    settings = sub.add_parser("settings", help="profile-backed settings (step 4)")
    settings_sub = settings.add_subparsers(dest="settings_action", required=True)
    profile = settings_sub.add_parser("profile", help="show or append a settings profile version")
    profile.add_argument("action", choices=("show", "set", "unset", "reset"))
    profile.add_argument("values", nargs="*", help="KEY=VALUE for set, KEY for unset")
    profile.add_argument("--date", default=None, help="effective date (default today)")
    profile.add_argument("--guard-confirm", action="store_true",
                         help="confirm a guarded setting change")
    profile.add_argument(
        "--resolver-enable-confirm", action="store_true",
        help="explicitly confirm a false->true resolver.enabled transition",
    )
    profile.add_argument("--reason", default=None, help="required reason for guarded settings")
    resolver_cmd = sub.add_parser("resolver", help="validate policy and preview generated sessions")
    resolver_sub = resolver_cmd.add_subparsers(dest="resolver_action", required=True)
    resolver_policy_cmd = resolver_sub.add_parser(
        "policy", help="show, validate/save or restore the structural policy"
    )
    resolver_policy_cmd.add_argument(
        "policy_action", choices=("show", "save", "restore"),
    )
    resolver_policy_cmd.add_argument(
        "--file", default=None, help="source YAML for 'save'; defaults to stdin"
    )
    resolver_policy_cmd.add_argument(
        "--yaml", action="store_true", help="print the full YAML for 'show'"
    )
    resolver_preview = resolver_sub.add_parser(
        "preview", help="build a read-only generated-session preview"
    )
    resolver_preview.add_argument("--date", required=True, help="YYYY-MM-DD")
    resolver_preview.add_argument(
        "--session-type", choices=("auto",) + templates.SESSION_TYPES + ("accessory",),
        default="auto",
    )
    resolver_preview.add_argument(
        "--top-set-intent", choices=("off", "preferred", "required"), default=None,
        help="override the profile's top-set intent for this preview",
    )
    resolver_preview.add_argument(
        "--allow-unknown-readiness", action="store_true",
        help="acknowledge an unknown/partial readiness score for a current/future date",
    )
    resolver_preview.add_argument("--json", action="store_true")
    resolver_validate = resolver_sub.add_parser(
        "validate", help="validate a policy YAML without writing it"
    )
    resolver_validate.add_argument("--file", default=None, help="source YAML; defaults to stdin")

    modalities_parser = settings_sub.add_parser("modalities", help="list or update modality toggles")
    modalities_parser.add_argument("action", choices=("list", "show", "set"))
    modalities_parser.add_argument("module", nargs="?", default=None)
    modalities_parser.add_argument("values", nargs="*", help="enabled=on|off or factor=value")
    modalities_parser.add_argument("--date", default=None)
    modalities_parser.add_argument("--guard-confirm", action="store_true")
    modalities_parser.add_argument("--reason", default=None)

    programme = sub.add_parser("programme", help="forecast a rolling four-session-type horizon")
    programme.add_argument("--weeks", type=int, required=True)
    programme.add_argument("--remaining", action="store_true",
                           help="start today instead of the block anchor")
    programme.add_argument("--start", default=None, help="YYYY-MM-DD")
    programme.add_argument("--sessions-per-week", type=int, choices=(1, 2, 3, 4, 5), default=3)
    programme.add_argument("--start-session-type",
                           choices=("auto", "squat", "hinge", "bench_squat", "bench_hinge"),
                           default=None,
                           help="first session type; default: rolling")
    programme.add_argument("--apply-selection", action="store_true",
                           help="apply the shadow selector's exercise substitutions to each forecast")
    programme.add_argument("--selection-confirm", action="store_true",
                           help="confirm a near-comparable (class B) substitution")

    e1rm = sub.add_parser("e1rm", help="set or list manual e1RM overrides")
    e1rm_sub = e1rm.add_subparsers(dest="action", required=True)
    setter = e1rm_sub.add_parser("set", help="override the e1RM for one lift")
    setter.add_argument("--exercise", required=True, help="canonical exercise id")
    setter.add_argument("--kg", type=float, required=True, help="e1RM in kg")
    setter.add_argument("--from", dest="effective_from", default=None,
                        help="YYYY-MM-DD (default: today)")
    setter.add_argument("--until", dest="expires_on", default=None,
                        help="YYYY-MM-DD; omit for no expiry")
    setter.add_argument("--reason", default=None, help="why this override exists")
    e1rm_sub.add_parser("list", help="show recorded overrides and withdrawals")
    withdraw = e1rm_sub.add_parser(
        "withdraw", help="withdraw an override from a date (append-only tombstone)"
    )
    withdraw.add_argument("--exercise", required=True, help="canonical exercise id")
    withdraw.add_argument("--from", dest="effective_from", default=None,
                          help="YYYY-MM-DD (default: today)")
    withdraw.add_argument("--reason", required=True, help="why the override is withdrawn")
    e1rm_cal = e1rm_sub.add_parser(
        "calibrate", help="compare measured tests with the formula estimate (report only)"
    )
    e1rm_cal.add_argument("--window-days", type=int, default=84,
                          help="look-back window before each test (default 84)")
    e1rm_needed = e1rm_sub.add_parser(
        "tests-needed",
        help="show counted measured tests per lift against the calibration gate",
    )
    e1rm_needed.add_argument("--window-days", type=int, default=84,
                             help="look-back window before each test (default 84)")

    test = sub.add_parser("test", help="record a 3RM/5RM (or confirmed 1RM) strength test")
    test.add_argument("--status", action="store_true",
                      help="show the 3RM/5RM cadence instead of recording a test")
    test.add_argument("--exercise", help="canonical exercise id")
    test.add_argument("--kg", type=float, default=None, help="load used for the test")
    test.add_argument("--reps", type=int, default=None,
                      help="reps completed (3-5 recommended; 1 is a true 1RM and needs --max)")
    test.add_argument("--date", default=None, help="YYYY-MM-DD (default: today)")
    test.add_argument("--e1rm", type=float, default=None,
                      help="record this e1RM instead of the computed estimate")
    test.add_argument("--max", action="store_true",
                      help="declare a true 1RM test; requires confirmation and is rate-limited")
    test.add_argument("--yes", action="store_true",
                      help="skip the confirmation prompt (the value is printed first)")
    test.add_argument("--force", action="store_true",
                      help="allow a 1RM test inside the minimum interval")
    test.add_argument("--reason", default=None, help="optional note stored with the override")

    symptom = sub.add_parser("symptom", help="log or show a symptom reading for one region")
    symptom.add_argument("--date", default=None, help="YYYY-MM-DD (default: today)")
    symptom.add_argument("--region", default=None,
                         help="injury region (logging defaults to low_back; "
                              "--show defaults to all regions)")
    symptom.add_argument("--level", type=int, choices=(0, 1, 2, 3), default=None,
                         help="0 none, 1 awareness, 2 annoying, 3 limiting")
    symptom.add_argument("--settled", choices=("yes", "no", "unknown"), default=None,
                         help="settled within 48 hours? yes clears a level-1 reading; "
                              "no and unknown both count as not settled")
    symptom.add_argument("--char", action="append", default=None, dest="characters",
                         help="character descriptor; repeatable (pain, stiffness, "
                              "muscle_soreness, ... — see config/symptoms.v1.yaml)")
    symptom.add_argument("--side", default=None,
                         help="left, right, bilateral or central (optional)")
    symptom.add_argument("--note", default=None)
    symptom.add_argument("--timing", choices=symptom_attribution.TIMINGS,
                         default="pre_session", help="reading timing (default: pre_session)")
    symptom.add_argument("--session", default=None,
                         help="optional completed session id this symptom is attributed to")
    symptom.add_argument("--exercise", default=None,
                         help="optional lift performed in that session")
    symptom.add_argument("--onset", default=None,
                         help="onset date for an attributed symptom (YYYY-MM-DD)")
    symptom.add_argument("--confidence", choices=symptom_attribution.CONFIDENCES, default=None,
                         help="attribution confidence: possible, likely or strong")
    symptom.add_argument("--show", action="store_true", help="list recent entries")

    exercise = sub.add_parser("exercise", help="list or edit the exercise catalogue")
    exercise_sub = exercise.add_subparsers(dest="action", required=True)
    exercise_sub.add_parser("list", help="list canonical exercises and their source")
    editor = exercise_sub.add_parser("set", help="edit or add one exercise from JSON")
    editor.add_argument("--id", required=True, help="lower_snake_case canonical id")
    editor.add_argument("--json", required=True, dest="props_json",
                        help='JSON object of properties, e.g. {"pattern":"squat"}')
    demands_cmd = exercise_sub.add_parser(
        "demands", help="rate or inspect the companion demand catalogue"
    )
    demands_cmd.add_argument(
        "demands_action", choices=("report", "unrated", "set", "clear")
    )
    demands_cmd.add_argument("--exercise", default=None)
    demands_cmd.add_argument("--dimension", choices=demands_feature.DIMENSIONS, default=None)
    demands_cmd.add_argument("--level", choices=demands_feature.LEVELS, default=None)
    demands_cmd.add_argument("--confidence", choices=demands_feature.CONFIDENCES,
                             default=None)
    demands_cmd.add_argument("--reason", default=None)
    demands_cmd.add_argument("--evidence", default=None, help="comma-separated evidence ids")
    demands_cmd.add_argument("--json", action="store_true")

    readiness = sub.add_parser("readiness", help="record a readiness day")
    readiness.add_argument("action", choices=("set", "override", "calibrate", "shadow", "preset", "context", "feedback", "registry"))
    readiness.add_argument("registry_action", nargs="?",
                           choices=("list", "show", "set", "history", "preview", "rollback", "define"),
                           default=None, help="registry action (after 'readiness registry')")
    readiness.add_argument("--version", dest="registry_version", type=int, default=None,
                           help="registry version for rollback")
    readiness.add_argument("--key", default=None, help="new metric key (define)")
    readiness.add_argument("--label", default=None, help="new metric label (define)")
    readiness.add_argument("--role", choices=("core", "device"), default=None,
                           help="new metric role (define)")
    readiness.add_argument("--scale-min", type=float, default=None,
                           help="declared scale minimum (define)")
    readiness.add_argument("--scale-max", type=float, default=None,
                           help="declared scale maximum (define)")
    readiness.add_argument("--lower-is-better", action="store_true",
                           help="invert direction (define; default higher is better)")
    readiness.add_argument("--unit", default=None, help="unit (define)")
    readiness.add_argument("--weight", type=float, default=None, help="relative weight (define)")
    readiness.add_argument("--baseline-days", type=int, default=None,
                           help="device baseline window (define)")
    readiness.add_argument("--min-readings", type=int, default=None,
                           help="device minimum readings (define)")
    readiness.add_argument("--slope", type=float, default=None,
                           help="device ratio half-width (define)")
    readiness.add_argument("--counts-as-core", action=argparse.BooleanOptionalAction,
                           default=None, help="count toward the core minimum (define)")
    readiness.add_argument("--required", action="store_true",
                           help="add to require_any_of (define)")
    readiness.add_argument("--order", type=int, default=None,
                           help="display order (define; default last)")
    readiness.add_argument("--file", default=None,
                           help="registry payload JSON file (registry set/preview)")
    readiness.add_argument("--payload", default=None,
                           help="registry payload JSON text (registry set/preview)")
    readiness.add_argument("--json", action="store_true", help="machine-readable output")
    readiness.add_argument("--weeks", type=int, default=12)
    readiness.add_argument("--name", default=None, help="readiness preset key")
    readiness.add_argument("--flags", default=None,
                           help="comma-separated context flags; empty shows current flags")
    readiness.add_argument("--date", default=None, help="YYYY-MM-DD (default: today)")
    readiness.add_argument("--sleep", type=int, default=None)
    readiness.add_argument("--energy", type=int, default=None)
    readiness.add_argument("--mood", type=int, default=None)
    readiness.add_argument("--soreness", type=int, default=None)
    readiness.add_argument("--stress", type=int, default=None)
    readiness.add_argument("--hrv", dest="hrv_ms", type=float, default=None)
    readiness.add_argument("--rhr", dest="rhr_bpm", type=float, default=None)
    readiness.add_argument("--bodyweight", dest="bodyweight_kg", type=float, default=None)
    readiness.add_argument("--wearable-score", dest="wearable_score", type=float,
                           default=None, help="third-party readiness score, 0-100")
    readiness.add_argument("--note", default=None)
    readiness.add_argument("--value", type=float, default=None,
                           help="override value 0.00-1.00 (same scale as the score)")
    readiness.add_argument("--reason", default=None,
                           help="why the computed score is overridden")

    workout_parser = sub.add_parser("workout", help="inspect or finish the active live workout")
    workout_sub = workout_parser.add_subparsers(dest="action", required=True)
    workout_sub.add_parser("status", help="show the active workout")
    ws = workout_sub.add_parser("add-set", help="add a manual set to the active workout")
    ws.add_argument("--exercise", required=True)
    ws.add_argument("--load", type=float, default=None)
    ws.add_argument("--reps", type=int, default=None)
    ws.add_argument("--rir", type=int, default=None)
    ws.add_argument("--velocity", type=float, default=None)
    wu = workout_sub.add_parser("update-set", help="correct an actual set")
    wu.add_argument("--set-id", type=int, required=True)
    wu.add_argument("--load", type=float, default=None)
    wu.add_argument("--reps", type=int, default=None)
    wu.add_argument("--rir", type=int, default=None)
    wu.add_argument("--velocity", type=float, default=None)
    wr = workout_sub.add_parser("remove-set", help="remove an actual set")
    wr.add_argument("--set-id", type=int, required=True)
    we = workout_sub.add_parser("end", help="end the active workout")
    we.add_argument("--session-rpe", type=float, default=None)
    we.add_argument("--duration-min", type=float, default=None)
    we.add_argument("--not-recorded", action="store_true")
    we.add_argument("--productivity", type=int, choices=range(1, 6), default=None)
    we.add_argument("--note", default=None)
    workout_sub.add_parser("abandon", help="abandon the active workout")

    summary_parser = sub.add_parser(
        "summary", help="show the descriptive summary of a completed workout"
    )
    summary_parser.add_argument("workout_id")
    summary_parser.add_argument("--json", action="store_true")

    performance = sub.add_parser("performance", help="longitudinal strength and configured ratios")
    performance_sub = performance.add_subparsers(dest="performance_action", required=True)
    pe = performance_sub.add_parser("e1rm", help="raw e1RM observations and rolling median")
    pe.add_argument("--exercise", required=True)
    pe.add_argument("--from", dest="from_date", default="1900-01-01")
    pe.add_argument("--to", dest="to_date", default=None)
    pe.add_argument("--session-type", default=None)
    pe.add_argument("--include-deloads", action="store_true")
    pe.add_argument("--quality", choices=("ok", "degraded"), default="ok")
    pe.add_argument("--json", action="store_true")
    pdose = performance_sub.add_parser("dose", help="descriptive dose by session")
    pdose.add_argument("--from", dest="from_date", default=None)
    pdose.add_argument("--to", dest="to_date", default=None)
    pdose.add_argument("--json", action="store_true")
    pr = performance_sub.add_parser("ratios", help="configured relative-strength ratios")
    pr.add_argument("--relationship", default=None)
    pr.add_argument("--from", dest="from_date", default="1900-01-01")
    pr.add_argument("--to", dest="to_date", default=None)
    pr.add_argument("--json", action="store_true")
    wi = workout_sub.add_parser("import", help="preview/apply the workout CSV to the active workout")
    wi.add_argument("--file", required=True)
    wi.add_argument("--rep-file", default=None,
                    help="optional per-rep CSV (Exercise Name, Set Number, Metric Name, Rep Number, Velocity)")
    wi.add_argument("--apply", action="store_true")

    validate = sub.add_parser("validate", help="retrospective walk-forward model checks")
    validate.add_argument("--max-dates", type=int, default=12,
                          help="number of evaluation dates (default 12)")

    select = sub.add_parser("select", help="show shadow exercise-selection suggestions")
    select.add_argument("--date", required=True, help="YYYY-MM-DD")
    select.add_argument("--session-type", required=True,
                        choices=("squat", "hinge", "bench_squat", "bench_hinge"))
    select.add_argument("--include-different", action="store_true",
                        help="show class C (different lift/load basis) candidates")
    select.add_argument("--llm", action="store_true",
                        help="let the configured model choose from the filtered candidates")
    select.add_argument("--fatigue", action="store_true",
                        help="show the Part C fatigue-informed suggestion (suggest-only)")

    shadow_cmd = sub.add_parser(
        "shadow", help="review shadow decisions and the activation gate"
    )
    shadow_cmd.add_argument("--date", default=None)
    shadow_cmd.add_argument("--window-days", type=int, default=None)
    shadow_cmd.add_argument("--json", action="store_true")

    residual = sub.add_parser(
        "residual", help="VBT execution residual (shadow; read-only)"
    )
    residual.add_argument("--date", default=None)
    residual.add_argument("--window-days", type=int, default=84)
    residual.add_argument("--json", action="store_true")

    exposure = sub.add_parser("exposure", help="log or inspect high-intensity exposures")
    exposure_sub = exposure.add_subparsers(dest="action", required=True)
    exposure_log = exposure_sub.add_parser("log", help="record a non-test exposure")
    exposure_log.add_argument("--date", required=True)
    exposure_log.add_argument("--kind", choices=("max_attempt", "competition", "unplanned", "other"),
                              required=True)
    exposure_log.add_argument("--region", choices=("upper", "lower", "axial", "mixed", "unknown"),
                              required=True)
    exposure_log.add_argument("--exercise", default=None)
    exposure_log.add_argument("--intensity", choices=("near_max", "high", "moderate", "unknown"),
                              default="near_max")
    exposure_log.add_argument("--axial-cost", type=int, default=None)
    exposure_log.add_argument("--note", default=None)
    exposure_status = exposure_sub.add_parser("status", help="show the recovery guard")
    exposure_status.add_argument("--date", default=None)
    exposure_ratio = exposure_sub.add_parser(
        "ratio", help="rolling hard-set exposure ratio (descriptive)"
    )
    exposure_ratio.add_argument("--date", default=None)
    exposure_ratio.add_argument("--json", action="store_true")

    outcomes = sub.add_parser("outcomes", help="descriptive 4/8/12-week outcome review")
    outcomes.add_argument("--weeks", type=int, choices=(4, 8, 12), default=8)
    outcomes.add_argument("--date", default=None)
    outcomes.add_argument("--json", action="store_true")

    prospective = sub.add_parser("prospective", help="W5 read-only prospective review")
    prospective.add_argument("--weeks", type=int, choices=(4, 8, 12), default=8)
    prospective.add_argument("--date", default=None)
    prospective.add_argument("--json", action="store_true")

    observe = sub.add_parser(
        "observations", help="AFC-3 read-only longitudinal observations"
    )
    observe.add_argument("--date", default=None, help="as-of date (default today)")
    observe.add_argument("--weeks", type=int, default=None, help="window in weeks (default 8)")
    observe.add_argument("--json", action="store_true")

    regime = sub.add_parser("regime", help="read-only regime-change review")
    regime.add_argument("--weeks", type=int, choices=(8, 12), default=8)
    regime.add_argument("--date", default=None)
    regime.add_argument("--json", action="store_true")

    volume = sub.add_parser("volume", help="show weekly hard-set volume by movement pattern")
    volume.add_argument("--weeks", type=int, default=4)
    volume.add_argument("--date", default=None, help="as-of date (default: today)")
    volume.add_argument("--budget", action="store_true",
                         help="show the read-only weekly volume budget")

    continuity = sub.add_parser("continuity", help="show or configure return-to-training calibration")
    continuity.add_argument("--date", default=None, help="as-of date (default: today)")
    continuity.add_argument("--allow-relax-fixed", choices=("on", "off"), default=None,
                            help="allow calibrated bands to relax the fixed reduction")

    fatigue = sub.add_parser("fatigue", help="show the strength fitness-fatigue shadow model")
    fatigue.add_argument("--date", default=None, help="as-of date (default: today)")

    measure = sub.add_parser("measure", help="log or show periodic measurements")
    measure.add_argument("--metric", default=None,
                         help="e.g. vo2max, grip_strength_right_kg, sit_to_stand_5_s, "
                              "steps_per_day")
    measure.add_argument("--value", type=float, default=None)
    measure.add_argument("--date", default=None, help="YYYY-MM-DD (default: today)")
    measure.add_argument("--method", default=None,
                         help="protocol or device, e.g. 'step test' or 'hand dynamometer'")
    measure.add_argument("--note", default=None)
    measure.add_argument("--show", action="store_true", help="show the summary")

    ios = sub.add_parser("ios", help="pair, list or revoke iPhone devices")
    ios_sub = ios.add_subparsers(dest="ios_action", required=True)
    ios_pair = ios_sub.add_parser("pair", help="mint a one-use pairing code")
    ios_pair.add_argument("--label", default=None, help="device label (default: iPhone)")
    ios_pair.add_argument("--ttl", type=int, default=ios_credentials.DEFAULT_TTL_SECONDS,
                          help="code lifetime in seconds (60-3600; default 300)")
    ios_sub.add_parser("devices", help="list paired devices")
    ios_revoke = ios_sub.add_parser("revoke", help="revoke one device")
    ios_revoke.add_argument("device_id", help="device id shown by 'ios devices'")

    web = sub.add_parser("web", help="serve the web UI on the home network")
    web.add_argument("--host", default="0.0.0.0",
                     help="bind address (default 0.0.0.0; no authentication, home network only)")
    web.add_argument("--port", type=int, default=8000, help="port (default 8000)")
    web.add_argument("--open", action="store_true", help="open a browser")

    intelligence = sub.add_parser(
        "intelligence",
        help="run the read-only MCP server or manage its client tokens",
    )
    intelligence_sub = intelligence.add_subparsers(
        dest="intelligence_command", required=True
    )
    intelligence_serve = intelligence_sub.add_parser(
        "serve", help="run the read-only MCP server (Streamable HTTP)"
    )
    intelligence_serve.add_argument("--config", default=None, help="intelligence config path")
    intelligence_serve.add_argument("--tokens", default=None, help="client token file path")
    intelligence_serve.add_argument("--host", default=None, help="bind address override")
    intelligence_serve.add_argument("--port", type=int, default=None, help="bind port override")
    intelligence_narrate = intelligence_sub.add_parser(
        "narrate", help="explain one capability envelope with the configured model"
    )
    intelligence_narrate.add_argument("--capability", required=True, help="capability name")
    intelligence_narrate.add_argument(
        "--payload", default="{}", help="capability request JSON (default: {})"
    )
    intelligence_narrate.add_argument("--json", action="store_true", help="emit JSON")
    intelligence_narrate.add_argument(
        "--no-trace", action="store_true", help="do not write a run/run_event trace"
    )
    intelligence_knowledge = intelligence_sub.add_parser(
        "knowledge", help="build or inspect the local Explain knowledge index"
    )
    knowledge_sub = intelligence_knowledge.add_subparsers(
        dest="knowledge_command", required=True
    )
    knowledge_build = knowledge_sub.add_parser("build", help="incrementally build the index")
    knowledge_build.add_argument("--config", default=None, help="knowledge config path")
    knowledge_build.add_argument("--dry-run", action="store_true", help="list only, no write")
    knowledge_build.add_argument("--json", action="store_true")
    knowledge_list = knowledge_sub.add_parser("list", help="show included and excluded files")
    knowledge_list.add_argument("--config", default=None, help="knowledge config path")
    knowledge_list.add_argument("--json", action="store_true")
    knowledge_list.add_argument("--excluded", action="store_true", help="show exclusions too")
    knowledge_status = knowledge_sub.add_parser("status", help="show index counts and commits")
    knowledge_status.add_argument("--config", default=None, help="knowledge config path")
    knowledge_status.add_argument("--json", action="store_true")
    intelligence_token = intelligence_sub.add_parser(
        "token", help="create, list, rotate or revoke MCP client tokens"
    )
    token_sub = intelligence_token.add_subparsers(dest="token_command", required=True)
    token_create = token_sub.add_parser("create", help="create a client token (shown once)")
    token_create.add_argument("--label", required=True, help="human label for the client")
    token_create.add_argument("--tokens", default=None, help="client token file path")
    token_list = token_sub.add_parser("list", help="list clients and their status")
    token_list.add_argument("--tokens", default=None, help="client token file path")
    token_rotate = token_sub.add_parser(
        "rotate", help="replace a client token; the old token stops working"
    )
    token_rotate.add_argument("client_id")
    token_rotate.add_argument("--tokens", default=None, help="client token file path")
    token_revoke = token_sub.add_parser(
        "revoke", help="revoke a client; its token stops working"
    )
    token_revoke.add_argument("client_id")
    token_revoke.add_argument("--tokens", default=None, help="client token file path")

    block = sub.add_parser("block", help="declare or reset the block start (week 1)")
    block.add_argument("--date", required=True, help="YYYY-MM-DD")
    block.add_argument("--force", action="store_true",
                       help="reset even if the ramp is already running")

    brk = sub.add_parser(
        "break", help="record a break (holiday, deload or test week) that freezes the cycle"
    )
    brk.add_argument("--from", dest="starts_on", default=None, help="YYYY-MM-DD")
    brk.add_argument("--to", dest="ends_on", default=None, help="YYYY-MM-DD (inclusive)")
    brk.add_argument("--reason", choices=breaks_feature.REASONS, default=None)
    brk.add_argument("--note", default=None)
    brk.add_argument("--cancel", type=int, dest="cancel_id", default=None,
                     help="cancel a recorded break by id (appends, never edits)")
    brk.add_argument("--show", action="store_true", help="list recorded breaks")

    injury_cmd = sub.add_parser(
        "injury", help="list injury regions, their policy and the lifts each one loads"
    )
    injury_cmd.add_argument("--date", default=None, help="YYYY-MM-DD (default: today)")
    injury_cmd.add_argument("--region", default=None, help="one region")
    injury_cmd.add_argument("--show", action="store_true", help="list the linked exercise ids")

    deload_cmd = sub.add_parser(
        "deload", help="show deload state: scheduled, full reactive and per-region"
    )
    deload_cmd.add_argument("action", nargs="?", choices=("status",), default="status")
    deload_cmd.add_argument("--date", default=None, help="YYYY-MM-DD (default: today)")

    args = parser.parse_args(argv)
    handlers = {
        "import": _cmd_import,
        "run": _cmd_run,
        "programme": _cmd_programme,
        "state": _cmd_state,
        "settings": _cmd_settings,
        "resolver": _cmd_resolver,
        "e1rm": _cmd_e1rm,
        "test": _cmd_test,
        "symptom": _cmd_symptom,
        "injury": _cmd_injury,
        "deload": _cmd_deload,
        "measure": _cmd_measure,
        "volume": _cmd_volume,
        "continuity": _cmd_continuity,
        "fatigue": _cmd_fatigue,
        "select": _cmd_select,
        "exposure": _cmd_exposure,
        "residual": _cmd_residual,
        "shadow": _cmd_shadow,
        "outcomes": _cmd_outcomes,
        "prospective": _cmd_prospective,
        "observations": _cmd_observations,
        "regime": _cmd_regime,
        "validate": _cmd_validate,
        "workout": _cmd_workout,
        "summary": _cmd_summary,
        "performance": _cmd_performance,
        "exercise": _cmd_exercise,
        "block": _cmd_block,
        "break": _cmd_break,
        "readiness": _cmd_readiness,
        "ios": _cmd_ios,
        "web": _cmd_web,
        "intelligence": _cmd_intelligence,
        "analytics": _cmd_analytics,
    }
    try:
        return handlers[args.command](args)
    except UnknownSessionError as exc:
        print(f"session: {exc}")
        return 2


# --- commands --------------------------------------------------------------


def _cmd_import(args) -> int:
    store = db.Store(args.db)
    try:
        report = _import_export(store.connection)
    finally:
        store.close()
    _print_import(report)
    return 0


def _cmd_run(args) -> int:
    store = db.Store(args.db)
    try:
        conn = store.connection
        _ensure_imported(conn)

        # Readiness is required for a current/future workout: the score is part of the
        # prescription, not an optional afterthought. Historical dates stay reproducible.
        try:
            args.date = readiness_score.parse_date(args.date)
        except ValueError as exc:
            print(str(exc))
            return 2
        try:
            readiness_score.require_ready(conn, args.date)
        except readiness_score.ReadinessRequired as exc:
            print(str(exc))
            print("record it with 'strength-coach readiness set ...' (or the web form)")
            return 2

        # V0-SCOPE §4.6: re-running the same run must append no duplicate artifacts.
        existing = conn.execute(
            "SELECT prescription_id FROM prescription WHERE for_date = ? ORDER BY created_at DESC",
            (args.date,),
        ).fetchone()
        if existing is not None and not args.force:
            print(f"already prescribed for {args.date} "
                  f"(prescription {existing['prescription_id'][:8]}); use --force to regenerate")
            return 0

        sessions = queries.sessions(conn, end=args.date)
        if sessions.empty:
            print(f"no stored session on or before {args.date}")
            return 2
        session_id = str(sessions.iloc[-1]["session_id"])

        if args.minimum_include_main and not args.minimum_session:
            print("--minimum-include-main requires --minimum-session")
            return 2
        if args.selection_confirm and not args.apply_selection:
            print("--selection-confirm requires --apply-selection")
            return 2
        session_type = (
            schedule_mod.next_session_type(conn, args.date)
            if args.session_type == "auto" else args.session_type
        )
        # Resolve deload before building: the engine must apply it before minimum session and
        # final validation, not after validation.
        resolved = settings_profile.feature_settings(conn, args.date)
        reactive = deload_feature.reactive_decision(conn, args.date, config=resolved.deload)
        scheduled = deload_feature.scheduled_decision(conn, args.date, config=resolved.deload)
        deload_decision = None
        scheduled_suggestion = None
        if reactive is not None:
            # Reactive safety trigger: always applied, even when a scheduled suggestion
            # was also due.
            deload_decision = reactive
            print(f"deload applied: {reactive.reason}")
        elif scheduled is not None:
            confirmed = False
            if args.deload == "yes":
                confirmed = True
            elif args.deload == "ask" and sys.stdin.isatty():
                print(f"deload suggested: {scheduled.reason}")
                answer = input("Apply deload for this workout? [y/N] ").strip().lower()
                confirmed = answer in {"y", "yes"}
            if confirmed:
                deload_decision = scheduled
                print(f"deload applied: {scheduled.reason}")
            else:
                scheduled_suggestion = scheduled
                if args.deload == "ask" and not sys.stdin.isatty():
                    print("deload suggested; non-interactive run trains as planned "
                          "(use --deload yes to apply)")
        prescription = build_prescription(
            conn, for_date=args.date, session_type=session_type,
            apply_selection=args.apply_selection,
            selection_confirmed=args.selection_confirm,
            minimum_session=args.minimum_session,
            minimum_target_minutes=args.target_minutes,
            minimum_include_main=args.minimum_include_main,
            technique_throttle=args.technique_throttle,
            technique_throttle_pattern=args.throttle_pattern,
            deload_decision=deload_decision,
            drop_confirmed=args.drop_confirm,
        )
        if scheduled_suggestion is not None:
            prescription = deload_mod.suggest(prescription, scheduled_suggestion)

        with RunTrace.start(conn, input_hash=f"{session_id}:{args.date}",
                            window_end=args.date) as trace:
            approved_by = "deterministic"
            prescription_id = repositories.append_prescription(
                conn,
                prescription_id=_new_id(),
                run_id=trace.run_id,
                for_date=prescription.for_date,
                session_type=prescription.session_type,
                fallback_level=prescription.fallback_level,
                rule_document_version=prescription.rule_document_version,
                calibration_ids=list(prescription.calibration_ids),
                approved_by=approved_by,
                items=prescription.as_rows(),
                template_digest=(prescription.notes.get("resolver") or {}).get(
                    "template_digest"
                ),
                policy_digest=(prescription.notes.get("resolver") or {}).get(
                    "policy_digest"
                ),
                input_hash=(prescription.notes.get("resolver") or {}).get("input_hash"),
                generated_session=(prescription.notes.get("resolver") or {}).get(
                    "generated_session"
                ),
            )
            volume_budget_mod.record_exemptions(
                conn, prescription_id=prescription_id,
                effective_on=prescription.for_date,
                session_type=prescription.session_type,
                items=prescription.as_rows(),
            )
            settings_profile.snapshot_prescription(
                conn, prescription_id, prescription.for_date
            )
            prescription_provenance.record(conn, prescription_id, prescription)
            shadow_feature.record_prescription(conn, prescription_id, prescription)
            trace.event("artifact", {"prescription": prescription_id})
            if args.llm == "on":
                _narrate(conn, trace, prescription)

        _print_prescription(prescription)
        return 0
    finally:
        store.close()


def _cmd_resolver(args) -> int:
    if args.resolver_action == "validate":
        path = Path(args.file) if args.file else None
        try:
            body = path.read_text(encoding="utf-8") if path else sys.stdin.read()
            policy = resolver_policy.validate_text(body)
        except (OSError, ValueError) as exc:
            print(f"resolver policy invalid: {exc}")
            return 2
        print(f"resolver policy valid · digest {policy.digest}")
        return 0
    if args.resolver_action == "policy":
        if args.policy_action == "show":
            try:
                state = resolver_admin.policy_state()
            except ValueError as exc:
                print(f"resolver policy unavailable: {exc}")
                return 2
            if args.yaml:
                print(state["yaml"], end="")
            else:
                print(f"path {state['path']}")
                print(f"digest {state['digest']}")
                print(f"backups {len(state['backups'])}/{state['backup_keep']}")
            return 0
        if args.policy_action == "restore":
            try:
                state = resolver_admin.restore_latest()
            except ValueError as exc:
                print(f"resolver policy restore failed: {exc}")
                return 2
            source = state.get("restored_from") or {}
            print(f"restored resolver policy from {source.get('name', 'backup')} · digest {state['digest']}")
            if state.get("pre_restore_backup"):
                print(f"previous policy saved as {state['pre_restore_backup']['name']}")
            return 0
        try:
            body = (
                Path(args.file).read_text(encoding="utf-8")
                if args.file else sys.stdin.read()
            )
            state = resolver_admin.save_policy(body)
        except (OSError, ValueError) as exc:
            print(f"resolver policy save failed: {exc}")
            return 2
        print(f"saved resolver policy · digest {state['digest']}")
        return 0
    if args.resolver_action == "preview":
        store = db.Store(args.db)
        try:
            conn = store.connection
            try:
                for_date = readiness_score.parse_date(args.date)
            except ValueError as exc:
                if args.json:
                    print(json.dumps({"ok": False, "stage": "date", "message": str(exc)}))
                else:
                    print(f"resolver preview failed [date]: {exc}")
                return 2
            try:
                readiness_score.require_ready(
                    conn, for_date, allow_unknown=args.allow_unknown_readiness
                )
            except readiness_score.ReadinessRequired as exc:
                if args.json:
                    print(json.dumps({"ok": False, "stage": "readiness", "message": str(exc)}))
                else:
                    print(f"resolver preview failed [readiness]: {exc}")
                return 2
            session_type = (
                schedule_mod.next_session_type(conn, for_date)
                if args.session_type == "auto" else args.session_type
            )
            try:
                resolved = resolver.build_resolved(
                    conn,
                    for_date=for_date,
                    session_type=session_type,
                    inputs=EvaluationInputs(top_set_intent=args.top_set_intent),
                )
            except resolver.ResolverBuildError as exc:
                if args.json:
                    print(json.dumps({
                        "ok": False, "stage": exc.stage, "message": str(exc),
                        "beam": exc.beam_result.as_dict() if exc.beam_result else None,
                    }))
                else:
                    print(f"resolver preview failed [{exc.stage}]: {exc}")
                return 2
            prescription = resolved.prescription
            if args.json:
                payload = {
                    "assignment": dict(resolved.assignment),
                    "choices": [
                        {
                            "slot_id": slot.id,
                            "chosen": dict(resolved.assignment).get(slot.id),
                            "alternatives": [
                                item for item in resolved.pools.pools.get(slot.id, ())
                                if item != dict(resolved.assignment).get(slot.id)
                            ],
                            "suggestions": list(
                                resolved.pools.suggestions.get(slot.id, ())
                            ),
                        }
                        for slot in resolved.pools.template.slots
                    ],
                    "beam": resolved.beam.as_dict(),
                    "policy_digest": resolved.policy_digest,
                    "catalogue_digest": resolved.catalogue_digest,
                    "input_hash": resolved.input_hash,
                    "for_date": prescription.for_date,
                    "session_type": prescription.session_type,
                    "top_set": prescription.notes.get("top_set"),
                }
                print(json.dumps(payload, indent=2, default=str))
                return 0
            print(f"resolver preview {for_date} ({prescription.session_type})")
            for slot in resolved.pools.template.slots:
                chosen = dict(resolved.assignment).get(slot.id)
                alternatives = [
                    item for item in resolved.pools.pools.get(slot.id, ())
                    if item != chosen
                ]
                print(f"  {slot.id:<22} {chosen:<28} alternatives={alternatives}")
            print(f"policy {resolved.policy_digest[:12]} · input {resolved.input_hash[:12]}")
            return 0
        finally:
            store.close()
    print("unknown resolver action")
    return 2


def _cmd_settings(args) -> int:
    store = db.Store(args.db)
    try:
        conn = store.connection
        if args.settings_action == "modalities":
            day = args.date or datetime.date.today().isoformat()
            if args.action == "list":
                for module in modalities.state(conn, day)["modules"]:
                    state = "on" if module["enabled"] else "off"
                    print(f"{module['id']:<20} {state:<3} {module['class']:<18} "
                          f"deps={','.join(module['dependencies']) or '-'}")
                return 0
            if not args.module:
                print("modality id is required")
                return 2
            if args.action == "show":
                print(json.dumps(modalities.show(conn, args.module, day), indent=2, default=str))
                return 0
            enabled = None
            factors = {}
            for entry in args.values:
                if "=" not in entry:
                    print(f"expected key=value, got {entry!r}")
                    return 2
                key, raw = entry.split("=", 1)
                try:
                    value = json.loads(raw)
                except json.JSONDecodeError:
                    value = raw
                if key == "enabled":
                    enabled = str(value).lower() in ("on", "true", "1", "yes")
                else:
                    factors[key] = value
            result = modalities.update(
                conn, args.module, enabled=enabled, factors=factors,
                guard_confirmed=args.guard_confirm, reason=args.reason,
                effective_from=day,
            )
            print(f"{result['id']}: {'on' if result['enabled'] else 'off'} "
                  f"({result['enabled_source']})")
            return 0
        if args.settings_action != "profile":
            print("only 'settings profile' or 'settings modalities' is available")
            return 2
        date = args.date or datetime.date.today().isoformat()
        if args.action == "show":
            data = settings_profile.state(conn, date)
            print(f"settings profile effective {data['effective_from'] or 'config only'}"
                  f" (profile {data['profile_id'] if data['profile_id'] is not None else '—'})")
            print(f"overrides: {json.dumps(data['overrides'], sort_keys=True)}")
            print(f"budget: {json.dumps(data['budget'], sort_keys=True, default=str)}")
            print(f"versions: {len(data['history'])}")
            return 0
        set_values = {}
        for entry in args.values:
            if args.action == "set":
                if "=" not in entry:
                    print(f"expected KEY=VALUE, got {entry!r}")
                    return 2
                key, raw = entry.split("=", 1)
                try:
                    value = json.loads(raw)
                except json.JSONDecodeError:
                    value = raw
                set_values[key] = value
        data = settings_profile.save(
            conn,
            set_values=set_values if args.action == "set" else None,
            unset=args.values if args.action == "unset" else None,
            reset=args.action == "reset",
            effective_from=date,
            guard_confirmed=args.guard_confirm,
            reason=args.reason,
            resolver_enable_confirmed=args.resolver_enable_confirm,
        )
        print(f"settings profile {data['profile_id']} effective {data['effective_from']}; "
              f"{len(data['overrides'])} override(s)")
        return 0
    except ValueError as exc:
        print(str(exc))
        return 2
    finally:
        store.close()


def _cmd_state(args) -> int:
    store = db.Store(args.db)
    try:
        conn = store.connection
        if args.import_file and args.rate:
            print("use either --import or --rate, not both")
            return 2
        if args.retire is not None:
            try:
                tombstone = repositories.retire_athlete_constraint(
                    conn, args.retire, evidence=args.evidence
                )
            except ValueError as exc:
                print(f"cannot retire: {exc}")
                return 2
            print(f"retired constraint {args.retire} (tombstone {tombstone}); "
                  "its history is unchanged")
            _print_state(conn)
            return 0
        if (args.volume_budget is not None or args.main_lift_policy is not None
                or args.exposure_trim is not None):
            current = queries.athlete_profile(conn)
            if current is None:
                print("record an athlete profile first; run 'strength-coach state --import FILE'")
                return 2
            enabled = bool(current.get("volume_budget_enabled", 0))
            if args.volume_budget is not None:
                enabled = args.volume_budget == "on"
            policy = args.main_lift_policy or current.get("main_lift_policy", "preserve")
            exposure_trim = None
            if args.exposure_trim is not None:
                exposure_trim = args.exposure_trim == "on"
            repositories.append_athlete_profile(
                conn,
                effective_from=datetime.date.today().isoformat(),
                competition_date=current["competition_date"],
                sessions_per_week_target=current["sessions_per_week_target"],
                max_session_minutes=current["max_session_minutes"],
                block_start_date=current["block_start_date"],
                volume_budget_enabled=enabled,
                main_lift_policy=policy,
                exposure_trim_enabled=exposure_trim,
            )
            trim_state = (
                "on" if exposure_trim else "off" if exposure_trim is False
                else "on" if current.get("exposure_trim_enabled") else "off"
            )
            print(f"profile updated: volume_budget={'on' if enabled else 'off'}, "
                  f"main_lift_policy={policy}, exposure_trim={trim_state}")
        if args.rate:
            repositories.append_exercise_suitability(
                conn,
                exercise_id=args.rate,
                rated_on=datetime.date.today().isoformat(),
                can_do=args.can_do == "yes",
                will_do=args.will_do == "yes",
                feels_bad=args.feels_bad == "yes",
                note=args.note,
            )
            print(f"rated {args.rate}: can_do={args.can_do}, will_do={args.will_do}, "
                  f"feels_bad={args.feels_bad}")
        if args.import_file and (code := _import_state(
            conn, Path(args.import_file), force=args.force
        )):
            return code
        _print_state(conn)
        return 0
    finally:
        store.close()


def _record_readiness(conn, on_date: str, values: dict[str, float],
                      note: str | None = None) -> int:
    return readiness_feature.record_manual(conn, on_date, values, note=note)


def _print_registry_error(exc) -> None:
    print(f"readiness registry: {exc}")
    for field, reason in sorted(exc.fields.items()):
        print(f"  {field}: {reason}")


def _registry_payload(args) -> str | None:
    if args.file and args.payload:
        print("readiness registry: pass either --file or --payload, not both")
        return None
    if args.file:
        try:
            return Path(args.file).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"readiness registry: cannot read {args.file}: {exc}")
            return None
    return args.payload


def _cmd_readiness_registry(conn, args) -> int:
    action = args.registry_action
    if not action:
        print("readiness registry: choose list, show, set, history or preview")
        return 2
    day = args.date or datetime.date.today().isoformat()
    try:
        datetime.date.fromisoformat(day)
    except ValueError:
        print("readiness registry: --date must be YYYY-MM-DD")
        return 2

    if action in ("list", "history"):
        versions = readiness_registry_feature.history(conn)
        if action == "history":
            versions = list(reversed(versions))
        if args.json:
            print(json.dumps({"versions": versions}, default=str))
            return 0
        print(f"readiness registry: {len(versions)} version(s)")
        for item in versions:
            print(
                f"  {item['registry_id']:>3}  {item['effective_from']}  "
                f"schema={item['schema_version']}  metrics={item['metrics']}  "
                f"min_core={item['min_core_fields']}  digest={item['digest']}"
                f"  {item['note'] or ''}"
            )
        return 0

    if action == "define":
        missing = [
            name for name in ("key", "label", "role", "weight")
            if getattr(args, name) in (None, "")
        ]
        if missing:
            print("readiness registry: --" + ", --".join(missing) + " required for define")
            return 2
        try:
            registry = readiness_registry_feature.define_metric(
                conn,
                key=args.key,
                label=args.label,
                role=args.role,
                weight=args.weight,
                scale_min=args.scale_min,
                scale_max=args.scale_max,
                higher_is_better=not args.lower_is_better,
                unit=args.unit,
                baseline_days=args.baseline_days,
                min_readings=args.min_readings,
                slope=args.slope,
                counts_as_core=args.counts_as_core,
                required=args.required,
                order=args.order,
                note=args.note,
            )
        except readiness_registry_feature.RegistryError as exc:
            _print_registry_error(exc)
            return 2
        if args.json:
            print(json.dumps(registry.as_dict(), default=str))
            return 0
        print(
            f"readiness registry version {registry.registry_id} effective "
            f"{registry.effective_from} (added metric {args.key})"
        )
        return 0

    if action == "rollback":
        if args.registry_version is None:
            print("readiness registry: --version is required for rollback")
            return 2
        rows = queries.readiness_registry_history(conn)
        target = next(
            (row for row in rows if int(row["registry_id"]) == int(args.registry_version)),
            None,
        )
        if target is None:
            print(f"readiness registry: version {args.registry_version} not found")
            return 2
        try:
            registry = readiness_registry_feature.save(
                conn, target["payload_json"],
                note=args.note or f"rollback to version {args.registry_version}",
            )
        except readiness_registry_feature.RegistryError as exc:
            _print_registry_error(exc)
            return 2
        if args.json:
            print(json.dumps(registry.as_dict(), default=str))
            return 0
        print(
            f"readiness registry version {registry.registry_id} effective "
            f"{registry.effective_from} (rollback to {args.registry_version})"
        )
        return 0

    if action == "show":
        registry = readiness_registry_feature.load(conn, day)
        if registry is None:
            print(f"readiness registry: no version effective on {day}")
            return 2
        if args.json:
            print(json.dumps(registry.as_dict(), default=str))
            return 0
        print(
            f"registry {registry.registry_id} effective {registry.effective_from} "
            f"(schema {registry.schema_version}) for {day}"
        )
        print(
            f"min_core_fields={registry.min_core_fields} "
            f"require_any_of={', '.join(registry.require_any_of)} "
            f"wearable_weight={registry.wearable_weight:g}"
        )
        print("  key          role    on   weight  baseline  readings  slope  order")
        for metric in registry.metrics:
            readings = "-" if metric.min_readings is None else str(metric.min_readings)
            slope = "-" if metric.slope is None else f"{metric.slope:g}"
            print(
                f"  {metric.key:<12} {metric.role:<7} "
                f"{'yes' if metric.enabled else 'no':<4} {metric.weight:>6.2f}  "
                f"{metric.baseline_days:>8}  {readings:>8}  {slope:>5}  {metric.order:>5}"
            )
        return 0

    payload = _registry_payload(args)
    if payload is None:
        if not (args.file or args.payload):
            print("readiness registry: --file or --payload is required")
        return 2

    if action == "preview":
        try:
            result = readiness_registry_feature.preview(conn, payload, on_date=day)
        except readiness_registry_feature.RegistryError as exc:
            _print_registry_error(exc)
            return 2
        if args.json:
            print(json.dumps(result, default=str))
            return 0
        print(f"readiness registry preview for {day}: valid")
        changes = result["changes"]
        print("  no changes" if not changes else "\n".join(f"  {line}" for line in changes))
        return 0

    try:
        registry = readiness_registry_feature.save(
            conn, payload, effective_from=args.date, note=args.note,
        )
    except readiness_registry_feature.RegistryError as exc:
        _print_registry_error(exc)
        return 2
    if args.json:
        print(json.dumps(registry.as_dict(), default=str))
        return 0
    print(
        f"readiness registry version {registry.registry_id} effective {registry.effective_from}"
    )
    return 0


def _cmd_readiness(args) -> int:
    store = db.Store(args.db)
    try:
        conn = store.connection
        if args.action == "registry":
            return _cmd_readiness_registry(conn, args)
        if args.action == "calibrate":
            from strength_coach.features import readiness_calibration

            print(readiness_calibration.report(conn))
            return 0
        if args.action == "shadow":
            print(readiness_baseline.report(conn, end=args.date))
            return 0
        args.date = args.date or datetime.date.today().isoformat()
        if args.action == "feedback":
            report = readiness_feedback.report(conn, weeks=args.weeks, on_date=args.date)
            window = report["window"]
            print(f"readiness feedback: {window['from']} to {window['to']} "
                  f"({window['weeks']} weeks)")
            print(f"events: {report['aggregate']['n_events']}")
            for event in report["events"]:
                print(f"  {event['applied_on']} -> {event['next_session_on'] or 'no next session'}"
                      f"  e1RM {event['e1rm_before']} -> {event['e1rm_after']}"
                      f"  sRPE {event['next'].get('srpe')}"
                      f"  RIR {event['next'].get('rir_adherence')}"
                      f"  flare {event['symptom_flare_7d']}")
            print(f"aggregate: {report['aggregate']}")
            for warning in report["warnings"]:
                print(f"  ! {warning}")
            print(report["note"])
            return 0
        if args.action == "preset":
            if not args.name:
                print("readiness preset: --name is required")
                return 2
            try:
                readiness_feature.record_preset(conn, args.date, args.name, note=args.note)
            except ValueError as exc:
                print(f"readiness preset: {exc}")
                return 2
            print(f"readiness preset {args.name} recorded on {args.date}")
            _print_readiness_score(readiness_score.compute(conn, args.date))
            return 0
        if args.action == "context":
            flags = [flag.strip() for flag in (args.flags or "").split(",") if flag.strip()]
            if flags:
                try:
                    readiness_feature.record_context(conn, args.date, flags, note=args.note)
                except ValueError as exc:
                    print(f"readiness context: {exc}")
                    return 2
                print(f"readiness context recorded on {args.date}: {', '.join(flags)}")
            else:
                current = queries.readiness_context(conn, args.date)
                print(f"readiness context {args.date}: {', '.join(current) or 'none'}")
            _print_readiness_score(readiness_score.compute(conn, args.date))
            return 0
        args.date = args.date or datetime.date.today().isoformat()
        if args.action == "override":
            if args.value is None:
                print("readiness override: --value is required (0.00-1.00)")
                return 2
            if not args.reason:
                print("readiness override: --reason is required")
                return 2
            try:
                repositories.append_readiness_override(
                    conn, effective_on=args.date,
                    value=args.value, reason=args.reason,
                )
            except ValueError as exc:
                print(f"readiness override: {exc}")
                return 2
            print(f"readiness override = {args.value:.2f} on {args.date}")
            _print_readiness_score(readiness_score.compute(conn, args.date))
            return 0

        values = {
            field: getattr(args, attr)
            for field, attr in READINESS_CLI_FIELDS.items()
            if getattr(args, attr) is not None
        }
        try:
            _record_readiness(conn, args.date, values, note=args.note)
        except ValueError as exc:
            print(f"readiness: {exc}")
            return 2
        data = queries.readiness_day(conn, args.date)
        print(f"readiness {args.date}: recorded {len(values)} manual field(s)")
        if data:
            for field in (*readiness_utils.INPUT_SCORE_FIELDS, *readiness_utils.MEASURE_FIELDS):
                if data.get(field) is None:
                    continue
                source = (data.get("sources") or {}).get(field, "import")
                print(f"  {readiness_utils.FIELD_LABELS[field]:<20}"
                      f"{data[field]:>6g}  ({source})")
        print("manual values win per field; imported values fill the rest")
        _print_readiness_score(readiness_score.compute(conn, args.date))
        return 0
    finally:
        store.close()


def _print_readiness_score(assessment) -> None:
    print(f"\nreadiness score: {assessment.status}")
    if assessment.score is not None:
        print(f"  global {assessment.score:.2f} — {assessment.basis}")
    for component in assessment.components:
        print(f"  {component.field:<12} {component.value:g} -> {component.normalised:.2f}")
    if assessment.override is not None:
        print(
            f"  override {assessment.override['value']:.2f} "
            f"({assessment.override['reason']})"
        )


def _cmd_programme(args) -> int:
    if not 1 <= args.weeks <= 26:
        print(f"programme: --weeks must be between 1 and 26, got {args.weeks}")
        return 2
    store = db.Store(args.db)
    try:
        conn = store.connection
        _ensure_imported(conn)
        start = args.start
        if args.remaining:
            start = datetime.date.today().isoformat()
        elif start is None:
            profile = queries.athlete_profile(conn)
            start = (profile or {}).get("block_start_date") or datetime.date.today().isoformat()
        if args.selection_confirm and not args.apply_selection:
            print("--selection-confirm requires --apply-selection")
            return 2
        entries = programme_feature.build_programme(
            conn, start=start, weeks=args.weeks,
            per_week=args.sessions_per_week,
            start_session_type=args.start_session_type,
            apply_selection=args.apply_selection,
            selection_confirmed=args.selection_confirm,
        )
        print(f"programme: {args.weeks} week(s) from {start}; forecast only, "
              "recomputed on the day")
        if args.apply_selection:
            print("selection: applied; A automatic, B requires confirmation, C never")
        print(f"{'date':<12}{'type':<14}{'status':<10}loads")
        for entry in entries:
            p = entry.prescription
            loads = ", ".join(
                f"{item.exercise_id}={item.load_kg:g}"
                for item in p.items if item.load_kg is not None
            ) or "no loads"
            status = "forecast" if p.executable else "not executable"
            if entry.deload_applied:
                status = "deload"
            elif entry.deload_suggestion:
                status = "suggested deload"
            print(f"{entry.on_date:<12}{session_identity.label(entry.session_type):<14}{status:<10}{loads}")
            if entry.deload_reason:
                print(f"  reactive deload: {entry.deload_reason}")
            if entry.deload_suggestion:
                print(f"  scheduled deload suggested: {entry.deload_suggestion}")
            if p.warnings:
                print(f"  warnings: {len(p.warnings)} (the day's run will show them)")
        return 0
    finally:
        store.close()


def _cmd_ios(args) -> int:
    store = db.Store(args.db)
    try:
        conn = store.connection
        if args.ios_action == "pair":
            try:
                # The code row has no label column (contract §4), so --label is validated
                # and echoed as a reminder; the app sends the label it stores at pairing.
                label = ios_credentials.normalize_label(args.label)
                minted = ios_devices.mint_pairing_code(
                    conn, ttl_seconds=args.ttl,
                )
            except ValueError as exc:
                print(str(exc))
                return 2
            code = minted["code"]
            # Grouped for reading; the HTTP exchange strips the space. The plaintext code is
            # shown once and only its hash is stored.
            print(f"pairing code: {code[:4]} {code[4:]}")
            print(f"expires at:   {minted['expires_at']} ({minted['ttl_seconds']}s)")
            print(f"device label: {label} (enter it in the app if it differs)")
            print("enter the code in the iPhone app; it works once")
            return 0
        if args.ios_action == "devices":
            rows = ios_devices.list_devices(conn)
            if not rows:
                print("no paired devices")
                return 0
            print(f"{'device_id':32}  {'label':20}  created_at  last_seen_at  revoked_at")
            for row in rows:
                print(
                    f"{row['device_id']:32}  {row['label']:20}  "
                    f"{row['created_at']}  {row['last_seen_at'] or '-'}  "
                    f"{row['revoked_at'] or '-'}"
                )
            return 0
        if args.ios_action == "revoke":
            result = ios_devices.revoke_device(conn, args.device_id)
            if result is None:
                print(f"unknown device: {args.device_id}")
                return 2
            if result["already_revoked"]:
                print(f"already revoked: {result['device_id']} ({result['revoked_at']})")
            else:
                print(f"revoked: {result['device_id']} ({result['revoked_at']})")
            revoked_watches = result.get("revoked_watch_ids") or []
            if revoked_watches:
                print("revoked watches: " + ", ".join(revoked_watches))
            return 0
        print("unknown ios action")
        return 2
    finally:
        store.close()


def _cmd_intelligence_knowledge(args) -> int:
    """Build or inspect the local knowledge index; no server or model call."""
    import json as json_mod

    from strength_coach.intelligence.knowledge.allowlist import (
        KnowledgeConfigError,
        load_config,
    )
    from strength_coach.intelligence.knowledge.index import (
        build,
        list_candidates,
        status,
    )

    try:
        config = load_config(args.config)
    except (KnowledgeConfigError, ValueError) as exc:
        print(f"knowledge config: {exc}")
        return 2
    if args.knowledge_command == "build":
        try:
            result = build(config, dry_run=args.dry_run)
        except Exception as exc:
            print(f"knowledge index: {exc}")
            return 2
        if args.json:
            print(json_mod.dumps(result.__dict__, default=str, sort_keys=True))
        else:
            print(f"index: {result.index_path}")
            print(f"included: {result.included_files} files, {result.chunks} chunks")
            print(f"skipped: {result.skipped}; removed: {result.removed}; "
                  f"secret-skipped: {result.secret_skipped}; unreadable: {result.unreadable}; "
                  f"excluded: {result.excluded}")
        return 0
    if args.knowledge_command == "list":
        listing = list_candidates(config)
        if args.json:
            print(json_mod.dumps(listing, sort_keys=True))
            return 0
        for item in listing["included"]:
            print(f"include {item['source']}:{item['path']}")
        if args.excluded:
            for item in listing["excluded"]:
                print(f"exclude {item['source']}:{item['path']} ({item['reason']})")
        return 0
    result = status(config.index_path)
    if args.json:
        print(json_mod.dumps(result, default=str, sort_keys=True))
        return 0
    if not result.get("exists"):
        print(f"index: {config.index_path} (missing)")
        return 1
    print(f"index: {result['index_path']}")
    print(f"files: {result['files']}; chunks: {result['chunks']}")
    meta = result.get("meta") or {}
    for key in sorted(meta):
        print(f"{key}: {meta[key]}")
    return 0


def _cmd_intelligence(args) -> int:
    """Run the read-only MCP server or manage its client tokens.

    Tokens are per MCP client and live only as SHA-256 digests in the git-ignored
    config/intelligence.local.yaml. create and rotate print the plaintext token exactly once.
    """
    from strength_coach.intelligence.config import local_config_path
    from strength_coach.intelligence.tokens import TokenStore, TokenStoreError

    if args.intelligence_command == "serve":
        from strength_coach.intelligence.mcp.run import serve

        return serve(
            config_path=args.config,
            db_path=args.db,
            tokens_path=args.tokens,
            host=args.host,
            port=args.port,
        )

    if args.intelligence_command == "narrate":
        return _cmd_intelligence_narrate(args)

    if args.intelligence_command == "knowledge":
        return _cmd_intelligence_knowledge(args)

    path = Path(args.tokens) if args.tokens else local_config_path()
    try:
        store = TokenStore.load(path)
        if args.token_command == "create":
            client, token = store.create(args.label)
            print(f"client {client.client_id} ({client.label}) created")
            print(f"token: {token}")
            print("store it now: it is not recoverable and is never written to disk")
            return 0
        if args.token_command == "list":
            clients = store.clients
            if not clients:
                print(f"no MCP clients in {path}")
                return 0
            print(f"{'client_id':<16}{'status':<10}{'created':<22}{'label'}")
            for client in clients:
                status = "active" if client.active else "revoked"
                print(f"{client.client_id:<16}{status:<10}{client.created_at:<22}{client.label}")
            return 0
        if args.token_command == "rotate":
            client, token = store.rotate(args.client_id)
            print(f"client {client.client_id} rotated; the previous token is now invalid")
            print(f"token: {token}")
            print("store it now: it is not recoverable and is never written to disk")
            return 0
        if args.token_command == "revoke":
            client = store.revoke(args.client_id)
            print(f"client {client.client_id} revoked")
            return 0
    except TokenStoreError as exc:
        print(f"intelligence token: {exc}")
        return 2
    print("unknown intelligence token command")
    return 2


def _cmd_intelligence_narrate(args) -> int:
    """Run one read-only capability and explain its envelope.

    The deterministic envelope is the artifact; the model only writes prose. Trace rows are
    append-only and are skipped with --no-trace.
    """
    import hashlib

    from strength_coach.agents.client import LLMError, LLMUnavailable
    from strength_coach.agents.config import build_client
    from strength_coach.intelligence.auth import INTERNAL_PRINCIPAL
    from strength_coach.intelligence.config import load_config
    from strength_coach.intelligence.errors import IntelligenceError
    from strength_coach.intelligence.model import (
        NarrativeBudgetError,
        NarrativeValidationError,
        ensure_daily_budget,
        narrate_envelope,
        narrative_facts,
    )
    from strength_coach.intelligence.registry import CAPABILITIES
    from strength_coach.intelligence.service import IntelligenceService
    from strength_coach.store import db
    from strength_coach.trace.run import RunTrace

    try:
        payload = json.loads(args.payload)
    except json.JSONDecodeError as exc:
        print(f"narrate: --payload is not JSON: {exc}")
        return 2
    if not isinstance(payload, dict):
        print("narrate: --payload must be a JSON object")
        return 2
    try:
        spec = CAPABILITIES.get(args.capability)
    except IntelligenceError:
        spec = None
    if spec is not None and not spec.narratable:
        print(f"narrate: {args.capability} is not available on the narrate path")
        return 2

    from strength_coach.agents.config import load_settings

    settings = load_settings()
    client = build_client(settings)
    if not client.available:
        print("narrate: no model is configured (set config/llm.local.toml)")
        return 2

    store = db.Store(args.db)
    trace = None
    try:
        service = IntelligenceService(store.connection, config=load_config())
        result = service.execute(INTERNAL_PRINCIPAL, args.capability, payload)
        if not result.ok:
            error = result.error
            print(f"narrate: {error.code}: {error.message}")
            return 2
        envelope = result.envelope
        ensure_daily_budget(store.connection, settings.daily_tokens)
        if not args.no_trace:
            trace = RunTrace.start(
                store.connection,
                input_hash=hashlib.sha256(
                    json.dumps([args.capability, payload], sort_keys=True).encode("utf-8")
                ).hexdigest(),
                llm_model=client.model,
            )
            trace.event(
                "input", {"capability": args.capability, "payload": payload}
            )
        narrative = narrate_envelope(client, envelope, trace)
        if trace is not None:
            trace.finish(status="ok")
            store.connection.commit()
        if args.json:
            print(
                json.dumps(
                    {
                        "headline": narrative.headline,
                        "observations": list(narrative.observations),
                        "limitations": list(narrative.limitations),
                        "warnings": list(narrative.warnings),
                        "raw": narrative_facts(envelope),
                        "tokens": narrative.tokens,
                    },
                    indent=2,
                )
            )
        else:
            print(narrative.headline)
            for observation in narrative.observations:
                print(f"- {observation}")
            for limitation in narrative.limitations:
                print(f"limitation: {limitation}")
        return 0
    except (LLMUnavailable, LLMError, NarrativeBudgetError, NarrativeValidationError) as exc:
        if trace is not None:
            trace.finish(status="llm_failed")
            store.connection.commit()
        print(f"narrate: {exc}")
        return 1
    finally:
        store.close()


def _cmd_analytics(args) -> int:
    store = db.Store(args.db)
    try:
        state = derived_core.build(store.connection, batch_size=args.batch_size)
    finally:
        store.close()
    print(json.dumps(state, indent=2, default=str))
    return 0 if state.get("ready") else 1


def _cmd_web(args) -> int:
    from strength_coach.web.server import serve

    try:
        serve(args.db, host=args.host, port=args.port, open_browser=args.open)
    except OSError as exc:
        print(f"web: could not start on {args.host}:{args.port}: {exc}")
        return 2
    return 0


def _cmd_e1rm(args) -> int:
    store = db.Store(args.db)
    try:
        conn = store.connection
        if args.action == "list":
            _print_e1rm(conn)
            return 0
        if args.action == "withdraw":
            effective_from = args.effective_from or datetime.date.today().isoformat()
            try:
                datetime.date.fromisoformat(effective_from)
            except ValueError:
                print("--from must be YYYY-MM-DD")
                return 2
            repositories.append_e1rm_withdrawal(
                conn,
                exercise_id=args.exercise,
                effective_from=effective_from,
                reason=args.reason,
            )
            print(
                f"e1RM override withdrawn: {args.exercise} from {effective_from}"
            )
            return 0
        if args.action == "calibrate":
            report = e1rm_calibration_feature.build(conn, window_days=args.window_days)
            _print_e1rm_calibration(report)
            return 0
        if args.action == "tests-needed":
            coverage = e1rm_calibration_feature.coverage(
                conn, window_days=args.window_days
            )
            _print_e1rm_tests_needed(coverage, window_days=args.window_days)
            return 0
        if args.kg <= 0:
            print("e1RM must be positive")
            return 2
        effective_from = args.effective_from or datetime.date.today().isoformat()
        repositories.append_e1rm_override(
            conn,
            exercise_id=args.exercise,
            e1rm_kg=args.kg,
            effective_from=effective_from,
            expires_on=args.expires_on,
            reason=args.reason,
        )
        until = f" until {args.expires_on}" if args.expires_on else ""
        print(f"e1RM override: {args.exercise} = {args.kg:g} kg from {effective_from}{until}")
        print("the next prescription uses it and cites it as e1rm_override:<id>")
        return 0
    finally:
        store.close()


def _print_e1rm(conn) -> None:
    rows = e1rm_override_ledger_feature.build(conn)
    if not rows:
        print("no e1RM overrides; prescriptions use the computed estimate")
        return
    print(
        f"{'exercise':<24}{'e1RM kg':>9}{'from':>13}{'until':>13}"
        f"  {'kind':<10}  {'status':<10} reason"
    )
    for row in rows:
        kg = "-" if row.e1rm_kg is None else f"{row.e1rm_kg:g}"
        print(
            f"{row.exercise_id:<24}{kg:>9}{row.effective_from:>13}"
            f"{row.expires_on or '-':>13}  {row.kind:<10}  {row.status:<10}"
            f" {row.reason or ''}"
        )


def _print_e1rm_calibration(report) -> None:
    if not report:
        print("no measured tests with a prior estimate; run `test` first, then calibrate")
        return
    print(f"{'exercise':<24}{'formula raw>eff':>20}{'override raw>eff':>20}"
          f"{'used':>9}{'n':>3}{'median':>8}{'95% CI':>15}  status")
    for row in report:
        formula = "-" if row.formula_raw is None else (
            f"{row.formula_raw:.1f}" if row.formula_effective is None
            else f"{row.formula_raw:.1f}>{row.formula_effective:.1f}"
        )
        override = "-" if row.override_raw is None else (
            f"{row.override_raw:.1f}>{row.override_effective:.1f}"
            if row.override_effective is not None else f"{row.override_raw:.1f}"
        )
        used = "-" if row.active_source is None else row.active_source
        ratio = "-" if row.median_ratio is None else f"{row.median_ratio:.3f}"
        ci = "-" if row.ci_low is None else f"{row.ci_low:.3f}-{row.ci_high:.3f}"
        print(f"{row.exercise_id:<24}{formula:>20}{override:>20}{used:>9}{row.n:>3}"
              f"{ratio:>8}{ci:>15}  {row.status}")
        for point in row.points:
            print(f"    {point.measured_on}  measured {point.measured_kg:g} kg"
                  f"  formula {point.predicted_kg:g} kg  ({point.ratio:.3f})")
    print("\nbounded correction: applied only when the 95% CI excludes 1.0 and the median "
          "bias is within ±10%; measured tests still override the formula.")


def _print_e1rm_tests_needed(rows, *, window_days: int) -> None:
    """P1 coverage: the gate is data, not code, so show how much data is still missing."""
    if not rows:
        print("no lifts to report")
        return
    print("measured-test coverage for MOD-E1RM-001")
    print("gate: 3 counted tests, a 95% CI that excludes 1.0, and a median bias within ±10%")
    print()
    print(f"{'':2}{'lift':<26}{'counted':>8}{'need':>6}  gate")
    for row in rows:
        marker = "*" if row.is_main_lift else " "
        print(f"{marker} {row.exercise_id:<26}{row.counted:>8}{row.needed:>6}  {row.status}")
        print(f"    {row.next_action}")
        if row.note:
            print(f"    {row.note}")
    print(f"\n* = main lift. A test counts only when a formula estimate exists in the prior "
          f"{window_days} days; record one with `strength-coach test`.")


def _cmd_test(args) -> int:
    """Record a strength test as a measured e1RM override.

    A test is an assessment, not a training set: it is deliberately not written into
    clean_sets, so it cannot count as volume or trip the RIR rule (a maximal test is RIR 0 by
    definition). The e1RM override is the durable record, and the prescription cites it.
    """
    store = db.Store(args.db)
    try:
        conn = store.connection
        if args.status:
            from strength_coach.features import test_cadence
            report = test_cadence.status(
                conn, args.date or datetime.date.today().isoformat()
            )
            print("strength-test cadence")
            print(f"  due         {'yes' if report['due'] else 'no'}")
            print(f"  next        {report['next_scheme']} by {report['next_due']}")
            print(f"  last test   {report['last_test'] or 'none'}")
            print(f"  basis       {report['reason']}")
            guard = exposure_feature.status(conn, args.date or datetime.date.today().isoformat())
            print(f"  exposure    {guard.status} ({guard.reason})")
            if guard.next_maximal_on:
                print(f"  next max    {guard.next_maximal_on}")
            return 0
        if not args.exercise or args.kg is None or args.reps is None:
            print("--exercise, --kg and --reps are required unless --status is used")
            return 2
        if args.kg <= 0:
            print("test load must be positive")
            return 2
        if not 1 <= args.reps <= 10:
            print("reps must be between 1 and 10")
            return 2
        if args.reps == 1 and not args.max:
            print("a single-rep test is a true 1RM: re-run with --max to declare it")
            return 2

        on_date = args.date or datetime.date.today().isoformat()
        guard = exposure_feature.status(conn, on_date)
        if guard.status == "blocked":
            print(f"test blocked: {guard.reason}")
            print(f"next maximal exposure allowed on {guard.next_maximal_on}")
            return 2
        computed = e1rm_mod.epley_rir_adjusted(args.kg, args.reps, 0)
        value = float(args.e1rm) if args.e1rm is not None else computed
        if value <= 0:
            print("e1RM must be positive")
            return 2

        thresholds = prescribe_config.Thresholds.load()
        previous = queries.last_measured_override(conn, args.exercise)
        days_since = None
        if previous is not None:
            try:
                days_since = (
                    datetime.date.fromisoformat(on_date)
                    - datetime.date.fromisoformat(previous["effective_from"])
                ).days
            except ValueError:
                days_since = None

        if (
            args.reps == 1
            and days_since is not None
            and days_since < thresholds.test_max_single_min_interval_days
            and not args.force
        ):
            print(
                f"a 1RM test for {args.exercise} was recorded {days_since} days ago; "
                f"the minimum interval is {thresholds.test_max_single_min_interval_days} "
                "days (use --force to override)"
            )
            return 2

        label = "1RM" if args.reps == 1 else f"{args.reps}RM"
        print(f"{label} test: {args.kg:g} kg x {args.reps} -> e1RM {computed:.1f} kg")
        if args.e1rm is not None:
            print(f"using the supplied e1RM instead: {value:.1f} kg")
            if computed > 0 and abs(value - computed) / computed > 0.15:
                print("note: that differs from the formula estimate by more than 15%")
        if days_since is not None and days_since < thresholds.test_min_interval_days:
            print(
                f"note: {args.exercise} was tested {days_since} days ago; testing more often "
                f"than every {thresholds.test_min_interval_days} days is a stimulus, not a "
                "measurement"
            )

        if not args.yes:
            answer = input("record this as the measured e1RM? [y/N] ").strip().lower()
            if answer not in ("y", "yes"):
                print("not recorded")
                return 1

        reason = args.reason or f"{label} test: {args.kg:g} kg x {args.reps}"
        override_id = repositories.append_e1rm_override(
            conn,
            exercise_id=args.exercise,
            e1rm_kg=value,
            effective_from=on_date,
            reason=reason,
            source="measured",
        )
        exposure_id = exposure_feature.register_test(
            conn,
            override_id=override_id,
            exercise_id=args.exercise,
            performed_on=on_date,
            test_type=exposure_feature.test_type_for_reps(args.reps),
            note=reason,
        )
        print(f"recorded e1rm_override:{override_id}: {args.exercise} = {value:g} kg "
              f"from {on_date}")
        print(f"high-intensity exposure: {exposure_id} (test, no volume)")
        print("the next prescription uses it and cites the override")
        return 0
    finally:
        store.close()


def _cmd_symptom(args) -> int:
    store = db.Store(args.db)
    try:
        conn = store.connection
        config = injury_signal_mod.InjuryConfig.load()
        requested = str(args.region).strip().lower() if args.region else None
        if requested is not None and requested not in config.regions:
            known = ", ".join(sorted(config.regions)) or "none configured"
            raise SystemExit(
                f"unknown injury region {requested!r}; configured regions: {known} "
                f"(add one in config/injuries.v1.yaml)"
            )
        if args.show or args.level is None:
            # Showing is a survey: with no --region, list every region's readings.
            _print_symptoms(conn, region=requested)
            return 0

        # Logging keeps the original low_back default so the one-number habit still works.
        region = requested or "low_back"

        on_date = args.date or datetime.date.today().isoformat()
        settled = {"yes": True, "no": False, "unknown": None}.get(args.settled)
        try:
            repositories.append_symptom(
                conn,
                logged_on=on_date,
                timing=args.timing,
                region=region,
                level=args.level,
                settled_within_48h=settled,
                note=args.note,
                attributed_session_id=args.session,
                attributed_exercise_id=args.exercise,
                onset_on=args.onset,
                attribution_confidence=args.confidence,
                side=args.side,
                characters=args.characters or (),
            )
        except symptom_attribution.AttributionError as exc:
            print(f"{exc.field}: {exc}")
            return 2
        except ValueError as exc:
            # Vocabulary errors (unknown character or side) are input problems, not crashes.
            print(f"{exc}")
            return 2
        detail = ""
        if args.characters:
            detail += " · characters: " + ", ".join(args.characters)
        if args.side:
            detail += f" · side {args.side}"
        print(f"logged {region} symptom {args.level}/3 on {on_date} ({args.timing}){detail}")
        if args.session:
            print(f"attributed to session {args.session} · onset {args.onset} · "
                  f"confidence {args.confidence}")
        if args.level >= 2:
            if region == "low_back":
                print("that is a flare: MOD-BACK-001 will apply to the next prescription")
            else:
                print(f"that is a flare: the {region} signal will show it as active")
        elif args.level == 1:
            if settled is True:
                print("level 1 that settled within 48 h is not a flare")
            else:
                print("level 1 with no recorded 48 h settlement is a flare "
                      "(DEC-SYMPTOM-02, DEC-SYMPTOM-04)")
        if args.level >= 2 or (args.level == 1 and settled is not True):
            # Only a reading that is still a flare needs the "how do I close it" answer.
            print("when it settles, log a level-0 reading for that date; the flare stays in "
                  "history (docs/SYMPTOM-LOGGING.md)")
        return 0
    finally:
        store.close()


def _print_symptoms(conn, *, region: str | None = None) -> None:
    entries = queries.symptom_entries(conn, region=region)
    if not entries:
        where = f" for {region}" if region else ""
        print(f"no symptom entries logged{where}; injury signals stay unknown until one exists")
        return
    print(f"{'date':<12}{'region':<12}{'timing':<14}{'level':>6}  "
          f"{'settled<48h':<11} attribution / characters / note")
    for row in entries[-20:]:
        settled = "-" if row["settled_within_48h"] is None else (
            "yes" if row["settled_within_48h"] else "no"
        )
        attribution = ""
        if row.get("attributed_session_id"):
            lift = row.get("attributed_exercise_id") or "session only"
            attribution = (
                f"suspected {lift} · {row.get('attribution_confidence')} · "
                f"session {row.get('attributed_session_on') or row.get('attributed_session_id')} "
                f"· onset {row.get('onset_on')}"
            )
        parts = [part for part in (attribution, row["note"] or "") if part]
        if row.get("characters"):
            parts.append(", ".join(row["characters"]))
        if row.get("side"):
            parts.append(f"side {row['side']}")
        print(f"{row['logged_on']:<12}{row['region']:<12}{row['timing']:<14}"
              f"{row['level']:>6}  {settled:<8} " + " · ".join(parts))


def _cmd_injury(args) -> int:
    """List configured regions: policy, current status and how many lifts each one loads."""
    store = db.Store(args.db)
    try:
        conn = store.connection
        on_date = args.date or datetime.date.today().isoformat()
        config = injury_signal_mod.InjuryConfig.load()
        signal = injury_signal_mod.compute(conn, on_date, config=config)
        rules = [
            rule for rule in sorted(config.regions.values(), key=lambda item: item.region)
            if not args.region or rule.region == str(args.region).strip().lower()
        ]
        if not rules:
            known = ", ".join(sorted(config.regions))
            print(f"unknown region {args.region!r}; configured: {known}")
            return 2
        print(f"injury regions on {on_date} ({len(config.regions)} configured)")
        print(f"{'region':<12}{'signal':<8}{'status':<14}{'deload':<8}{'lifts':>6}  label")
        for rule in rules:
            region = signal.region(rule.region)
            status = region.status if region is not None else "not signalled"
            linked = injury_signal_mod.linked_exercises(rule)
            print(
                f"{rule.region:<12}{'on' if rule.signal_enabled else 'off':<8}"
                f"{status:<14}{'on' if rule.deload_enabled else 'off':<8}"
                f"{len(linked):>6}  {rule.label}"
            )
        if args.show:
            for rule in rules:
                print(f"\n{rule.region} loads ({len(injury_signal_mod.linked_exercises(rule))}):")
                for exercise_id in injury_signal_mod.linked_exercises(rule):
                    print(f"  {exercise_id}")
        return 0
    finally:
        store.close()


def _cmd_deload(args) -> int:
    store = db.Store(args.db)
    try:
        conn = store.connection
        on_date = args.date or datetime.date.today().isoformat()
        config = deload_feature.DeloadConfig.load()
        print(f"deload state on {on_date}")
        if not config.enabled:
            print("  deload policy is disabled (config/deload.v1.yaml)")
            return 0

        injury = injury_signal_mod.InjuryConfig.load()
        enabled = [rule.label for rule in injury.regions.values() if rule.deload_enabled]
        local = deload_feature.local_deloads(conn, on_date, config=config)
        if local:
            print("  local reactive deloads:")
            for item in local:
                exposures = ", ".join(
                    f"{entry['exposure_on']} level {entry['level']}"
                    for entry in reversed(item["exposures"])
                )
                print(f"    {item['label']}: {exposures}")
                if item["scope_source"] == "attributed":
                    labels = ", ".join(
                        f"{row['label']} ({row['confidence']})"
                        for row in item["attribution"]
                    )
                    print(
                        f"      scope: {len(item['exercise_ids'])} attributed exercise(s): "
                        f"{labels}"
                    )
                else:
                    print(
                        f"      scope: {len(item['exercise_ids'])} mapped exercises; "
                        f"patterns: {', '.join(item['patterns'])}"
                    )
                for note in item["attribution_notes"]:
                    label = deload_feature.ATTRIBUTION_NOTE_LABELS.get(
                        note["reason"], note["reason"]
                    )
                    print(f"      attribution not used ({label}): {note['exposure_on']}")
                if item["stale"]:
                    print("      evidence is stale; the deload stays until a reading arrives")
                print(
                    "      clears with a level 0 reading, or a level 1 recorded as settled "
                    "within 48 h"
                )
        else:
            print(f"  local reactive deloads: none ({len(enabled)} region(s) enabled)")

        reactive = deload_feature.reactive_decision(conn, on_date, config=config)
        if reactive is not None and reactive.scope == "full":
            print(f"  reactive (full session): {reactive.reason}")
        scheduled = deload_feature.scheduled_decision(conn, on_date, config=config)
        if scheduled is not None:
            print(f"  scheduled: {scheduled.reason} (suggestion only)")
            print(f"    decision: {deload_feature.owner_decision_label(scheduled.owner_decision)}")
        return 0
    finally:
        store.close()


def _cmd_exercise_demands(args) -> int:
    if args.demands_action in {"set", "clear"}:
        if not args.exercise or not args.dimension:
            print("--exercise and --dimension are required")
            return 2
        if args.demands_action == "clear":
            catalogue = demands_feature.clear_claim(args.exercise, args.dimension)
            print(f"{args.exercise}.{args.dimension}: cleared locally (now unknown)")
            return 0
        if not args.level:
            print("--level is required for set")
            return 2
        evidence = tuple(
            item.strip() for item in (args.evidence or "").split(",") if item.strip()
        )
        catalogue = demands_feature.set_claim(
            args.exercise, args.dimension, args.level,
            confidence=args.confidence, reason=args.reason, evidence=evidence,
        )
        claim = catalogue.claim(args.exercise, args.dimension)
        print(
            f"{args.exercise}.{args.dimension} = {claim.level} "
            f"({claim.confidence}); overlay: {catalogue.overlay_path or 'none'}"
        )
        return 0

    catalogue = demands_feature.load()
    ids = demand_scope.reachable_ids()
    if args.demands_action == "report":
        coverage = catalogue.coverage(ids)
        if args.json:
            print(json.dumps(coverage, indent=2, sort_keys=True))
            return 0
        print(
            f"demand catalogue: {coverage['rated_exercises']}/{coverage['total']} "
            f"rated (digest {coverage['digest']})"
        )
        for dimension, row in coverage["per_dimension"].items():
            print(
                f"  {dimension:<18}{row['rated']:>6} rated, "
                f"{row['unknown_rate'] * 100:.1f}% unknown"
            )
        return 0

    pending = {
        exercise_id: tuple(
            dimension for dimension in demands_feature.IN_SCOPE
            if not catalogue.rated(exercise_id, dimension)
        )
        for exercise_id in ids
    }
    pending = {key: value for key, value in pending.items() if value}
    if args.json:
        print(json.dumps(pending, indent=2))
        return 0
    if not pending:
        print("every reachable exercise is rated on all four in-scope dimensions")
        return 0
    for exercise_id, dimensions in pending.items():
        print(f"  {exercise_id:<32} missing {', '.join(dimensions)}")
    print(
        f"{len(pending)} of {len(ids)} reachable exercises have gaps. Rate one with: "
        "strength-coach exercise demands set --exercise ID --dimension DIM "
        "--level L --reason TEXT"
    )
    return 0


def _cmd_exercise(args) -> int:
    if args.action == "demands":
        return _cmd_exercise_demands(args)
    if args.action == "list":
        catalog = exercise_admin.catalog()
        for row in catalog["entities"]:
            print(f"  {row['id']:<42} {row['pattern']:<22} {row['source']:<8} {row['display']}")
        return 0
    props = json.loads(args.props_json)
    result = exercise_admin.save(args.id, props)
    row = next(r for r in result["entities"] if r["id"] == args.id)
    print(f"exercise {args.id}: {row['display']} ({row['pattern']}, {row['source']})")
    return 0


def _cmd_workout(args) -> int:
    store = db.Store(args.db)
    try:
        conn = store.connection
        active = workout.active_workout(conn)
        if args.action == "status":
            print(json.dumps(active, indent=2, default=str))
            return 0
        if active is None:
            print("no active workout")
            return 2
        identifier = active["workout_id"]
        if args.action == "add-set":
            result = workout.add_set(
                conn, identifier, exercise_id=args.exercise, load_kg=args.load,
                reps=args.reps, rir=args.rir, velocity=args.velocity,
            )
        elif args.action == "update-set":
            result = workout.update_set(
                conn, identifier, args.set_id, load_kg=args.load, reps=args.reps,
                rir=args.rir, velocity=args.velocity,
            )
        elif args.action == "remove-set":
            result = workout.remove_set(conn, identifier, args.set_id)
        elif args.action == "end":
            result = workout.end(
                conn, identifier, session_rpe=args.session_rpe,
                not_recorded=args.not_recorded, duration_min=args.duration_min,
                productivity=args.productivity, notes=args.note,
            )
        elif args.action == "abandon":
            result = workout.abandon(conn, identifier)
        elif args.action == "import":
            text = Path(args.file).read_text(encoding="utf-8")
            rep_text = (Path(args.rep_file).read_text(encoding="utf-8")
                        if args.rep_file else None)
            imported = workout.import_csv(
                conn, identifier, text, apply=args.apply, rep_text=rep_text
            )
            print(json.dumps(imported["preview"], indent=2, default=str))
            if not args.apply:
                return 0
            result = imported["workout"]
        else:
            print(f"unknown workout action: {args.action}")
            return 2
        print(json.dumps(result, indent=2, default=str))
        return 0
    finally:
        store.close()


def _cmd_observations(args) -> int:
    store = db.Store(args.db)
    try:
        payload = observations_feature.analyse(
            store.connection,
            as_of=args.date or datetime.date.today().isoformat(),
            weeks=args.weeks,
        )
    finally:
        store.close()
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
        return 0
    print(
        f"observations {payload['from']} .. {payload['to']} "
        f"({payload['window_weeks']} weeks, {payload['sessions_in_window']} sessions)"
    )
    if not payload["observations"]:
        print("  no observation met its family's gate")
    for row in payload["observations"]:
        print(f"  [{row['family']}] {row['statement']}")
        print(f"    {row['gate']}, n={row['n']}, evidence {row['evidence_id']}")
    for row in payload["abstain"]:
        print(f"  abstain [{row['family']}]: {row['reason']}")
    return 0


def _cmd_summary(args) -> int:
    store = db.Store(args.db)
    try:
        try:
            payload = workout.summary(store.connection, args.workout_id)
        except (workout.WorkoutNotCompleted, ValueError) as exc:
            print(str(exc))
            return 2
        if args.json:
            print(json.dumps({"summary": payload}, indent=2, default=str))
            return 0
        print(f"summary {payload['for_date']} ({payload['session_type']})")
        adherence_payload = payload.get("adherence") or {}
        if adherence_payload.get("status") == "available":
            slots = (adherence_payload.get("final_plan") or {}).get("set_completion") or {}
            ratio = slots.get("ratio")
            suffix = f" ({ratio:.0%})" if ratio is not None else ""
            print(
                f"  completion      {slots.get('numerator', 0)} / "
                f"{slots.get('denominator', 0)} prescribed slots{suffix}"
            )
        else:
            print(
                "  completion      unavailable"
                f" ({adherence_payload.get('reason') or 'unknown'})"
            )
        limitations = [
            flag.get("code") for flag in (payload.get("quality") or {}).get("flags") or []
        ]
        if limitations:
            print("  limitations     " + ", ".join(str(code) for code in limitations))
        print("  strength")
        for row in payload["strength"]:
            post = row["post"]
            ref = row["recent_reference"]
            diff = row["difference"]
            print(
                f"    {row['exercise_id']:<28} post {post.get('kg', 'unavailable')} kg; "
                f"recent {ref.get('kg', 'unavailable')} kg; "
                f"difference {diff.get('kg', 'unavailable')} kg ({diff.get('status')})"
            )
        print("  dose")
        for row in payload["dose"]["per_exercise"]:
            print(
                f"    {row['exercise_id']:<28} sets {row['sets']} "
                f"hard {row['hard_sets']} near-failure {row['near_failure_sets']}"
            )
        print(f"  relative intensity {payload['dose']['relative_intensity']}")
        print(f"  RIR {payload['dose']['rir']}")
        print(f"  feedback {payload['feedback']}")
        print(f"  special {payload['special']}")
        return 0
    finally:
        store.close()


def _cmd_performance(args) -> int:
    store = db.Store(args.db)
    try:
        conn = store.connection
        to_date = args.to_date or datetime.date.today().isoformat()
        if args.performance_action == "e1rm":
            points = strength_trend_feature.observations(
                conn, args.exercise, args.from_date, to_date,
                session_type=args.session_type,
                include_deloads=args.include_deloads,
            )
            trend = strength_trend_feature.rolling_median(points)
            degraded = (
                strength_trend_feature.degraded_observations(
                    conn, args.exercise, args.from_date, to_date,
                    session_type=args.session_type,
                    include_deloads=args.include_deloads,
                ) if args.quality == "degraded" else []
            )
            payload = {
                "exercise_id": args.exercise,
                "from": args.from_date,
                "to": to_date,
                "basis": "raw_formula_epley_rir",
                "decay": "not_applied",
                "calibration": "not_applied",
                "points": [
                    {
                        "date": point.date,
                        "kg": round(point.kg, 1),
                        "rolling_median_kg": round(point.rolling_median_kg, 1),
                        "n_window": point.n_window,
                    }
                    for point in trend
                ],
                "degraded": [
                    {"date": point.date, "kg": round(point.estimate.kg, 1),
                     "quality": point.estimate.quality}
                    for point in degraded
                ],
                "summary": strength_trend_feature.summarize(points),
            }
        elif args.performance_action == "dose":
            from_date = args.from_date or to_date
            frame = queries.clean_sets(conn, start=from_date, end=to_date)
            sessions = queries.sessions(conn, start=from_date, end=to_date)
            buckets = []
            for _, row in sessions.iterrows():
                session_id = str(row["session_id"])
                group = frame[frame["session_id"].astype(str).eq(session_id)] if not frame.empty else frame
                work = group[group["is_working_set"].fillna(False).astype(bool)] if not group.empty else group
                tonnage = pd.to_numeric(work.get("tonnage_kg"), errors="coerce").dropna().sum() if not work.empty else 0.0
                buckets.append({
                    "session_id": session_id,
                    "date": str(row["occurred_on"])[:10],
                    "session_type": row.get("session_type"),
                    "working_sets": int(len(work)),
                    "hard_sets": exposure_ratio_feature.hard_set_mask(
                        work, exposure_ratio_feature.ExposureConfig.load()
                    ).sum(),
                    "tonnage_kg": round(float(tonnage), 1),
                })
            payload = {"from": from_date, "to": to_date, "group_by": "session", "buckets": buckets}
        else:
            relationships = relative_strength_feature.load_relationships()
            if args.relationship:
                relationships = [item for item in relationships if item.id == args.relationship]
            payload = {
                "from": args.from_date,
                "to": to_date,
                "basis": "raw_formula_epley_rir",
                "relationships": [
                    {
                        "current": (
                            value.as_dict()
                            if hasattr((value := relative_strength_feature.current_ratio(conn, relationship, to_date)), "as_dict")
                            else value
                        ),
                        "trend": relative_strength_feature.ratio_trend(
                            conn, relationship, args.from_date, to_date
                        ),
                    }
                    for relationship in relationships
                ],
            }
        if args.json:
            print(json.dumps(payload, indent=2, default=str))
        else:
            print(json.dumps(payload, indent=2, default=str))
        return 0
    finally:
        store.close()


def _cmd_validate(args) -> int:
    store = db.Store(args.db)
    try:
        print(retrospective_validation.report(store.connection, max_dates=args.max_dates))
        return 0
    finally:
        store.close()


def _cmd_select(args) -> int:
    store = db.Store(args.db)
    try:
        conn = store.connection
        rows = selection_mod.select(
            conn, None, args.date, args.session_type,
            include_different=args.include_different,
        )
        fatigue = (
            fatigue_selection.suggest(
                conn, args.date, args.session_type, selection_report=rows
            ) if args.fatigue else None
        )
    finally:
        store.close()
    if fatigue is not None:
        ratio = f"{fatigue.ratio:.2f}" if fatigue.ratio is not None else "n/a"
        print(f"fatigue-informed substitution (suggest-only) {args.date} "
              f"{args.session_type}: signal {fatigue.signal}, ratio {ratio}")
        if not fatigue.suggestions:
            for reason in fatigue.abstentions:
                print(f"  no suggestion: {reason}")
            return 0
        for suggestion in fatigue.suggestions:
            confirm = " (needs confirmation)" if suggestion.requires_confirmation else ""
            print(f"  {suggestion.current} -> {suggestion.candidate} on "
                  f"{suggestion.dimension} ({suggestion.current_level} -> "
                  f"{suggestion.candidate_level}; class {suggestion.comparison_class}{confirm})")
            print(f"    {suggestion.reason}")
        return 0
    print(f"exercise selection (shadow; no prescription change) {args.date} {args.session_type}")
    if not rows:
        print("no multi-variant slots on this day")
        return 0
    for row in rows:
        mark = "->" if row.changed else "="
        print(f"  {row.slot_id:<28}{row.current} {mark} {row.suggested}  "
              f"[{row.source}; class {row.comparison_class}]")
        print(f"    {row.reason}")
        for candidate in row.candidates:
            context = ""
            if candidate.history_context:
                hc = candidate.history_context
                context = (f"  own-history {hc.status}"
                           f" (ratio {hc.ratio:.2f}, n={hc.n})"
                           if hc.ratio is not None else f"  own-history {hc.status}")
            print(f"    {candidate.exercise_id:<24} {candidate.score:.3f}  "
                  f"{', '.join(candidate.reasons)}{context}")
    return 0


def _cmd_shadow(args) -> int:
    store = db.Store(args.db)
    try:
        report = shadow_report_feature.report(
            store.connection,
            args.date or datetime.date.today().isoformat(),
            window_days=args.window_days,
        )
    finally:
        store.close()
    if args.json:
        print(json.dumps(report.as_dict(), indent=2))
        return 0
    print(f"shadow review {report.on_date} window {report.window_days}d")
    print(
        f"  rows {report.rows} · applied {report.applied} · suggestions "
        f"{report.suggestions} · high-signal days {report.high_signal_days}"
    )
    for name, count in sorted(report.by_action.items()):
        print(f"  action {name}: {count}")
    for check in report.checks:
        mark = "PASS" if check.passed else "FAIL"
        print(f"  [{mark}] {check.name}: {check.detail}")
    for reason in report.abstentions:
        print(f"  abstained: {reason}")
    print(f"  gate: {'ready to review' if report.ready else 'not ready'}")
    print("  activation allowed: no (the profile switch stays off until an explicit decision)")
    return 0


def _cmd_residual(args) -> int:
    store = db.Store(args.db)
    try:
        report = residual_feature.compute(
            store.connection,
            args.date or datetime.date.today().isoformat(),
            window_days=args.window_days,
        )
    finally:
        store.close()
    if args.json:
        print(json.dumps(report.as_dict(), indent=2))
        return 0
    print(
        f"VBT execution residual (shadow; no prescription change) {report.on_date} "
        f"window {report.window_days}d"
    )
    print(
        f"  signal available: {'yes' if report.signal_available else 'no'}; "
        f"evaluation-ready: {'yes' if report.evaluation_ready else 'no'}"
    )
    for lift in report.lifts:
        print(
            f"  {lift.exercise_id:<22}{lift.reps:>3} reps  n={lift.n:<3}"
            f"mean {lift.mean_residual:+.3f} m/s  spread "
            f"{'n/a' if lift.spread is None else f'{lift.spread:.3f}'}  "
            f"{lift.gate}  ({lift.reason})"
        )
    for reason in report.abstain:
        print(f"  abstained: {reason}")
    for advisory in report.advisories:
        print(f"  advisory: {advisory}")
    return 0


def _cmd_exposure(args) -> int:
    store = db.Store(args.db)
    try:
        conn = store.connection
        on_date = args.date or datetime.date.today().isoformat()
        if args.action == "ratio":
            report = exposure_ratio_feature.compute(conn, on_date)
            if args.json:
                print(json.dumps(report.as_dict(), indent=2))
                return 0
            print(
                f"hard-set exposure {report.on_date}: {report.signal}"
                + (f" (ratio {report.ratio:.2f})" if report.ratio is not None else "")
            )
            print(
                f"  acute 7d: {report.acute_hard_sets} hard sets; "
                f"chronic 28d: {report.chronic_hard_sets} "
                f"(baseline {report.baseline:.2f}/week)"
            )
            print(
                f"  coverage {report.coverage:.0%} over {report.sessions} sessions; "
                f"largest gap {report.flags['gap_days']}d"
            )
            if report.abstain:
                print("  abstained: " + ", ".join(report.abstain))
            for group in report.groups:
                ratio = "-" if group.ratio is None else f"{group.ratio:.2f}"
                print(f"  {group.group:<18}{ratio:>6}  {group.signal}")
            for advisory in report.advisories:
                print(f"  advisory: {advisory}")
            print(
                "  descriptive only; the opt-in trim is off unless the profile enables it"
            )
            return 0
        if args.action == "log":
            exposure_id = exposure_feature.log_manual(
                conn, performed_on=on_date, kind=args.kind, region_load=args.region,
                exercise_id=args.exercise, intensity_class=args.intensity,
                axial_cost=args.axial_cost, note=args.note,
            )
            print(f"high-intensity exposure: {exposure_id}")
        report = exposure_feature.status(conn, on_date)
        print(f"status: {report.status} — {report.reason}")
        if report.next_maximal_on:
            print(f"next maximal exposure allowed on {report.next_maximal_on}")
        for row in report.exposures:
            print(f"  {row['performed_on']} {row['kind']} "
                  f"{row.get('exercise_id') or ''} {row['region_load']} "
                  f"{row['intensity_class']}")
        return 0
    finally:
        store.close()


def _cmd_outcomes(args) -> int:
    store = db.Store(args.db)
    try:
        report = outcomes_feature.report(
            store.connection, weeks=args.weeks, on_date=args.date
        )
        if args.json:
            print(json.dumps(report, indent=2, default=str))
            return 0
        window = report["window"]
        print(f"outcomes: {window['from']} to {window['to']} ({window['weeks']} weeks)")
        print("\nstrength")
        for lift in report["strength"]["main_lifts"]:
            print(f"  {lift['exercise_id']:<28} {lift['first_e1rm']:>7} -> {lift['last_e1rm']:>7} kg"
                  f"  ({lift['change_kg']:+g}, n={lift['n']})")
        attendance = report["strength"]["attendance"]
        print(f"  attendance: {attendance['completed']}/{attendance['target']} "
              f"({attendance['pct']}%) — {attendance['note']}")
        print(f"  sRPE: {report['strength']['sRPE']}")
        print(f"  duration: {report['strength']['duration']}")
        print("\nlongevity")
        cardio = report["longevity"]["cardio"]
        print(f"  cardio: {cardio['average_weekly_minutes']} min/week average; "
              f"{cardio['sessions']} session(s)")
        measured = [
            key for key, row in report["longevity"]["measurements"].items()
            if row.get("latest_value") is not None
        ]
        print(f"  measurements: {', '.join(measured) or 'none measured'}")
        print("\ncoverage")
        for key, value in report["coverage"].items():
            print(f"  {key}: {value}")
        print(f"\n{report['note']}")
        return 0
    finally:
        store.close()


def _cmd_prospective(args) -> int:
    store = db.Store(args.db)
    try:
        report = prospective_feature.report(
            store.connection, weeks=args.weeks, on_date=args.date
        )
        if args.json:
            print(json.dumps(report, indent=2, default=str))
            return 0
        window = report["window"]
        print(f"prospective: {window['current_from']} to {window['current_to']} "
              f"({window['weeks']} weeks; baseline {window['baseline_from']} to "
              f"{window['baseline_to']})")
        for lift in report["strength"]["lifts"]:
            print(f"  {lift['exercise_id']:<28} {lift['status']:<8}"
                  f" change={lift['change_pct']}% n={lift['baseline_n']}/{lift['current_n']}")
        attendance = report["attendance"]
        print(f"  attendance: {attendance['completed']}/{attendance['target']} "
              f"({attendance['pct']}%)")
        print(f"  work: {report['work']['status']} ({report['work']['actual_sets']}/"
              f"{report['work']['planned_sets']})")
        print(f"  RIR: {report['rir']['adherence']} over {report['rir']['n']} sets")
        print(f"  duration: {report['duration']['median_min']} min "
              f"({report['duration']['measured_n']} measured)")
        print(f"  flags: {', '.join(f['code'] for f in report['flags']) or 'none'}")
        print(report["note"])
        return 0
    finally:
        store.close()


def _cmd_regime(args) -> int:
    store = db.Store(args.db)
    try:
        report = regime_feature.detect(
            store.connection, on_date=args.date, weeks=args.weeks
        )
        if args.json:
            print(json.dumps(report, indent=2, default=str))
            return 0
        window = report["window"]
        print(f"regime check: {window['current_from']} to {window['current_to']} "
              f"({window['weeks']} weeks; baseline {window['baseline_from']} to "
              f"{window['baseline_to']})")
        if not report["findings"]:
            print("  no main-lift collapse detected")
        for finding in report["findings"]:
            subs = ", ".join(
                f"{row['exercise_id']} {row['baseline_sets']}->{row['current_sets']}"
                for row in finding["substitutes"]
            ) or "no same-category substitute"
            print(f"  {finding['main_lift']}: {finding['baseline_sets']}->"
                  f"{finding['current_sets']} sets ({finding['drop_pct']}% drop; {subs})")
        print(report["note"])
        return 0
    finally:
        store.close()


def _print_volume_budget(report: dict) -> None:
    week = report["week"]
    print(f"volume budget {report['on_date']} (week {week['start']}..{week['end']}); read-only")
    print(
        f"  target {report['total_target']:g} | exempt {sum(report['exempt'].values()):g} | "
        f"effective {report['total_effective']:g} | "
        f"completed {sum(report['completed'].values()):g} | "
        f"projected {report['total_projected']:g} | band +/-{report['band']['total']:g}"
    )
    feasibility = report["feasibility"]
    print(
        f"  cap {report['session_cap']['total']} sets; sessions {report['sessions_done']}/"
        f"{report['sessions_target']}; min sessions {feasibility['min_sessions']}; "
        f"reachable {'yes' if feasibility['reachable'] else 'no'}"
    )
    print(f"  {'pattern':<22}{'target':>8}{'done':>8}{'projected':>10}{'short':>7}"
          f"{'status':>9}{'cap':>5}{'4wk':>9}")
    for key, target in report["targets"].items():
        done = float(report["completed"].get(key, 0))
        projected = float(report["projection"].get(key, 0))
        short = max(0.0, float(report["effective_targets"].get(key, 0)) - projected)
        diag = report["per_pattern"].get(key)
        if diag:
            persistent = (diag.get("persistent") or {}).get("status", "-")
            print(f"  {key:<22}{target:>8.1f}{done:>8.1f}{projected:>10.1f}{short:>7.1f}"
                  f"{diag['status']:>9}{diag['top_up_capacity']['sets']:>5}{persistent:>9}")
        else:
            print(f"  {key:<22}{target:>8.1f}{done:>8.1f}{projected:>10.1f}{short:>7.1f}"
                  f"{'-':>9}{'-':>5}{'-':>9}")
    blocked = [
        key for key, diag in report["per_pattern"].items()
        if diag["status"] == "under" and diag["top_up_capacity"]["sets"] == 0
    ]
    if blocked:
        print(f"  under with no top-up capacity: {', '.join(blocked)} (programme decision)")
    plan = report["plan"]
    if plan:
        print(
            f"  today {report['today']['session_type']}: {plan['action']}; "
            f"projected {plan['total_before']:g}->{plan['total_after']:g}; "
            f"time ~{plan['time_minutes']:g} min"
        )
        for row in plan["added"]:
            print(f"    +{row['delta']} {row['exercise_id']} ({row['key']})")
        for row in plan["trimmed"]:
            print(f"    {row['delta']} {row['exercise_id']} ({row['key']})")
        if plan["unreachable_sets"]:
            print(f"    below the band by {plan['unreachable_sets']:g} sets")
    comp = report.get("compensation") or {}
    if comp:
        print(f"  compensation {comp.get('status')} (9a preview; no prescription change)")
        if comp.get("freed"):
            freed = ", ".join(f"{key} {sets}" for key, sets in comp["freed"].items())
            print(f"    freed: {freed}; source {comp.get('source')}")
        selected = comp.get("selected")
        if selected:
            print(
                f"    slot {selected['exercise_id']} ({selected['group']}): "
                f"{selected['sets']} sets, weight {selected['weight']:g}"
            )
    print(f"  note: {report['note']}")


def _cmd_volume(args) -> int:
    store = db.Store(args.db)
    try:
        conn = store.connection
        on_date = args.date or datetime.date.today().isoformat()
        if args.budget:
            _print_volume_budget(volume_budget_mod.report(conn, on_date))
            return 0
        context = RuleContext.from_store(conn, end=on_date)
        base = settings_profile.feature_settings(conn, on_date).volume
        report = volume_feature.compute(context.sets, on_date=on_date,
                                        config=replace(base, window_weeks=args.weeks))
    finally:
        store.close()
    print(f"weekly hard sets, {report['from']} to {report['to']} (weeks {report['weeks']})")
    # Status is judged on the landmark group, not the row, so print both averages: a
    # core_flexion row averaging 2.0 can legitimately read "within" because the core group
    # averages 5.0 (DEC-VOLUME-05).
    print(f"  {'pattern':<28}{'avg/wk':>8}{'grp/wk':>8}{'total':>8}{'target':>12}  status")
    for row in report["patterns"]:
        target = "-" if row["target"] is None else f"{row['target'][0]:g}-{row['target'][1]:g}"
        print(f"  {row['pattern']:<28}{row['average']:>8.1f}{row['group_average']:>8.1f}"
              f"{row['total']:>8}{target:>12}  {row['status']}")
    heavy = heavy_spinal.compute(
        context.sets, on_date=on_date,
        config=heavy_spinal.HeavySpinalConfig(
            window_weeks=args.weeks,
            rir_max=heavy_spinal.HeavySpinalConfig.load().rir_max,
        ),
    )
    print(f"  heavy spinal sets (RIR <= {heavy['rir_max']}): {heavy['total_sets']}; "
          "context only, not in the cap")
    return 0


def _cmd_continuity(args) -> int:
    if args.allow_relax_fixed is not None:
        cfg = continuity_calibration.save_allow_relax_fixed(args.allow_relax_fixed == "on")
        print(f"allow_relax_fixed={str(cfg.allow_relax_fixed).lower()}")
    store = db.Store(args.db)
    try:
        conn = store.connection
        on_date = args.date or datetime.date.today().isoformat()
        context = RuleContext.from_store(conn, end=on_date)
        thresholds = prescribe_config.Thresholds.load()
        report = continuity_calibration.compute(
            context.sets,
            short_days=thresholds.continuity_short_days,
            medium_days=thresholds.continuity_medium_days,
            long_days=thresholds.continuity_long_days,
            medium_multiplier=thresholds.continuity_medium_multiplier,
            long_multiplier=thresholds.continuity_long_multiplier,
        )
    finally:
        store.close()
    print(f"continuity calibration as of {on_date}: {report.n_total} returns; "
          f"applied={report.applied}")
    print(f"  {'band':<8}{'n':>4}{'median':>9}{'CI':>17}{'fixed':>8}{'factor':>8}  status")
    for band in ("short", "medium", "long"):
        row = report.bands[band]
        ci = "-" if row.low is None else f"{row.low:.3f}-{row.high:.3f}"
        median = "-" if row.median is None else f"{row.median:.3f}"
        print(f"  {band:<8}{row.n:>4}{median:>9}{ci:>17}{row.fixed:>8.2f}"
              f"{row.factor:>8.3f}  {row.status}")
    print(f"  {report.note}")
    return 0


def _cmd_fatigue(args) -> int:
    store = db.Store(args.db)
    try:
        on_date = args.date or datetime.date.today().isoformat()
        models = fatigue_fitness_feature.compute(store.connection, on_date)
    finally:
        store.close()
    if not models:
        print("no e1RM observations for the strength model yet")
        return 0
    print(f"strength fitness-fatigue (shadow; no load effect) as of {on_date}")
    print(f"{'exercise':<24}{'n':>3}{'span':>6}{'R2':>7}{'backtest':>10}"
          f"{'fitness':>9}{'fatigue':>9}{'state [95% CI]':>21}  status")
    for model in models:
        r2 = "-" if model.r2 is None else f"{model.r2:.2f}"
        suffix = "" if model.unit == "kg" else "x"
        fit = "-" if model.fitness_kg is None else f"{model.fitness_kg:.1f}{suffix}"
        fat = "-" if model.fatigue_kg is None else f"{model.fatigue_kg:.1f}{suffix}"
        bt = "-" if model.backtest_mae is None else (
            f"{model.backtest_mae:.1f}/{model.backtest_naive_mae:.1f}"
        )
        state = "-" if model.state_kg is None else f"{model.state_kg:.1f}{suffix}"
        if model.state_ci_low is not None and model.state_ci_high is not None:
            state += f" [{model.state_ci_low:.1f},{model.state_ci_high:.1f}]"
        print(f"{model.exercise_id:<24}{model.n_observations:>3}{model.span_days:>6}"
              f"{r2:>7}{bt:>10}{fit:>9}{fat:>9}{state:>21}  {model.status}")
    print("\nshadow only: parameters are fitted, not validated; no prescription reads this.")
    return 0


def _cmd_measure(args) -> int:
    store = db.Store(args.db)
    try:
        conn = store.connection
        if args.show or (args.metric is None and args.value is None):
            _print_measurements(conn, metric_key=args.metric)
            return 0
        if args.metric is None:
            raise SystemExit("--metric is required (or use --show to list metrics)")
        if args.value is None:
            # A bare --metric filters the display; it does not log a value.
            _print_measurements(conn, metric_key=args.metric)
            return 0
        spec = measurements_feature.record(
            conn,
            metric_key=args.metric,
            value=args.value,
            measured_on=args.date,
            method=args.method,
            note=args.note,
        )
        unit = f" {spec.unit}" if spec.unit else ""
        print(f"logged {spec.label}: {args.value:g}{unit}")
        _print_measurements(conn, metric_key=spec.key)
        return 0
    finally:
        store.close()


def _print_measurements(conn, *, metric_key: str | None = None) -> None:
    rows = measurements_feature.summary(conn)
    if metric_key is not None:
        rows = [row for row in rows if row["key"] == metric_key]
    print("measurements")
    for row in rows:
        unit = f" {row['unit']}" if row["unit"] else ""
        if row["count"] == 0:
            print(f"  {row['key']:<22} no entries       {row['label']}")
            continue
        change = row["change"]
        trend = (
            f", {change:+g}{unit} since first"
            if change is not None and row["count"] > 1 else ""
        )
        print(f"  {row['key']:<22} {row['latest_value']:g}{unit} on {row['latest_on']}"
              f"  ({row['count']} entr{'y' if row['count'] == 1 else 'ies'}{trend})")
    recent = measurements_feature.entries(conn, metric_key=metric_key)[-10:]
    if recent:
        print("\nrecent entries")
        for entry in recent:
            method = f" · {entry['method']}" if entry.get("method") else ""
            print(f"  {entry['measured_on']}  {entry['metric_key']:<22} "
                  f"{float(entry['value']):g}{method}")


def _cmd_block(args) -> int:
    store = db.Store(args.db)
    try:
        conn = store.connection
        current = queries.athlete_profile(conn)
        if current is None:
            print("no athlete profile yet; run 'strength-coach state --import FILE' first")
            return 2
        if current["block_start_date"] and not args.force:
            print(f"the block already started on {current['block_start_date']}; "
                  "pass --force to reset (the ramp restarts at week 1)")
            return 2
        repositories.append_athlete_profile(
            conn,
            effective_from=datetime.date.today().isoformat(),
            competition_date=current["competition_date"],
            sessions_per_week_target=current["sessions_per_week_target"],
            max_session_minutes=current["max_session_minutes"],
            block_start_date=args.date,
            volume_budget_enabled=bool(current.get("volume_budget_enabled", 0)),
            main_lift_policy=current.get("main_lift_policy", "preserve"),
        )
        print(f"block starts {args.date}: ramp at week 1 (DEC-RAMP-02)")
        return 0
    finally:
        store.close()


def _cmd_break(args) -> int:
    """Record, list or cancel a declared break.

    A break freezes the trained-week cycle and the erector ramp for its duration; it changes no
    load, RIR or set, and the gap rules still apply when training resumes (DEC-CONTINUITY-04).
    """
    store = db.Store(args.db)
    try:
        conn = store.connection
        if args.cancel_id is not None:
            try:
                new_id = breaks_feature.cancel(conn, args.cancel_id, note=args.note)
            except ValueError as exc:
                print(str(exc))
                return 2
            print(f"break {args.cancel_id} cancelled by row {new_id}; the original stays in "
                  "history")
            return 0
        if args.show or not args.starts_on:
            _print_breaks(conn)
            return 0
        if not args.ends_on or not args.reason:
            print("--to and --reason are required when recording a break")
            return 2
        try:
            break_id = breaks_feature.record(
                conn, starts_on=args.starts_on, ends_on=args.ends_on,
                reason=args.reason, note=args.note,
            )
        except ValueError as exc:
            print(str(exc))
            return 2
        days = breaks_feature.DeclaredBreak(
            break_id=break_id, starts_on=args.starts_on, ends_on=args.ends_on,
            reason=args.reason, note=args.note,
        ).days
        print(f"break {break_id}: {args.reason} {args.starts_on} to {args.ends_on} "
              f"({days} days)")
        print("its weeks are frozen: neither the DUP cycle nor the erector ramp advances "
              "inside it")
        return 0
    finally:
        store.close()


def _print_breaks(conn) -> None:
    rows = breaks_feature.all_breaks(conn)
    if not rows:
        print("no declared breaks; untrained weeks are already skipped by the trained-week "
              "count")
        return
    today = datetime.date.today().isoformat()
    print(f"{'id':>4}  {'from':<12}{'to':<12}{'reason':<9}{'days':>5}  status")
    for row in rows:
        if row.cancelled:
            status = "cancelled"
        elif row.covers(today):
            status = "active"
        elif row.ends_on < today:
            status = "past"
        else:
            status = "future"
        print(f"{row.break_id:>4}  {row.starts_on:<12}{row.ends_on:<12}"
              f"{row.reason:<9}{row.days:>5}  {status}"
              + (f"  ({row.note})" if row.note else ""))


def _import_state(conn, path: Path, *, force: bool) -> int:
    if not path.exists():
        print(f"state file not found: {path}")
        return 2
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        print(f"could not parse {path}: {exc}")
        return 2

    if queries.athlete_profile(conn) is not None and not force:
        print("athlete state is already recorded; pass --force to append a new version")
        return 2

    profile = raw.get("profile") or {}
    if not profile:
        print("state file has no profile section")
        return 2
    # These fields were removed because no decision read them (DEC-STATE-02). Reject a
    # state file that still sets them rather than silently importing a promise we no longer keep.
    retired = [
        key for key in ("primary_goal", "goal_rank", "focus_lifts") if key in profile
    ]
    if retired:
        print(
            "profile no longer stores " + ", ".join(retired)
            + "; remove those keys from the state file (DEC-STATE-02)"
        )
        return 2
    repositories.append_athlete_profile(
        conn,
        effective_from=str(profile.get("effective_from") or datetime.date.today().isoformat()),
        competition_date=profile.get("competition_date"),
        sessions_per_week_target=profile.get("sessions_per_week_target"),
        max_session_minutes=profile.get("max_session_minutes"),
        block_start_date=profile.get("block_start_date"),
        volume_budget_enabled=bool(profile.get("volume_budget_enabled", False)),
        main_lift_policy=str(profile.get("main_lift_policy") or "preserve"),
    )

    constraints = raw.get("constraints") or []
    for entry in constraints:
        try:
            repositories.append_athlete_constraint(
                conn,
                kind=str(entry["kind"]),
                region=str(entry["region"]),
                severity=str(entry["severity"]),
                forbidden_patterns=entry.get("forbidden_patterns") or [],
                forbidden_exercises=entry.get("forbidden_exercises") or [],
                rom_limit=entry.get("rom_limit"),
                since=entry.get("since"),
                settled_on=entry.get("settled_on"),
                evidence=entry.get("evidence"),
                source=str(entry.get("source", "user")),
                supersedes=entry.get("supersedes"),
            )
        except ValueError as exc:
            print(f"constraint {entry.get('region')}: {exc}")
            return 2

    suitability = raw.get("suitability") or {}
    rated_on = str(suitability.get("rated_on") or datetime.date.today().isoformat())
    exercises = suitability.get("exercises") or {}
    for exercise_id, rating in exercises.items():
        flags = suitability_values(rating)
        repositories.append_exercise_suitability(
            conn,
            exercise_id=str(exercise_id),
            rated_on=rated_on,
            can_do=flags["can_do"],
            will_do=flags["will_do"],
            feels_bad=flags["feels_bad"],
            note=rating.get("note"),
            source=str(rating.get("source", "user")),
        )

    for entry in raw.get("metrics") or []:
        repositories.append_metric_definition(
            conn,
            metric_key=str(entry["metric_key"]),
            label=str(entry["label"]),
            higher_is_better=bool(entry["higher_is_better"]),
            aggregation=str(entry["aggregation"]),
            scale_min=entry.get("scale_min"),
            scale_max=entry.get("scale_max"),
            unit=entry.get("unit"),
            source=entry.get("source"),
            active_from=entry.get("active_from"),
        )

    overrides = raw.get("e1rm_overrides") or []
    for entry in overrides:
        repositories.append_e1rm_override(
            conn,
            exercise_id=str(entry["exercise_id"]),
            e1rm_kg=float(entry["e1rm_kg"]),
            effective_from=str(entry.get("effective_from")
                               or datetime.date.today().isoformat()),
            expires_on=entry.get("expires_on"),
            reason=entry.get("reason"),
            source=str(entry.get("source", "user")),
        )

    for entry in raw.get("symptoms") or []:
        repositories.append_symptom(
            conn,
            logged_on=str(entry["logged_on"]),
            timing=str(entry["timing"]),
            region=str(entry["region"]),
            level=int(entry["level"]),
            settled_within_48h=entry.get("settled_within_48h"),
            note=entry.get("note"),
        )

    readiness_count = 0
    for entry in raw.get("readiness") or []:
        day = str(entry.get("date") or entry.get("on_date") or "")
        fields = queries.readiness_field_names(conn, day)
        values = {field: entry[field] for field in fields if field in entry}
        try:
            readiness_count += _record_readiness(
                conn, day, values, note=entry.get("note")
            )
        except ValueError as exc:
            print(f"readiness {day}: {exc}")
            return 2

    print(f"recorded: profile 1, constraints {len(constraints)}, "
          f"suitability {len(exercises)}, metrics {len(raw.get('metrics') or [])}, "
          f"readiness {readiness_count}, "
          f"e1RM overrides {len(overrides)}, symptoms {len(raw.get('symptoms') or [])}")
    return 0


def _print_state(conn) -> None:
    profile = queries.athlete_profile(conn)
    if profile is None:
        print("no athlete state recorded; run 'strength-coach state --import FILE'")
        return
    print("athlete profile")
    print(f"  sessions/week       {profile['sessions_per_week_target']}")
    print(f"  session target      {profile['max_session_minutes']} min")
    print(f"  block start         {profile['block_start_date'] or 'not declared'}")
    print(f"  volume budget       {'on' if profile.get('volume_budget_enabled') else 'off'}")
    print(f"  main-lift policy    {profile.get('main_lift_policy', 'preserve')}")

    constraints = queries.athlete_constraints(conn)
    print(f"\nconstraints ({len(constraints)} in force)")
    for rule in constraints:
        print(f"  #{rule['constraint_id']:<3} {rule['severity']:<12} {rule['kind']:<14} "
              f"{rule['region']:<10} since {rule['since'] or '?'}  "
              f"settled {rule['settled_on'] or '?'}")
    history = queries.athlete_constraint_history(conn)
    ended = [row for row in history if row["retired"]]
    if ended:
        print(f"  superseded or retired ({(len(history) - len(constraints))}): "
              + ", ".join(
                  f"#{row['constraint_id']}" for row in reversed(history)
                  if row["constraint_id"] not in {r["constraint_id"] for r in constraints}
              ))
    if constraints:
        print("  'state --retire ID' ends one with no replacement; a replacement is "
              "recorded with 'supersedes: ID' in the state file")

    ratings = queries.exercise_suitability(conn)
    blocked = [e for e, r in ratings.items() if not r["can_do"]]
    unwelcome = [e for e, r in ratings.items() if r["can_do"] and not r["will_do"]]
    print(f"\nsuitability ({len(ratings)} exercises)")
    print(f"  cannot do           {blocked or 'none'}")
    print(f"  will not do         {unwelcome or 'none'}")

    symptoms = queries.symptom_entries(conn)
    symptom_counts: dict[str, int] = {}
    for row in symptoms:
        symptom_counts[str(row["region"])] = symptom_counts.get(str(row["region"]), 0) + 1
    print(f"\nsymptom entries ({len(symptoms)}) {symptom_counts or ''}".rstrip())

    signal = injury_signal_mod.compute(
        conn, datetime.date.today().isoformat()
    )
    print("\ninjury signal")
    print(f"  status            {signal.status}")
    print(f"  summary           {signal.summary}")
    if signal.ramp_week is not None:
        print(f"  ramp week         {signal.ramp_week}")
    for region in signal.regions:
        print(f"\n  {region.label} ({region.region})")
        print(f"    status          {region.status}")
        print(f"    summary         {region.summary}")
        print(f"    window          {region.window_days} days, "
              f"{region.required_tolerated_sessions} no-flare follow-ups required")
        print(f"    no flare        {region.tolerated_sessions} of "
              f"{region.loaded_sessions} loaded sessions")
        print(f"    other states    {region.flared_sessions} flared, "
              f"{region.symptomatic_load_sessions} symptomatic load, "
              f"{region.unverified_sessions} unverified")
        if region.recommendation:
            print(f"    recommendation  {region.recommendation}")
        if region.linked_exercises:
            print(f"    loaded by       {', '.join(region.linked_exercises)}")
    print(f"\n  disclaimer        {signal.disclaimer}")


# --- helpers ---------------------------------------------------------------


def _ensure_imported(conn) -> None:
    existing = conn.execute("SELECT COUNT(*) AS c FROM session").fetchone()["c"]
    if existing:
        return
    if not (paths.training_log_csv().exists() and paths.readiness_csv().exists()):
        raise SystemExit(
            "no sessions in the store and no raw exports found; "
            "put them in data/raw/ or run 'strength-coach import'"
        )
    report = _import_export(conn)
    _print_import(report)


def _import_export(conn):
    training_path = paths.training_log_csv()
    readiness_path = paths.readiness_csv()
    for path in (training_path, readiness_path):
        if not Path(path).exists():
            raise SystemExit(f"missing input: {path}")
    training = io_utils.read_raw_csv(training_path)
    readiness = io_utils.read_raw_csv(readiness_path)
    return importer.import_export(
        conn,
        training,
        readiness,
        training_sha256=importer.sha256_file(training_path),
        readiness_sha256=importer.sha256_file(readiness_path),
    )


def _narrate(conn, trace, prescription) -> None:
    settings = load_settings()
    client = build_client(settings)
    if not client.available:
        print("\n(llm off: no model configured, see config/llm.example.toml)")
        return
    text = explain_prescription(client, prescription, trace)
    if text:
        print("\nnarrative\n" + text)
    else:
        trace.finish(status="llm_failed")


def _print_import(report) -> None:
    print(f"imported: {report.raw_rows_inserted} new raw rows, "
          f"{report.raw_rows_overlap} overlapping, "
          f"{report.clean_sets_inserted} clean sets, {report.sessions_written} sessions, "
          f"{report.readiness_days} readiness days, {report.quarantined} quarantined")
    # Marks are no longer collected: the rubric calibration loop is dormant (DEC-EVAL-08).
    print("next: prescribe a date (`strength-coach run --date YYYY-MM-DD`); "
          "importing does not need a review step")


def _print_prescription(prescription) -> None:
    print(f"\nprescription {prescription.for_date}  "
          f"({session_identity.label(prescription.session_type)}, {prescription.fallback_level})")
    session_time = (prescription.notes or {}).get("session_time") or {}
    if session_time.get("estimated_minutes") is not None:
        target = session_time.get("planned_minutes")
        target_text = f" (target {target:g} min)" if target is not None else ""
        print(f"  estimated time: ~{session_time['estimated_minutes']:g} min"
              f"{target_text} (planning estimate; excludes transitions and idle time)")
    time_fit = (prescription.notes or {}).get("time_fit") or {}
    if time_fit.get("status") in {"applied", "partial"}:
        removed = []
        if time_fit.get("trimmed_accessory_sets"):
            removed.append(f"{time_fit['trimmed_accessory_sets']} accessory set(s)")
        if time_fit.get("trimmed_essential_sets"):
            removed.append(f"{time_fit['trimmed_essential_sets']} main-lift set(s)")
        suffix = "; removed " + " and ".join(removed) if removed else ""
        print(f"  time fit: {time_fit.get('status')} — {time_fit.get('reason')}"
              f"{suffix}; load and RIR unchanged")
    show_velocity = any(item.velocity_target is not None for item in prescription.items)
    header = (f"  {'exercise':<24}{'sets':>5}{'reps':>8}{'load':>9}{'rir':>5}"
              + (f"{'vel':>7}" if show_velocity else "") + "  refs")
    print(header)
    print("  " + "-" * (len(header) - 2))
    for item in prescription.items:
        load = "-" if item.load_kg is None else f"{item.load_kg:g}"
        reps = f"{item.reps_low}-{item.reps_high}"
        velocity = ""
        if show_velocity:
            velocity = (f"{item.velocity_target:>7.2f}"
                        if item.velocity_target is not None else f"{'-':>7}")
        effort = (
            "quality" if item.effort_model == "quality"
            else f"{item.rir_target:>5}" if item.rir_target is not None else f"{'-':>5}"
        )
        print(f"  {item.exercise_id:<24}{item.sets:>5}{reps:>8}{load:>9}"
              f"{effort}{velocity}  {', '.join(item.rationale_refs) or '-'}")
    for item in prescription.items:
        if item.effort_model == "quality" and item.quality_stop:
            print(f"  quality stop ({item.exercise_id}): {item.quality_stop}")
    if prescription.issues:
        print("  issues: " + "; ".join(prescription.issues))
    stress = (prescription.notes or {}).get("recent_stress") or {}
    if stress:
        print("  recent stress (decayed hard sets; advisory)")
        for item in prescription.items:
            entry = stress.get(item.exercise_id)
            if entry is None:
                continue
            print(f"    {item.exercise_id:<24} {entry['status']:<7}"
                  f" {entry['decayed_sets']:>5.1f} sets, last {entry['last_hours']:g}h ago")
    lift_ready = (prescription.notes or {}).get("per_lift_readiness") or {}
    if lift_ready:
        print("  per-lift readiness (advisory; can only lower a load)")
        for item in prescription.items:
            entry = lift_ready.get(item.exercise_id)
            if entry is None:
                continue
            print(f"    {item.exercise_id:<24} {entry['status']:<8} {entry['score']:.2f}")
    for warning in prescription.warnings:
        print(f"  note: {warning}")

    signal = prescription.notes.get("injury_signal")
    if signal:
        print(f"  injury signal: {signal['status']} — {signal['summary']}")
        for region in (signal.get("regions") or {}).values():
            if region.get("recommendation"):
                print(f"    {region['label']}: {region['recommendation']}")
        print(f"    {signal['disclaimer']}")


def _new_id() -> str:
    import uuid

    return uuid.uuid4().hex


if __name__ == "__main__":
    sys.exit(main())
