"""Phase 6.1: watch device minting, epoch rotation and per-device access."""

# The shared HTTP fixture is intentionally imported from test_ios_api.
# ruff: noqa: F401, F811

from __future__ import annotations

import pytest
from test_ios_api import _one, _paired, _request, ios  # noqa: F401

from strength_coach import cli, ios_config
from strength_coach.store import db, ios_devices


def _phone(conn, device_id="phone-1"):
    conn.execute(
        "INSERT INTO ios_device (device_id, label, token_hash, created_at) "
        "VALUES (?, 'iPhone', ?, '2026-01-02T09:00:00+00:00')",
        (device_id, "hash-" + device_id),
    )
    conn.commit()


def _enabled(monkeypatch):
    monkeypatch.setattr(
        "strength_coach.web.server.ios_config.load_config",
        lambda: ios_config.IOSConfig(
            mutations_enabled=True,
            issued_plan_ttl_seconds=14400,
            receipt_retention_days=30,
            watch_enabled=True,
        ),
    )


def test_mint_watch_rotates_epoch_and_revokes_previous(tmp_path):
    conn = db.connect(tmp_path / "coach.db")
    try:
        db.migrate(conn)
        _phone(conn)
        first = ios_devices.mint_watch(conn, parent_device_id="phone-1", label="Watch")
        assert first["device"]["kind"] == "watch"
        assert first["device"]["parent_device_id"] == "phone-1"
        assert first["device"]["credential_epoch"] == 1
        assert first["replaced_device_id"] is None
        assert ios_devices.authenticate(conn, first["token"])["kind"] == "watch"

        second = ios_devices.mint_watch(conn, parent_device_id="phone-1")
        assert second["device"]["credential_epoch"] == 2
        assert second["replaced_device_id"] == first["device"]["device_id"]
        first_row = _one(tmp_path / "coach.db", "SELECT revoked_at FROM ios_device WHERE device_id = ?", (first["device"]["device_id"],))
        assert first_row["revoked_at"] is not None
        with pytest.raises(ios_devices.AuthError):
            ios_devices.authenticate(conn, first["token"])
    finally:
        conn.close()


def test_only_a_phone_can_mint_and_only_one_active_watch(tmp_path):
    conn = db.connect(tmp_path / "coach.db")
    try:
        db.migrate(conn)
        _phone(conn)
        watch = ios_devices.mint_watch(conn, parent_device_id="phone-1")
        with pytest.raises(ValueError, match="only an active phone"):
            ios_devices.mint_watch(conn, parent_device_id=watch["device"]["device_id"])
        rows = conn.execute(
            "SELECT device_id FROM ios_device WHERE kind = 'watch' AND revoked_at IS NULL"
        ).fetchall()
        assert [row["device_id"] for row in rows] == [watch["device"]["device_id"]]
    finally:
        conn.close()


def test_minting_is_enabled_by_default(ios):
    token, _ = _paired(ios)
    status, body = _request(
        ios["base"], "/api/ios/v1/devices/watch", method="POST", payload={"label": "Watch"},
        token=token,
    )
    assert status == 201, body
    assert body["device"]["kind"] == "watch"


def test_phone_mints_lists_and_revokes_a_watch(ios, monkeypatch):
    _enabled(monkeypatch)
    token, _ = _paired(ios)
    status, body = _request(
        ios["base"], "/api/ios/v1/devices/watch", method="POST", payload={"label": "Watch"},
        token=token,
    )
    assert status == 201, body
    watch_token = body["token"]
    watch_id = body["device"]["device_id"]
    assert body["device"]["credential_epoch"] == 1
    assert body["replaced_device_id"] is None

    status, devices = _request(ios["base"], "/api/ios/v1/devices", token=token)
    assert status == 200
    kinds = {d["device_id"]: d["kind"] for d in devices["devices"]}
    assert kinds[watch_id] == "watch"
    assert all("token_hash" not in d for d in devices["devices"])

    status, own = _request(ios["base"], "/api/ios/v1/devices", token=watch_token)
    assert status == 200
    assert [d["device_id"] for d in own["devices"]] == [watch_id]

    status, forbidden = _request(
        ios["base"], f"/api/ios/v1/devices/{watch_id}", method="DELETE", token=watch_token,
    )
    assert status == 200

    status, revoked = _request(
        ios["base"], "/api/ios/v1/devices", token=watch_token,
    )
    assert status == 403


def test_revoking_the_phone_revokes_its_active_child_watch(ios, monkeypatch):
    _enabled(monkeypatch)
    token, phone = _paired(ios)
    _, minted = _request(
        ios["base"], "/api/ios/v1/devices/watch", method="POST", payload={"label": "Watch"},
        token=token,
    )
    watch_id = minted["device"]["device_id"]

    status, revoked = _request(
        ios["base"], f"/api/ios/v1/devices/{phone['device_id']}", method="DELETE", token=token,
    )
    assert status == 200, revoked
    assert revoked["revoked_watch_ids"] == [watch_id]

    watch_row = _one(
        ios["path"],
        "SELECT revoked_at FROM ios_device WHERE device_id = ?",
        (watch_id,),
    )
    assert watch_row["revoked_at"] is not None
    status, _ = _request(ios["base"], "/api/ios/v1/devices", token=minted["token"])
    assert status == 403


