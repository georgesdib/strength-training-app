"""Long-running Rust resolver daemon and read-only deload adapter (#126).

Flag-on read-only surfaces (the programme header first) derive the
deload decision/preview from the Rust core instead of the Python
helpers in ``features.deload``. The exporter builds the narrow
deload-only document (``rust_export.build_deload_document``: only
the raw rows and resolved policy the derivation reads), a warm
``resolver-cli daemon`` process derives the facts over
newline-delimited JSON, and this adapter composes copy with the
existing ``features.deload`` composers.

Why a daemon: the header is a display path. Spawning a process
per render pays process start on every page load, and building a
full prescription document to answer a standing-state question
inherits prerequisites (session template, time target, candidate
pools) the answer does not read. The daemon is spawned once,
handshakes its protocol and document-schema versions, and then
answers derivations from the warm process. Prescription stays on
the separate one-shot CLI path, so a long selection search never
blocks the header and a header derivation never queues behind
one; the only serialisation is between read-only derivations
themselves, which take milliseconds.

Owner decisions this module encodes:

* **Fail clear, never fall back.** With ``rust_resolver.enabled``
  on, a missing binary, a stale binary (handshake protocol or
  schema mismatch), a daemon that crashes or times out twice, or
  a core rejection raises :class:`RustDaemonError` naming the
  remedy. The one-shot CLI and the Python helpers are not
  consulted as a rescue; flag-off display paths keep using the
  Python helpers unchanged.
* **Restart once, then fail clear.** A crash, timeout or broken
  stream mid-request kills the process, respawns it, re-handshakes
  and retries the request exactly once. A second transport
  failure raises. A typed core rejection is an answer, not a
  crash: it raises immediately without a restart, because
  restarting the same binary would reject the same document.
  A missing or stale binary likewise raises immediately — only
  rebuilding fixes it, and the next call after a rebuild spawns
  afresh (no failed state is latched).
* **No invented configuration.** The daemon is the binary
  ``rust_resolver.cli_path`` already names, bounded by the
  existing ``rust_resolver.timeout_seconds``; policy stays in the
  resolved YAML the exporter ships in the narrow document. This
  module adds no settings of its own.
* **Cache by input hash.** A derivation is a pure function of
  the narrow document, so results are cached in-process keyed by
  the hash of the exact document bytes (plus the binary path).
  Any change to schedule, symptoms, sets or policy changes the
  document and therefore the key — invalidation is automatic and
  there is no TTL to tune. The cache serves only a byte-identical
  document a verified daemon already derived in this process;
  it is bounded and holds no rows beyond the derived facts.

The daemon exits when its stdin closes, so it cannot outlive the
server process. Build/deploy: ``rust/README.md`` ("Read-only
deload daemon").

The ``deload.cache_warm`` scheduler job (daily 01:30
Europe/London, half an hour before the 02:00 plan
pre-generation; ``scheduling/jobs.py``) derives today's narrow
document through this same adapter flag-on, so the day's first
header render is a cache hit. It populates the cache only for
the exact current document: any symptom, history, profile,
settings, config or date change afterwards is a different hash
and re-derives, so the warm can never serve a stale result.
Flag-off the job is a no-op; flag-on a warm failure is recorded
on the job row with the scheduler's bounded backoff and the
header still fails clear on demand — no fallback either way.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import select
import sqlite3
import subprocess
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from strength_coach.features import deload as deload_feature

#: Daemon framing version this adapter speaks. Mechanism, not
#: policy: it names the request/response shapes and moves only
#: when they do (``rust/resolver-cli/src/main.rs``).
DAEMON_PROTOCOL = 1

#: Derived-fact cache bound. Mechanism, not policy: the header
#: re-derives on every render, and a handful of recent documents
#: (today, neighbouring dates, pre/post a logged session) covers
#: the working set; older entries are evicted least-recently-used.
_CACHE_LIMIT = 32

_REBUILD_HINT = (
    "build it with `cargo build --manifest-path rust/Cargo.toml "
    "--release --locked -p resolver-cli` on the host, fix "
    "rust_resolver.cli_path in Settings -> Resolver -> Rust "
    "resolver, or disable the Rust resolver there"
)


class RustDaemonError(RuntimeError):
    """The resolver daemon is missing, stale, broken or rejected input.

    ``code`` follows the prescribe error vocabulary
    (``prescribe/errors.py``) so machine boundaries classify it
    without parsing the message.
    """

    code = "input.dispatch"


class _TransportError(Exception):
    """The daemon stream broke: crash, timeout or desync.

    Internal: the manager restarts once on this, then converts a
    second failure to :class:`RustDaemonError`.
    """


def _expected_schema_version() -> int:
    # One definition: the exporter's document version. Imported
    # lazily so loading this module stays cheap for flag-off paths
    # that only need the error type.
    from strength_coach.prescribe import rust_export

    return int(rust_export.SCHEMA_VERSION)


class _Daemon:
    """One warm ``resolver-cli daemon`` process and its stream.

    Requests are serialised by the manager's lock; this class
    owns the pipe, the response buffer and the request ids.
    """

    def __init__(self, cli_path: str) -> None:
        self.cli_path = cli_path
        self._next_id = 1
        self._buffer = bytearray()
        try:
            self._process = subprocess.Popen(
                [cli_path, "daemon"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise RustDaemonError(
                f"rust resolver is enabled but the resolver CLI was "
                f"not found at {cli_path!r}; {_REBUILD_HINT}"
            ) from exc
        except PermissionError as exc:
            raise RustDaemonError(
                f"rust resolver CLI at {cli_path!r} is not executable; "
                f"{_REBUILD_HINT}"
            ) from exc
        except OSError as exc:
            raise RustDaemonError(
                f"rust resolver CLI at {cli_path!r} could not be run "
                f"({exc}); {_REBUILD_HINT}"
            ) from exc

    @property
    def alive(self) -> bool:
        return self._process.poll() is None

    def close(self) -> None:
        """Terminate the process; safe to call more than once."""
        process = self._process
        if process.poll() is None:
            try:
                if process.stdin is not None:
                    process.stdin.close()
            except OSError:
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for stream in (process.stdin, process.stdout):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass

    def _read_line(self, deadline: float) -> bytes:
        """One response line before ``deadline`` (monotonic)."""
        stdout = self._process.stdout
        assert stdout is not None  # PIPE above
        fd = stdout.fileno()
        while True:
            newline = self._buffer.find(b"\n")
            if newline >= 0:
                line = bytes(self._buffer[:newline])
                del self._buffer[: newline + 1]
                return line
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _TransportError("timed out waiting for the daemon")
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                raise _TransportError("timed out waiting for the daemon")
            chunk = os.read(fd, 65536)
            if not chunk:
                raise _TransportError(
                    "daemon closed its output "
                    f"(exit {self._process.poll()})"
                )
            self._buffer.extend(chunk)

    def request(
        self, op: str, timeout_seconds: float, document: Any = None
    ) -> Any:
        """One request/response round trip; returns the result.

        Raises :class:`_TransportError` when the stream breaks
        (the manager restarts once) and :class:`RustDaemonError`
        when the daemon answers with a typed rejection.
        """
        request_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"id": request_id, "op": op}
        if document is not None:
            payload["document"] = document
        line = json.dumps(payload, separators=(",", ":"), allow_nan=False)
        stdin = self._process.stdin
        assert stdin is not None  # PIPE above
        try:
            stdin.write(line.encode("utf-8") + b"\n")
            stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise _TransportError(f"daemon input broke ({exc})") from exc
        deadline = time.monotonic() + max(0.001, float(timeout_seconds))
        raw = self._read_line(deadline)
        try:
            response = json.loads(raw)
        except ValueError as exc:
            raise _TransportError(
                f"daemon returned unparseable output ({exc})"
            ) from exc
        if not isinstance(response, dict) or response.get("id") != request_id:
            raise _TransportError(
                "daemon response does not answer the request "
                f"(id {request_id}); the stream is desynchronised"
            )
        if response.get("ok") is True:
            return response.get("result")
        error = response.get("error") or {}
        detail = error.get("message") or error.get("code") or "rejected"
        raise RustDaemonError(
            f"resolver core rejected the deload document: {detail}"
        )

    def handshake(self, timeout_seconds: float) -> None:
        """Verify protocol + schema versions before trusting it.

        A stale binary — one predating the daemon mode, or built
        for another document schema — fails clear here with the
        rebuild step named. A transport failure during the
        handshake is the manager's restart-once case; a version
        mismatch is not, because respawning the same binary
        cannot change its answer.
        """
        result = self.request("hello", timeout_seconds)
        if not isinstance(result, dict):
            raise _TransportError("daemon handshake returned no result")
        protocol = result.get("protocol")
        schema = result.get("schema_version")
        operations = result.get("operations")
        if protocol != DAEMON_PROTOCOL or not (
            isinstance(operations, list) and "deload" in operations
        ):
            raise RustDaemonError(
                f"resolver CLI at {self.cli_path!r} speaks daemon "
                f"protocol {protocol!r} with operations "
                f"{operations!r}, but this server expects protocol "
                f"{DAEMON_PROTOCOL} with a deload operation; the "
                f"binary is stale — {_REBUILD_HINT}"
            )
        expected = _expected_schema_version()
        if schema != expected:
            raise RustDaemonError(
                f"resolver CLI at {self.cli_path!r} speaks document "
                f"schema v{schema} but the exporter writes "
                f"v{expected}; the binary is stale — {_REBUILD_HINT}"
            )


class _Manager:
    """The process-wide daemon, its lock and the result cache."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._daemon: _Daemon | None = None
        self._cache: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def shutdown(self) -> None:
        with self._lock:
            self._drop_daemon()
            self._cache.clear()

    def _drop_daemon(self) -> None:
        if self._daemon is not None:
            self._daemon.close()
            self._daemon = None

    def _spawn(self, cli_path: str, timeout_seconds: float) -> _Daemon:
        daemon = _Daemon(cli_path)
        try:
            daemon.handshake(timeout_seconds)
        except BaseException:
            daemon.close()
            raise
        self._daemon = daemon
        return daemon

    def derive(
        self, cli_path: str, timeout_seconds: float, document: dict[str, Any]
    ) -> dict[str, Any]:
        """Derived deload facts for one narrow document.

        Cache first (hash of the exact document bytes), then the
        warm daemon, restarting it once on a transport failure.
        Every other failure raises :class:`RustDaemonError`.
        """
        payload = json.dumps(
            document, separators=(",", ":"), sort_keys=True, allow_nan=False
        )
        cache_key = hashlib.sha256(
            cli_path.encode("utf-8") + b"\0" + payload.encode("utf-8")
        ).hexdigest()
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                self._cache.move_to_end(cache_key)
                return cached
            last_transport: _TransportError | None = None
            for _attempt in range(2):
                try:
                    daemon = self._daemon
                    if daemon is None or daemon.cli_path != cli_path:
                        self._drop_daemon()
                        daemon = self._spawn(cli_path, timeout_seconds)
                    result = daemon.request(
                        "deload", timeout_seconds, document=document
                    )
                except _TransportError as exc:
                    # Crash/timeout/desync: drop the process and
                    # retry exactly once on a fresh, re-handshaken
                    # daemon. Missing/stale binaries and typed
                    # rejections are RustDaemonError and propagate
                    # without a restart.
                    last_transport = exc
                    self._drop_daemon()
                    continue
                if not isinstance(result, dict):
                    last_transport = _TransportError(
                        "daemon returned a non-object deload result"
                    )
                    self._drop_daemon()
                    continue
                self._cache[cache_key] = result
                self._cache.move_to_end(cache_key)
                while len(self._cache) > _CACHE_LIMIT:
                    self._cache.popitem(last=False)
                return result
            raise RustDaemonError(
                f"rust resolver daemon at {cli_path!r} failed twice "
                f"({last_transport}); {_REBUILD_HINT}"
            )


