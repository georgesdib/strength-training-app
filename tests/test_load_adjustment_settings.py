"""Load-adjustment + injury-ceiling settings (issue #96 PR A keys).

The YAML blocks (`thresholds.v1.yaml` `load_adjustment`,
`injuries.v1.yaml` `load_ceiling`) are registered in the settings
registry so the web UI panel can override them per profile, and an
override must reach both prescription paths: flag-off through
`features_from_documents` (thresholds + injury ceilings) and flag-on
through the Rust exporter's document. The issue #98 PR 2 structural
injury overrides (flare boundary, back-flare region) are Rust-core-only;
flag-off keeps the YAML structural values. Synthetic data only.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from strength_coach import settings_profile, settings_registry
from strength_coach.domain.load_adjustment import LoadAdjustmentConfig
from strength_coach.features import injury_signal
from strength_coach.prescribe import load_guard, rust_export, rust_validity
from strength_coach.prescribe.gather import load_config_bundle
from strength_coach.store import db, repositories

FOR_DATE = "2026-11-02"

OVERRIDES = {
    "injuries.load_ceiling.direct": 0.4,
    "injuries.load_ceiling.indirect": 0.55,
    "load_adjustment.factor_bands": [
        {"min_score": 0.9, "factor": 1.0, "rir_bump": 0},
        {"min_score": 0.5, "factor": 0.92, "rir_bump": 1},
        {"min_score": 0.0, "factor": 0.8, "rir_bump": 2},
    ],
    "load_adjustment.rir_cap": 3,
    "load_adjustment.lift.weights.e1rm": 0.3,
    "load_adjustment.lift.weights.rir": 0.1,
    "load_adjustment.lift.weights.vbt": 0.25,
    "load_adjustment.lift.rir_reference": 2.5,
    "load_adjustment.lift.e1rm_tolerance": 0.08,
    "load_adjustment.lift.velocity_tolerance": 0.12,
    "load_adjustment.lift.prior_window_days": 21,
    "load_adjustment.lift.trigger_threshold": -0.2,
    "load_adjustment.lift.corroborating": ["vbt"],
}


def test_defaults_derive_from_yaml_loaders() -> None:
    """Registry defaults/snapshot equal the YAML loaders, no literals."""
    adjustment = LoadAdjustmentConfig.load()
    injury = injury_signal.InjuryConfig.load()
    snap = settings_registry.snapshot()
    expected = {
        "injuries.load_ceiling.direct": injury.ceiling_direct,
        "injuries.load_ceiling.indirect": injury.ceiling_indirect,
        "load_adjustment.factor_bands": [
            {
                "min_score": band.min_score,
                "factor": band.factor,
                "rir_bump": band.rir_bump,
            }
            for band in adjustment.factor_bands
        ],
        "load_adjustment.rir_cap": adjustment.rir_cap,
        "load_adjustment.lift.weights.e1rm": adjustment.lift_weights["e1rm"],
        "load_adjustment.lift.weights.rir": adjustment.lift_weights["rir"],
        "load_adjustment.lift.weights.vbt": adjustment.lift_weights["vbt"],
        "load_adjustment.lift.rir_reference": adjustment.lift_rir_reference,
        "load_adjustment.lift.e1rm_tolerance": adjustment.lift_e1rm_tolerance,
        "load_adjustment.lift.velocity_tolerance": (
            adjustment.lift_velocity_tolerance
        ),
        "load_adjustment.lift.prior_window_days": (
            adjustment.lift_prior_window_days
        ),
        "load_adjustment.lift.trigger_threshold": (
            adjustment.lift_trigger_threshold
        ),
        "load_adjustment.lift.corroborating": list(adjustment.lift_corroborating),
    }
    for key, value in expected.items():
        definition = settings_registry.BY_KEY[key]
        assert definition.group == "Load adjustment", key
        assert definition.default == value, key
        assert snap.get(key) == value, key
    # Ceilings and bands cut load on a flaring region: guarded.
    for key in (
        "injuries.load_ceiling.direct",
        "injuries.load_ceiling.indirect",
        "load_adjustment.factor_bands",
    ):
        assert settings_registry.BY_KEY[key].classification == "guarded_safety"
    assert settings_registry.BY_KEY[
        "injuries.load_ceiling.direct"
    ].source == "injuries.v1.yaml"
    assert settings_registry.BY_KEY[
        "load_adjustment.factor_bands"
    ].source == "thresholds.v1.yaml"


def test_panel_renders_group_and_list_kinds_generically() -> None:
    """settings.js is registry-driven: a new group needs no panel code.

    The generic profile panel renders every group except the three
    with dedicated panels, and list/table kinds as JSON textareas,
    which is how factor_bands/corroborating are edited.
    """
    js = (
        Path(__file__).resolve().parents[1]
        / "strength_coach/web/static/settings.js"
    ).read_text(encoding="utf-8")
    assert 'setting.group === "Volume" || setting.group === "Resolver"' in js
    assert '"Load adjustment"' not in js
    assert 'setting.kind === "table" || setting.kind === "list"' in js


def test_override_changes_effective_config_flag_off() -> None:
    """features_from_documents is the flag-off seam the engine reads."""
    bundle = load_config_bundle()
    features = settings_profile.features_from_documents(
        settings_profile.resolved_registry(OVERRIDES), OVERRIDES, bundle
    )
    adjustment = features.thresholds.load_adjustment
    assert [(b.min_score, b.factor, b.rir_bump) for b in adjustment.factor_bands] == [
        (0.9, 1.0, 0),
        (0.5, 0.92, 1),
        (0.0, 0.8, 2),
    ]
    assert adjustment.rir_cap == 3
    assert dict(adjustment.lift_weights) == {"e1rm": 0.3, "rir": 0.1, "vbt": 0.25}
    assert adjustment.lift_rir_reference == 2.5
    assert adjustment.lift_e1rm_tolerance == 0.08
    assert adjustment.lift_velocity_tolerance == 0.12
    assert adjustment.lift_prior_window_days == 21
    assert adjustment.lift_trigger_threshold == -0.2
    assert adjustment.lift_corroborating == ("vbt",)
    # The band ladder the load guard applies is the overridden one.
    assert load_guard.factor_for(0.4, adjustment) == (0.8, 2)
    # Ceilings: scalars on the features, applied onto the bundle's
    # injury config exactly as engine/exporter do.
    assert features.injury_ceiling_direct == 0.4
    assert features.injury_ceiling_indirect == 0.55
    config = features.injury_config(injury_signal.InjuryConfig.load())
    assert config.ceiling_direct == 0.4
    assert config.ceiling_indirect == 0.55
    signal = injury_signal.InjurySignal(
        status=injury_signal.STATUS_ACTIVE,
        summary="synthetic knee flare",
        regions=(
            injury_signal.RegionSignal(
                region="knee",
                label="Knee",
                status=injury_signal.STATUS_ACTIVE,
                summary="synthetic",
                symptom_free_days=None,
                last_flare_on="2026-11-01",
                prior_flares=0,
                window_days=28,
                required_tolerated_sessions=4,
                loaded_sessions=0,
                tolerated_sessions=0,
                unverified_sessions=0,
                irritant_exercises=(),
            ),
        ),
    )
    # Squat pattern is a direct knee link: overridden direct ceiling.
    assert load_guard.injury_ceiling_from_signal(
        "ssb_squat", {"pattern": "squat"}, signal=signal, config=config
    ) == 0.4


def test_save_requires_guard_and_validates_shape() -> None:
    store = db.Store(":memory:")
    try:
        conn = store.connection
        with pytest.raises(ValueError, match="guarded"):
            settings_profile.save(
                conn,
                set_values={"injuries.load_ceiling.direct": 0.4},
                effective_from="2026-01-01",
            )
        # Invalid band shape fails at save, not at the next prescribe.
        with pytest.raises(ValueError, match="factor_bands"):
            settings_profile.save(
                conn,
                set_values={
                    "load_adjustment.factor_bands": [
                        {"min_score": 0.5, "factor": 1.2, "rir_bump": 0}
                    ]
                },
                effective_from="2026-01-01",
                guard_confirmed=True,
                reason="synthetic invalid bands",
            )
        with pytest.raises(ValueError, match="corroborating"):
            settings_profile.save(
                conn,
                set_values={"load_adjustment.lift.corroborating": ["nope"]},
                effective_from="2026-01-01",
                reason="synthetic invalid corroborating",
            )
        settings_profile.save(
            conn,
            set_values=OVERRIDES,
            effective_from="2026-01-01",
            guard_confirmed=True,
            reason="synthetic override",
        )
        features = settings_profile.feature_settings(conn, FOR_DATE)
        assert features.injury_ceiling_direct == 0.4
        assert features.thresholds.load_adjustment.rir_cap == 3
    finally:
        store.close()


def test_override_reaches_rust_export() -> None:
    """Flag-on: exported settings + per-candidate ceiling fact move."""
    store = db.Store(":memory:")
    try:
        conn = store.connection
        repositories.append_athlete_profile(
            conn, effective_from="2026-01-01", max_session_minutes=90
        )
        repositories.append_exercise_suitability(
            conn,
            exercise_id="ssb_squat",
            rated_on="2026-10-30",
            can_do=True,
            will_do=True,
            feels_bad=False,
        )
        # Mild knee flare: squat pattern is a direct knee link, so
        # the exported ceiling fact is the direct ceiling. Entered
        # before the export date (known-as-of semantics).
        conn.execute(
            "INSERT INTO symptom_log (logged_on, timing, region, level, created_at) "
            "VALUES ('2026-11-01', 'pre_session', 'knee', 1, "
            "'2026-11-01T09:00:00Z')"
        )
        conn.commit()
        settings_profile.save(
            conn,
            set_values=OVERRIDES,
            effective_from="2026-01-01",
            guard_confirmed=True,
            reason="synthetic override",
        )
        document = rust_export.build_document(
            conn, for_date=FOR_DATE, session_type="squat"
        )
    finally:
        store.close()
    exported = document["settings"]["load_adjustment"]
    assert exported["factor_bands"] == OVERRIDES["load_adjustment.factor_bands"]
    assert exported["rir_cap"] == 3
    assert exported["lift_weights"] == {"e1rm": 0.3, "rir": 0.1, "vbt": 0.25}
    assert exported["lift_trigger_threshold"] == -0.2
    assert exported["lift_corroborating"] == ["vbt"]
    # Profile ceiling values travel in the safety policy; the
    # per-lift ceiling is core-derived (schema v19).
    assert document["safety"]["load_ceiling"]["direct"] == 0.4
    assert document["safety"]["load_ceiling"]["indirect"] == 0.55
    prepared = rust_validity.prepare_document(document)
    main = next(slot for slot in prepared["slots"] if slot["id"] == "squat_main")
    ssb = next(c for c in main["candidates"] if c["exercise_id"] == "ssb_squat")
    assert ssb["load_adjustment"]["injury_ceiling"] == 0.4


STRUCTURAL_OVERRIDES = {
    "injuries.load_ceiling.excluded_regions": ["low_back", "knee"],
    "injuries.flare_severity.mild_max_level": 2,
    "injuries.flare_severity.full_min_level": 3,
    "injuries.policy.back_flare_region": "shoulder",
}


def test_structural_injury_keys_registered_with_yaml_defaults() -> None:
    """Issue #98 PR 2 structural keys: web-UI editable, YAML defaults."""
    injury = injury_signal.InjuryConfig.load()
    snap = settings_registry.snapshot()
    expected = {
        "injuries.load_ceiling.excluded_regions": list(
            injury.ceiling_excluded_regions
        ),
        "injuries.flare_severity.mild_max_level": injury.flare_mild_max_level,
        "injuries.flare_severity.full_min_level": injury.flare_full_min_level,
        "injuries.policy.back_flare_region": injury.back_flare_region,
    }
    for key, value in expected.items():
        definition = settings_registry.BY_KEY[key]
        assert definition.group == "Injuries", key
        assert definition.classification == "guarded_safety", key
        assert definition.source == "injuries.v1.yaml", key
        assert definition.description, key
        assert definition.default == value, key
        assert snap.get(key) == value, key
    assert set(
        settings_registry.BY_KEY["injuries.policy.back_flare_region"].choices
    ) == set(injury.regions)