def test_phone_revocation_is_idempotent_and_watch_revoke_does_not_revoke_phone(
    ios, monkeypatch
):
    _enabled(monkeypatch)
    token, phone = _paired(ios)
    _, minted = _request(
        ios["base"], "/api/ios/v1/devices/watch", method="POST", payload={"label": "Watch"},
        token=token,
    )
    watch_id = minted["device"]["device_id"]

    first = _request(
        ios["base"], f"/api/ios/v1/devices/{phone['device_id']}", method="DELETE", token=token,
    )
    assert first[0] == 200
    assert first[1]["revoked_watch_ids"] == [watch_id]

    # Revoking the watch itself leaves the phone usable and active.
    token2, phone2 = _paired(ios)
    _, minted2 = _request(
        ios["base"], "/api/ios/v1/devices/watch", method="POST", payload={"label": "Watch 2"},
        token=token2,
    )
    status, _ = _request(
        ios["base"], f"/api/ios/v1/devices/{minted2['device']['device_id']}",
        method="DELETE", token=token2,
    )
    assert status == 200
    status, devices = _request(ios["base"], "/api/ios/v1/devices", token=token2)
    assert status == 200
    assert phone2["device_id"] in {d["device_id"] for d in devices["devices"]}


def test_cross_parent_watch_revocation_is_rejected(ios, monkeypatch):
    _enabled(monkeypatch)
    token_a, _ = _paired(ios)
    _, watch_a = _request(
        ios["base"], "/api/ios/v1/devices/watch", method="POST", payload={"label": "A"},
        token=token_a,
    )
    token_b, _ = _paired(ios)
    _, watch_b = _request(
        ios["base"], "/api/ios/v1/devices/watch", method="POST", payload={"label": "B"},
        token=token_b,
    )
    status, _ = _request(
        ios["base"], f"/api/ios/v1/devices/{watch_b['device']['device_id']}",
        method="DELETE", token=token_a,
    )
    assert status == 403
    assert _one(
        ios["path"], "SELECT revoked_at FROM ios_device WHERE device_id = ?",
        (watch_b["device"]["device_id"],),
    )["revoked_at"] is None


def test_cli_phone_revocation_reports_cascaded_watch(tmp_path, capsys):
    path = tmp_path / "cli-watch.db"
    store = db.Store(path)
    try:
        minted = ios_devices.mint_pairing_code(store.connection, ttl_seconds=300)
        phone = ios_devices.pair(
            store.connection, code=minted["code"], label="iPhone",
        )
        watch = ios_devices.mint_watch(
            store.connection, parent_device_id=phone["device"]["device_id"], label="Watch",
        )
    finally:
        store.close()

    assert cli.main([
        "--db", str(path), "ios", "revoke", phone["device"]["device_id"],
    ]) == 0
    out = capsys.readouterr().out
    assert "revoked watches:" in out
    assert watch["device"]["device_id"] in out

    assert cli.main([
        "--db", str(path), "ios", "revoke", phone["device"]["device_id"],
    ]) == 0
    out = capsys.readouterr().out
    assert "already revoked:" in out


def test_a_watch_cannot_mint_or_revoke_the_phone(ios, monkeypatch):
    _enabled(monkeypatch)
    token, _ = _paired(ios)
    _, minted = _request(
        ios["base"], "/api/ios/v1/devices/watch", method="POST", payload={"label": "Watch"},
        token=token,
    )
    watch_token = minted["token"]
    status, _ = _request(
        ios["base"], "/api/ios/v1/devices/watch", method="POST", payload={"label": "Another"},
        token=watch_token,
    )
    assert status == 403
    status, _ = _request(
        ios["base"], "/api/ios/v1/devices/" + _one(
            ios["path"], "SELECT device_id FROM ios_device WHERE kind = 'phone'"
        )["device_id"],
        method="DELETE", token=watch_token,
    )
    assert status == 403


def test_mint_watch_with_idempotency_key_replays_instead_of_reminting(ios, monkeypatch):
    _enabled(monkeypatch)
    token, _ = _paired(ios)
    key = "0123456789abcdef0123456789abcdef"
    headers = {"Idempotency-Key": key}
    status, first = _request(
        ios["base"], "/api/ios/v1/devices/watch", method="POST",
        payload={"label": "Watch"}, token=token, headers=headers,
    )
    assert status == 201, first
    # A lost 201 retried with the same key replays the original credential instead of
    # revoking it and minting a replacement.
    status, replay = _request(
        ios["base"], "/api/ios/v1/devices/watch", method="POST",
        payload={"label": "Watch"}, token=token, headers=headers,
    )
    assert status == 201, replay
    assert replay == first
    assert replay["device"]["credential_epoch"] == first["device"]["credential_epoch"]
    assert _one(
        ios["path"],
        "SELECT revoked_at FROM ios_device WHERE device_id = ?",
        (first["device"]["device_id"],),
    )["revoked_at"] is None
    # Same key, different body is the usual idempotency conflict.
    status, conflict = _request(
        ios["base"], "/api/ios/v1/devices/watch", method="POST",
        payload={"label": "Other"}, token=token, headers=headers,
    )
    assert status == 409, conflict
    assert conflict["code"] == "idempotency_conflict"
    # A different key is a deliberate re-mint: new watch, epoch advances.
    status, second = _request(
        ios["base"], "/api/ios/v1/devices/watch", method="POST",
        payload={"label": "Watch"}, token=token,
        headers={"Idempotency-Key": "fedcba9876543210fedcba9876543210"},
    )
    assert status == 201, second
    assert second["device"]["device_id"] != first["device"]["device_id"]
    assert second["device"]["credential_epoch"] == first["device"]["credential_epoch"] + 1
    assert second["replaced_device_id"] == first["device"]["device_id"]
