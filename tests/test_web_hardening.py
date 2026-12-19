"""Cheap-wins hardening: journal logging and coded database-busy responses (#37)."""

from __future__ import annotations

import io
import logging
import sqlite3
import sys

from strength_coach.web import server as web_server


def test_root_logger_has_one_stream_handler_to_stderr():
    handlers = [
        handler for handler in logging.getLogger().handlers
        if getattr(handler, "_strength_coach_stream", False)
    ]
    assert len(handlers) == 1
    assert isinstance(handlers[0], logging.StreamHandler)
    assert handlers[0].stream is sys.stderr
    # INFO must not be filtered before reaching the handlers.
    assert logging.getLogger().level <= logging.INFO
    assert web_server.LOGGER.isEnabledFor(logging.INFO)


def test_exception_traceback_reaches_stream_handler():
    handler = next(
        handler for handler in logging.getLogger().handlers
        if getattr(handler, "_strength_coach_stream", False)
    )
    stream = io.StringIO()
    original, handler.stream = handler.stream, stream
    try:
        try:
            raise RuntimeError("boom-marker")
        except RuntimeError:
            web_server.LOGGER.exception("unhandled test marker")
    finally:
        handler.stream = original
    err = stream.getvalue()
    assert "unhandled test marker" in err
    assert "RuntimeError: boom-marker" in err
    assert "Traceback" in err


class _FakeHandler:
    """Drive Handler._unhandled without a socket: capture the JSON response."""

    path = "/api/ios/v1/prescriptions"

    def __init__(self):
        self.response = None

    def _json(self, status, payload, headers=None):
        self.response = (status, payload, headers)

    def _error(self, status, message, fields=None, code=None):
        payload = {"error": message}
        if code:
            payload["code"] = code
        self.response = (status, payload, None)

    _is_database_busy = staticmethod(web_server.Handler._is_database_busy)
    _database_busy = web_server.Handler._database_busy
    _unhandled = web_server.Handler._unhandled


def test_database_locked_is_coded_retryable_503():
    handler = _FakeHandler()
    handler._unhandled(sqlite3.OperationalError("database is locked"), "iOS POST x")
    status, payload, headers = handler.response
    assert status == 503
    assert payload["code"] == "database_busy"
    assert payload["retry_after_ms"] == 1000
    assert headers == {"Retry-After": "1"}


def test_database_busy_message_variant_is_503():
    handler = _FakeHandler()
    handler._unhandled(
        sqlite3.OperationalError("database table is busy"), "GET /api/today"
    )
    assert handler.response[0] == 503
    assert handler.response[1]["code"] == "database_busy"


def test_other_operational_errors_stay_500():
    handler = _FakeHandler()
    handler._unhandled(
        sqlite3.OperationalError("no such table: nope"), "iOS POST x"
    )
    status, payload, _headers = handler.response
    assert status == 500
    assert payload == {"error": "internal server error"}


def test_non_database_errors_stay_500():
    handler = _FakeHandler()
    handler._unhandled(RuntimeError("database is locked"), "iOS POST x")
    assert handler.response[0] == 500
