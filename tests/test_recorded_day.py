"""A stored UTC stamp is judged by the local day the session is dated with."""

from __future__ import annotations

import time

import pytest

from strength_coach.store import queries


@pytest.fixture
def west_of_utc(monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_an_evening_reading_belongs_to_that_evening(west_of_utc):
    # 21:00 on the 14th in New York, already the 15th in UTC.
    assert queries.recorded_day("2024-01-15T02:00:00.000Z") == "2024-01-14"