def test_structural_injury_override_is_rust_core_only() -> None:
    """The structural overrides reach the Rust core, not flag-off Python."""
    bundle = load_config_bundle()
    features = settings_profile.features_from_documents(
        settings_profile.resolved_registry(STRUCTURAL_OVERRIDES),
        STRUCTURAL_OVERRIDES,
        bundle,
    )
    base = injury_signal.InjuryConfig.load()
    flag_off = features.injury_config(base)
    # The excluded-region override is shared; the flare boundary and
    # back-flare region stay at YAML values for the flag-off path.
    assert flag_off.ceiling_excluded_regions == ("low_back", "knee")
    assert flag_off.flare_mild_max_level == base.flare_mild_max_level
    assert flag_off.flare_full_min_level == base.flare_full_min_level
    assert flag_off.back_flare_region == base.back_flare_region
    assert [
        name for name, rule in flag_off.regions.items() if rule.back_flare_enabled
    ] == [base.back_flare_region]

    core = features.injury_config(base, include_structural_overrides=True)
    assert core.ceiling_excluded_regions == ("low_back", "knee")
    assert core.flare_mild_max_level == 2
    assert core.flare_full_min_level == 3
    assert core.back_flare_region == "shoulder"
    assert [
        name for name, rule in core.regions.items() if rule.back_flare_enabled
    ] == ["shoulder"]


