"""7a settings registry contract and config snapshot."""

from __future__ import annotations

from pathlib import Path

from strength_coach import settings_registry


def test_registry_keys_are_unique_and_classified():
    keys = [setting.key for setting in settings_registry.SETTINGS]
    assert len(keys) == len(set(keys))
    assert all(setting.classification in settings_registry.CLASSES
               for setting in settings_registry.SETTINGS)
    assert len(keys) == len(settings_registry.BY_KEY)
    # 164 after the under-MEV ceilings moved out: shared main-lift
    # permission replaces the old under-MEV flag, and budget ceilings
    # stay budget-specific; the panel renders groups generically, so this
    # count is the guard that a new setting reaches the UI.
    assert len(keys) == 164
    load_adjustment = [
        setting for setting in settings_registry.SETTINGS
        if setting.group == "Load adjustment"
    ]
    assert len(load_adjustment) == 13


def test_registry_sources_exist():
    base = Path("config")
    for setting in settings_registry.SETTINGS:
        assert (base / setting.source).exists(), setting.key


def test_snapshot_matches_every_definition_and_validates():
    snap = settings_registry.snapshot()
    assert set(snap.values) == set(settings_registry.BY_KEY)
    for setting in settings_registry.SETTINGS:
        setting.validate(snap.get(setting.key))
    assert snap.get("deload.reactive.consecutive_weeks") == 2
    assert snap.get("deload.reactive.consecutive_flares") == 2
    assert snap.get("e1rm.source") in ("best_usable", "median", "most_recent")
    assert snap.get("volume.landmarks.squat.mev") == 6.0
    assert snap.get("volume.top_up.allow_main_top_up") is True
    assert snap.get("volume.landmarks.hinge.mev") == 4.0
    assert "knee_flexion" in settings_registry.LANDMARK_GROUPS
    assert "hip_extension" in settings_registry.LANDMARK_GROUPS
    assert snap.get("volume.landmarks.knee_flexion.mev") == 3.0
    assert snap.get("volume.landmarks.hip_extension.mev") == 3.0
    assert snap.get("cardio.max_hr_bpm") == 200


def test_rust_resolver_node_budget_setting_and_ui_section() -> None:
    from strength_coach import settings_registry

    setting = next(
        s for s in settings_registry.SETTINGS
        if s.key == "rust_resolver.node_budget"
    )
    assert setting.group == "Rust resolver"
    assert setting.kind == "int"
    assert setting.default == 250_000
    assert setting.minimum == 1000
    assert setting.maximum == 5_000_000
    root = Path(__file__).resolve().parents[1]
    html = (root / "strength_coach/web/static/index.html").read_text(
        encoding="utf-8"
    )
    assert "<h3>Rust resolver</h3>" in html
    assert 'id="settings-rust-resolver-fields"' in html
    js = (root / "strength_coach/web/static/settings.js").read_text(
        encoding="utf-8"
    )
    assert '"Rust resolver"' in js