_MANAGER = _Manager()
atexit.register(_MANAGER.shutdown)


def shutdown_daemon() -> None:
    """Stop the warm daemon and clear the cache (tests, shutdown)."""
    _MANAGER.shutdown()


@dataclass(frozen=True)
class DeloadPreview:
    """Core-derived deload facts with adapter-composed copy.

    ``applied`` is the decision in force under the presentation
    (accepted scheduled, else reactive); ``suggestion`` is a
    presentable scheduled event not applied; ``scheduled`` is the
    due/deferred scheduled event whether or not it is applied or
    suggested, so standing-state surfaces can report a dismissed
    or deferred event and its owner decision. ``evaluation`` is
    the adapter note shape (``status``/``failures``/...), the same
    shape the flag-off diagnostics carry.
    """

    applied: deload_feature.DeloadDecision | None
    suggestion: deload_feature.DeloadDecision | None
    scheduled: deload_feature.DeloadDecision | None
    evaluation: dict[str, Any]


def deload_preview(
    conn: sqlite3.Connection,
    on_date: str,
    *,
    presentation: str = "issuance",
) -> DeloadPreview:
    """Derive the deload decision/preview for ``on_date`` in the core.

    Builds the narrow deload-only document (no session template
    or candidate pools; the derivation reads the date, raw
    schedule/ledger rows, symptom rows, relevance-bounded working
    sets and resolved policy) and derives it through the warm
    daemon: no selection search runs and nothing is written.
    ``presentation`` is the adapter fact naming who asked
    (``features.deload.DELOAD_PRESENTATIONS``); standing-state
    surfaces use ``"issuance"`` without an issuance id, so a
    deferral in force is reported but not re-suggested.

    Every failure — missing/stale binary, daemon crash or timeout
    after one restart, exporter refusal, core input rejection —
    raises; there is no Python fallback. Callers reach here only
    with the Rust resolver enabled.
    """
    from strength_coach.prescribe import rust_export
    from strength_coach.prescribe.resolver_settings import ResolverSettings

    settings = ResolverSettings.load(conn, on_date)
    cli_path = str(settings.rust_cli_path or "").strip()
    if not cli_path:
        raise RustDaemonError(
            "rust resolver is enabled but rust_resolver.cli_path is "
            "empty; set it in Settings -> Resolver -> Rust resolver "
            "or disable the Rust resolver there"
        )
    document = rust_export.build_deload_document(
        conn,
        for_date=on_date,
        context=deload_feature.DeloadContext(presentation=presentation),
    )
    derived = _MANAGER.derive(
        cli_path, float(settings.rust_timeout_seconds), document
    )
    applied_raw = derived.get("applied")
    suggestion_raw = derived.get("suggestion")
    scheduled_raw = derived.get("scheduled")
    return DeloadPreview(
        applied=(
            deload_feature.decision_from_outcome(applied_raw)
            if isinstance(applied_raw, dict) else None
        ),
        suggestion=(
            deload_feature.suggestion_decision_from_outcome(suggestion_raw)
            if isinstance(suggestion_raw, dict) else None
        ),
        scheduled=(
            deload_feature.suggestion_decision_from_outcome(scheduled_raw)
            if isinstance(scheduled_raw, dict) else None
        ),
        evaluation=(
            deload_feature.evaluation_note_from_outcome(derived.get("evaluation"))
            or {"status": None, "failures": []}
        ),
    )