def test_structural_injury_override_reaches_rust_export() -> None:
    """Flag-on: the exporter's safety policy carries the overrides."""
    store = db.Store(":memory:")
    try:
        conn = store.connection
        repositories.append_athlete_profile(
            conn, effective_from="2026-01-01", max_session_minutes=90
        )
        settings_profile.save(
            conn,
            set_values=STRUCTURAL_OVERRIDES,
            effective_from="2026-01-01",
            guard_confirmed=True,
            reason="synthetic structural override",
        )
        document = rust_export.build_document(
            conn, for_date=FOR_DATE, session_type="squat"
        )
    finally:
        store.close()
    policy = document["safety"]["flare_policy"]
    assert policy["mild_max_level"] == 2
    assert policy["full_min_level"] == 3
    assert policy["back_region"] == "shoulder"
    assert document["safety"]["load_ceiling"]["excluded_regions"] == [
        "low_back", "knee"
    ]


def test_structural_injury_save_validation() -> None:
    store = db.Store(":memory:")
    try:
        conn = store.connection
        with pytest.raises(ValueError, match="guarded"):
            settings_profile.save(
                conn,
                set_values={"injuries.policy.back_flare_region": "shoulder"},
                effective_from="2026-01-01",
            )
        with pytest.raises(ValueError, match="unconfigured regions"):
            settings_profile.save(
                conn,
                set_values={
                    "injuries.load_ceiling.excluded_regions": ["nope"]
                },
                effective_from="2026-01-01",
                guard_confirmed=True,
                reason="synthetic invalid region",
            )
        with pytest.raises(ValueError, match="no gap"):
            settings_profile.save(
                conn,
                set_values={
                    "injuries.flare_severity.mild_max_level": 1,
                    "injuries.flare_severity.full_min_level": 3,
                },
                effective_from="2026-01-01",
                guard_confirmed=True,
                reason="synthetic gapped boundary",
            )
        settings_profile.save(
            conn,
            set_values=STRUCTURAL_OVERRIDES,
            effective_from="2026-01-01",
            guard_confirmed=True,
            reason="synthetic structural override",
        )
        features = settings_profile.feature_settings(conn, FOR_DATE)
        assert features.injury_back_flare_region == "shoulder"
        assert features.injury_flare_mild_max_level == 2
    finally:
        store.close()
