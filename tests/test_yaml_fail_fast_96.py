"""YAML-authoritative fail-fast audit (issue #96, PRs A+B+C).

Every policy key the Rust core now owns arithmetic for must come
from YAML on both paths: flag-off Python and flag-on exporter/core.
No code default/literal may remain for those keys, and a missing
key fails fast instead of defaulting. Synthetic documents only.
"""

from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from strength_coach import core_config, settings_registry
from strength_coach.domain.load_adjustment import LoadAdjustmentConfig
from strength_coach.features import deload as deload_feature
from strength_coach.features import exposure as exposure_feature
from strength_coach.features import injury_signal
from strength_coach.features import volume as volume_feature
from strength_coach.prescribe import rust_export
from strength_coach.prescribe.gather import load_config_bundle
from strength_coach.prescribe.store_view import StoreView
from strength_coach.rules import registry as rules_registry
from strength_coach.store import db, repositories
from strength_coach.utils import paths


def _thaw(value):
    """Bundle documents are frozen (mappingproxy/tuples); thaw to mutate."""
    from collections.abc import Mapping

    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(item) for item in value]
    return value


@pytest.fixture
def config_folder(tmp_path, monkeypatch):
    """A copy of the shipped configuration that a test may break."""
    shutil.copytree(
        paths.config_dir(), tmp_path / "config",
        ignore=shutil.ignore_patterns("*.local.yaml"),
    )
    monkeypatch.setattr(paths, "config_dir", lambda *parts: (tmp_path / "config").joinpath(*parts))
    return tmp_path / "config"


def _core_refuses(folder: Path, name: str, mutate, match: str) -> None:
    """The core names the missing key, so no reader gets a policy without it."""
    document = yaml.safe_load((folder / name).read_text(encoding="utf-8"))
    mutate(document)
    (folder / name).write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    with pytest.raises(core_config.CoreConfigError, match=match):
        assert core_config.for_overrides().policies


def test_primary_rir_cap_missing_fails_both_paths(config_folder) -> None:
    # Flag-off: the deload config document itself.
    document = _thaw(load_config_bundle().deload)
    del document["prescription"]["primary_rir_cap"]
    with pytest.raises(ValueError, match=r"prescription\.primary_rir_cap"):
        deload_feature.DeloadConfig.from_document(document)
    with pytest.raises(ValueError, match=r"prescription\."):
        deload_feature.DeloadConfig.from_document(None)
    # Registry default derives from YAML, not a literal.
    assert settings_registry.BY_KEY[
        "deload.prescription.primary_rir_cap"
    ].default == deload_feature.DeloadConfig.load().primary_rir_cap
    _core_refuses(
        config_folder, "deload.v1.yaml", lambda doc: doc["prescription"].pop("primary_rir_cap"),
        r"prescription\.primary_rir_cap",
    )


def test_load_adjustment_weights_and_corroborating_fail_fast(config_folder) -> None:
    bundle = load_config_bundle()
    thresholds = _thaw(bundle.thresholds)
    del thresholds["load_adjustment"]["lift"]["weights"]["vbt"]
    with pytest.raises(ValueError, match=r"weights\.vbt"):
        LoadAdjustmentConfig.from_document(thresholds)
    thresholds = _thaw(bundle.thresholds)
    thresholds["load_adjustment"]["lift"]["corroborating"] = []
    with pytest.raises(ValueError, match="corroborating"):
        LoadAdjustmentConfig.from_document(thresholds)
    _core_refuses(
        config_folder, "thresholds.v1.yaml",
        lambda doc: doc["load_adjustment"]["lift"]["weights"].pop("e1rm"), r"weights\.e1rm",
    )


def test_load_ceiling_missing_fails_both_paths() -> None:
    bundle = load_config_bundle()
    injuries = _thaw(bundle.injuries)
    del injuries["load_ceiling"]["direct"]
    with pytest.raises(
        injury_signal.InjuryConfigError, match=r"load_ceiling\.direct"
    ):
        injury_signal.InjuryConfig.from_document(injuries)
    # Missing file: ceilings are None (unknown), never a 1.0 default,
    # and asking for an active ceiling fails fast.
    from strength_coach.prescribe import load_guard

    empty = injury_signal.InjuryConfig.load("/nonexistent/injuries.v1.yaml")
    assert empty.ceiling_direct is None
    assert empty.ceiling_indirect is None
    with pytest.raises(injury_signal.InjuryConfigError, match="load_ceiling"):
        load_guard._ceiling(empty, injury_signal.STATUS_ACTIVE, 2)


def test_exposure_trim_guardrails_missing_fail_both_paths() -> None:
    bundle = load_config_bundle()
    exposure = _thaw(bundle.exposure_ratio)
    del exposure["trim"]["floor_sets"]
    with pytest.raises(ValueError, match=r"trim\.floor_sets"):
        exposure_feature.ExposureConfig.from_document(exposure)
    # Flag-on: the exporter trim facts parse the same document.
    store = db.Store(":memory:")
    try:
        repositories.append_athlete_profile(
            store.connection, effective_from="2026-01-01", max_session_minutes=90
        )
        view = StoreView.from_connection(store.connection, "2026-11-02")
        bad_view = replace(
            view, config=replace(view.config, exposure_ratio=exposure)
        )
        with pytest.raises(ValueError, match=r"trim\.floor_sets"):
            rust_export.build_document(
                store.connection,
                for_date="2026-11-02",
                session_type="squat",
                store=bad_view,
            )
    finally:
        store.close()


def test_volume_mrv_missing_fails_both_paths(config_folder) -> None:
    bundle = load_config_bundle()
    volume = _thaw(bundle.volume)
    del volume["apply_mrv_cap"]
    with pytest.raises(ValueError, match="apply_mrv_cap"):
        volume_feature.VolumeConfig.from_document(volume)
    volume = _thaw(bundle.volume)
    first = next(iter(volume["landmarks"]))
    del volume["landmarks"][first]["mrv"]
    with pytest.raises(ValueError, match=r"landmarks\..*\.mrv"):
        volume_feature.VolumeConfig.from_document(volume)
    # Registry defaults derive from YAML.
    cfg = volume_feature.VolumeConfig.load()
    assert settings_registry.BY_KEY["volume.apply_mrv_cap"].default == (
        cfg.apply_mrv_cap
    )
    assert settings_registry.BY_KEY["volume.landmarks.squat.mrv"].default == (
        cfg.landmarks["squat"][3]
    )
    _core_refuses(
        config_folder, "volume.v1.yaml", lambda doc: doc.pop("apply_mrv_cap"), "apply_mrv_cap",
    )


def test_spinal_params_missing_fail_fast(config_folder) -> None:
    from strength_coach.rules import load_document

    rule = load_document().rule("PRG-SPINE-001")
    for key in ("cap", "set_factors", "intensity_factors", "costs",
                "excluded_patterns"):
        params = {k: v for k, v in rule.params.items() if k != key}
        broken = replace(rule, params=params)
        with pytest.raises(ValueError, match=rf"PRG-SPINE-001\.params\.{key}"):
            rules_registry.spinal_params(broken)
    # The setting's default is the rule itself, so it fails too.
    def spine(doc):
        return next(row for row in doc["rules"] if row["id"] == "PRG-SPINE-001")

    rules = "rules/programme.v1.yaml"
    _core_refuses(config_folder, rules, lambda doc: spine(doc)["params"].pop("cap"), "cap")
    _core_refuses(
        config_folder, rules, lambda doc: doc["rules"].remove(spine(doc)), "PRG-SPINE-001",
    )


def test_technique_throttle_keys_missing_fail_both_paths() -> None:
    """PR C: technique YAML has no code default on either path."""
    from strength_coach.prescribe.technique_throttle import (
        TechniqueThrottleConfig,
    )

    bundle = load_config_bundle()
    for key in ("load_multiplier", "rir_floor", "rir_cap"):
        document = _thaw(bundle.technique_throttle)
        del document[key]
        # Flag-off Python config.
        with pytest.raises(ValueError, match=rf"missing required key: {key}"):
            TechniqueThrottleConfig.from_document(document)
        # Flag-on exporter parses the same document even when the
        # throttle is unrequested, so the missing key cannot hide.
        store = db.Store(":memory:")
        try:
            repositories.append_athlete_profile(
                store.connection,
                effective_from="2026-01-01",
                max_session_minutes=90,
            )
            view = StoreView.from_connection(store.connection, "2026-11-02")
            bad_view = replace(
                view,
                config=replace(view.config, technique_throttle=document),
            )
            with pytest.raises(
                ValueError, match=rf"missing required key: {key}"
            ):
                rust_export.build_document(
                    store.connection,
                    for_date="2026-11-02",
                    session_type="squat",
                    store=bad_view,
                )
        finally:
            store.close()
    # Invalid values fail fast too, never clamp to a literal.
    document = _thaw(bundle.technique_throttle)
    document["load_multiplier"] = 1.5
    with pytest.raises(ValueError, match="load_multiplier"):
        TechniqueThrottleConfig.from_document(document)
    document = _thaw(bundle.technique_throttle)
    document["rir_floor"] = 5
    document["rir_cap"] = 4
    with pytest.raises(ValueError, match="rir_floor"):
        TechniqueThrottleConfig.from_document(document)


def test_minimum_session_keys_missing_fail_both_paths() -> None:
    """PR C: minimum/time-fit YAML has no code default either path."""
    from strength_coach.prescribe.minimum_session import MinimumSessionConfig

    bundle = load_config_bundle()
    keys = (
        "targets_minutes",
        "default_target_minutes",
        "accessory_floor_sets",
        "main_lift_floor_sets",
        "set_seconds",
        "warmup_set_seconds",
        "pattern_history_days",
        "accessory_max_sets",
    )
    for key in keys:
        document = _thaw(bundle.minimum_session)
        del document[key]
        with pytest.raises(ValueError, match=rf"missing required key: {key}"):
            MinimumSessionConfig.from_document(document)
        store = db.Store(":memory:")
        try:
            repositories.append_athlete_profile(
                store.connection,
                effective_from="2026-01-01",
                max_session_minutes=90,
            )
            view = StoreView.from_connection(store.connection, "2026-11-02")
            bad_view = replace(
                view, config=replace(view.config, minimum_session=document)
            )
            with pytest.raises(
                ValueError, match=rf"missing required key: {key}"
            ):
                rust_export.build_document(
                    store.connection,
                    for_date="2026-11-02",
                    session_type="squat",
                    store=bad_view,
                )
        finally:
            store.close()
    # Default target outside the configured targets fails fast.
    document = _thaw(bundle.minimum_session)
    document["default_target_minutes"] = 50
    with pytest.raises(ValueError, match="default_target_minutes"):
        MinimumSessionConfig.from_document(document)
