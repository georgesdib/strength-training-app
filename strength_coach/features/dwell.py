"""Exercise dwell model: done-exposure counters, the dwell factor and the seeded draw.

The model and its worked examples live in docs/technical/methodology/DWELL-AND-ROTATION.md; the
policy decisions are DEC-RESOLVER-15 (exposure-based preference, superseding the deterministic
dwell of DEC-RESOLVER-02) and the seeded-ordering decision of issue #113 stage 3.

In short:

* One mutable counter per exercise (exercise_dwell_state), incremented once per completed
  training day that contains at least one working set of that lift -- so an accessory use of
  the same exercise counts too. When the counter reaches the dwell target it resets to 0.
* The selection factor is f(c) = 1 - exp(-c / tau). f(0) = 0 (a lift that has never been done
  is unattractive) and f is close to 1 for any lift in the current cycle, so the model keeps
  an incumbent sticky without making the counter a hard pin. f(c >= target) is never scored:
  the lift is excluded from automatic selection (reachable only after the target is lowered or
  a counter is edited) and the next completion resets it.
* Ordering is algorithm-owned and seeded (issue #113 stage 3): hard eligibility, then
  structural pattern class, then the dwell cap, then a seeded weighted draw within the class
  (weight ``exploration_floor + f(count)``, the slot's last choice folded by
  ``1 - probability``). No candidate order lives in configuration, and the draw for one
  candidate is keyed only by (session seed, unit/slot id, exercise id), so adding or removing
  a collection member never reshuffles the other candidates' draws. Canonical exercise id is
  only the final exact-tie fallback. The same hash construction is implemented in the Rust
  core (``rust/resolver-core/src/dwell.rs``), so a pinned seed means the same draw on both
  prescription paths.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterable, Mapping, Sequence


def factor(count: int, tau: float) -> float:
    """Dwell factor for a done-exposure count: 0 at 0, saturating to 1.

    tau is the exposure scale in the exponent. A missing or non-positive tau is read as
    "saturate immediately" rather than dividing by zero; the settings registry keeps it positive.
    """
    if count <= 0:
        return 0.0
    if tau <= 0:
        return 1.0
    return max(0.0, min(1.0, 1.0 - math.exp(-float(count) / float(tau))))


# --- Seeded ordering primitives (issue #113 stage 3) -------------------------
#
# Mechanism, not policy: the FNV-1a/SplitMix64 constants and the framing below
# are the shared hash construction both prescription paths implement, stated
# once here and once in rust/resolver-core/src/dwell.rs. They are deliberately
# not YAML: a configurable hash would let config change arithmetic identity
# (which draw a candidate gets) without changing any policy value. The policy
# inputs are the seed's provenance (override/stored/entropy) and the dwell
# weights, which stay in settings/YAML.

_MASK64 = (1 << 64) - 1
_FNV_OFFSET = 0xCBF29CE484222325
_FNV_PRIME = 0x100000001B3


def _hash64(domain: str, seed: int, parts: Iterable[str]) -> int:
    """FNV-1a over the framed parts, finished with the SplitMix64 finaliser.

    Framing is unambiguous: the domain tag, the seed as eight little-endian
    bytes, then each part UTF-8 encoded and NUL-terminated, so no two
    distinct (domain, seed, parts) tuples can frame to the same byte string.
    """
    state = _FNV_OFFSET

    def feed(data: bytes) -> None:
        nonlocal state
        for byte in data:
            state ^= byte
            state = (state * _FNV_PRIME) & _MASK64

    feed(domain.encode("utf-8"))
    feed(b"\x00")
    feed((int(seed) & _MASK64).to_bytes(8, "little"))
    for part in parts:
        feed(str(part).encode("utf-8"))
        feed(b"\x00")
    # SplitMix64 finaliser: avalanches the FNV state so nearby ids and seeds
    # draw independently.
    state = (state + 0x9E3779B97F4A7C15) & _MASK64
    state = ((state ^ (state >> 30)) * 0xBF58476D1CE4E5B9) & _MASK64
    state = ((state ^ (state >> 27)) * 0x94D049BB133111EB) & _MASK64
    return state ^ (state >> 31)


def candidate_unit(*, seed: int, unit_id: str, exercise_id: str) -> float:
    """Candidate-stable seeded draw in (0, 1] for one candidate of one unit.

    Keyed only by (seed, unit/slot id, exercise id): the draw does not depend
    on the candidate's position in any pool, on which other candidates are
    present, or on the date/session type, so collection edits never reshuffle
    surviving candidates and a stored seed replays the same ordering.
    """
    bits = _hash64("dwell-draw-v1", seed, (unit_id, exercise_id)) >> 11
    return min(1.0, (bits + 1) / float(1 << 53))


def weighted_key(
    *,
    seed: int,
    unit_id: str,
    exercise_id: str,
    count: int,
    tau: float,
    exploration_floor: float,
    probability: float,
    last_choice: bool,
) -> tuple[float, float]:
    """``(weight, draw_key)`` for one candidate: Efraimidis-Spirakis sampling.

    Weight is ``exploration_floor + f(count)`` with the last choice folded by
    ``1 - probability`` (a continuous fold, never a removal: at probability 1
    the last choice's weight is 0 and it ranks last in its class but stays
    reachable). The draw key is ``u ** (1 / weight)``, higher first, so the
    chance of ranking first within a class is proportional to weight. A zero
    weight keys at exactly 0.
    """
    weight = float(exploration_floor) + factor(int(count), float(tau))
    if last_choice:
        weight *= 1.0 - min(1.0, max(0.0, float(probability)))
    if weight <= 0.0:
        return weight, 0.0
    unit = candidate_unit(seed=seed, unit_id=unit_id, exercise_id=exercise_id)
    return weight, unit ** (1.0 / weight)


def order_pool(
    candidates: Sequence[str],
    *,
    seed: int,
    unit_id: str,
    patterns: Mapping[str, str | None],
    counts: Mapping[str, int],
    last_used: Mapping[str, str],
    tau: float,
    exploration_floor: float,
    probability: float,
    last_choice_hint: str | None = None,
) -> list[str]:
    """Order one eligible pool by structural class, then the seeded weighted draw.

    Structural classes (taxonomy patterns) with at least one known-history
    candidate come first, then pattern name; the draw never moves a candidate
    across a class, so dwell cannot override structure or coverage. Within a
    class, known-history candidates precede never-done ones (a structural
    feasibility guard: a bounded beam/budget must reach loadable, evaluable
    assignments before exploring unknown lifts), then candidates sort by draw
    key descending, canonical exercise id only on an exact key tie. The last choice is the most recently used candidate
    (ties keep the canonical-smallest id), else ``last_choice_hint`` when it
    is in the pool; its weight is folded, never removed. Input order is
    irrelevant: permuting ``candidates`` returns the same ordering.
    """
    pool = list(dict.fromkeys(candidates))
    last_choice: str | None = None
    dated = [exercise_id for exercise_id in pool if exercise_id in last_used]
    if dated:
        latest = max(last_used[exercise_id] for exercise_id in dated)
        last_choice = min(
            exercise_id for exercise_id in dated if last_used[exercise_id] == latest
        )
    elif last_choice_hint in pool:
        last_choice = last_choice_hint

    classes: dict[str, list[str]] = {}
    for exercise_id in pool:
        classes.setdefault(patterns.get(exercise_id) or "", []).append(exercise_id)

    def class_key(pattern: str) -> tuple[int, str]:
        has_history = any(exercise_id in last_used for exercise_id in classes[pattern])
        return (0 if has_history else 1, pattern)

    ordered: list[str] = []
    for pattern in sorted(classes, key=class_key):
        keyed = [
            (
                weighted_key(
                    seed=seed,
                    unit_id=unit_id,
                    exercise_id=exercise_id,
                    count=int(counts.get(exercise_id, 0)),
                    tau=tau,
                    exploration_floor=exploration_floor,
                    probability=probability,
                    last_choice=exercise_id == last_choice,
                )[1],
                exercise_id,
            )
            for exercise_id in classes[pattern]
        ]
        keyed.sort(
            key=lambda item: (
                0 if item[1] in last_used else 1,
                -item[0],
                item[1],
            )
        )
        ordered.extend(exercise_id for _key, exercise_id in keyed)
    return ordered


def ordering_entries(
    ordered: Sequence[str],
    *,
    seed: int,
    unit_id: str,
    patterns: Mapping[str, str | None],
    counts: Mapping[str, int],
    last_used: Mapping[str, str],
    tau: float,
    exploration_floor: float,
    probability: float,
    last_choice_hint: str | None = None,
) -> list[dict[str, object]]:
    """Diagnostics rows for one ordered pool: weight, draw key, rank, last choice.

    The rows make a stored ordering reconstructible from the snapshot seed
    without re-reading the counters that produced it.
    """
    pool = list(ordered)
    dated = [exercise_id for exercise_id in pool if exercise_id in last_used]
    if dated:
        latest = max(last_used[exercise_id] for exercise_id in dated)
        last_choice: str | None = min(
            exercise_id for exercise_id in dated if last_used[exercise_id] == latest
        )
    elif last_choice_hint in pool:
        last_choice = last_choice_hint
    else:
        last_choice = None
    entries: list[dict[str, object]] = []
    for rank, exercise_id in enumerate(pool):
        weight, key = weighted_key(
            seed=seed,
            unit_id=unit_id,
            exercise_id=exercise_id,
            count=int(counts.get(exercise_id, 0)),
            tau=tau,
            exploration_floor=exploration_floor,
            probability=probability,
            last_choice=exercise_id == last_choice,
        )
        entries.append(
            {
                "exercise_id": exercise_id,
                "pattern": patterns.get(exercise_id),
                "dwell_count": int(counts.get(exercise_id, 0)),
                "weight": weight,
                "draw_key": key,
                "last_choice": exercise_id == last_choice,
                "rank": rank,
            }
        )
    return entries


def assignment_tie_key(
    *, seed: int, assignment: Iterable[tuple[str, str]]
) -> int:
    """Seeded tie-break key for one complete (or partial) assignment.

    Hash of the seed and the canonical assignment signature (``slot=exercise``
    pairs sorted by slot, then exercise), so the key is independent of the
    order the search happened to visit the slots in. Smaller wins; canonical
    assignment order is only the fallback after an exact hash tie.
    """
    signature = "\x1f".join(
        f"{slot_id}={exercise_id}"
        for slot_id, exercise_id in sorted(assignment)
    )
    return _hash64("assignment-tie-v1", seed, (signature,))


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    """The current cycle counter for every exercise that has one."""
    return {
        str(row["exercise_id"]): int(row["done_count"])
        for row in conn.execute(
            "SELECT exercise_id, done_count FROM exercise_dwell_state"
        )
    }


def _upsert(conn: sqlite3.Connection, exercise_id: str, count: int) -> None:
    conn.execute(
        """
        INSERT INTO exercise_dwell_state (exercise_id, done_count, updated_at)
        VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        ON CONFLICT(exercise_id) DO UPDATE
           SET done_count = excluded.done_count, updated_at = excluded.updated_at
        """,
        (str(exercise_id), int(count)),
    )


def done_exercises(
    conn: sqlite3.Connection, *, session_id: str, for_date: str
) -> set[str]:
    """Exercises with a working set in this session that had none earlier the same day.

    clean_set is written by the completion path in the same transaction, so this is the
    authoritative "done" record. The same-day check keeps the counter a count of training
    days, not of sessions: a second workout on one date does not advance an exercise twice.
    """
    rows = conn.execute(
        "SELECT DISTINCT exercise_id FROM clean_set"
        " WHERE session_id = ? AND is_working_set = 1",
        (str(session_id),),
    ).fetchall()
    done: set[str] = set()
    for row in rows:
        exercise_id = str(row["exercise_id"])
        prior = conn.execute(
            "SELECT 1 FROM clean_set"
            " WHERE occurred_on = ? AND exercise_id = ? AND is_working_set = 1"
            "   AND session_id <> ? LIMIT 1",
            (str(for_date), exercise_id, str(session_id)),
        ).fetchone()
        if prior is None:
            done.add(exercise_id)
    return done


def record_completion(
    conn: sqlite3.Connection, *, session_id: str, for_date: str, target: int
) -> int:
    """Advance the counters for one completed workout; return how many advanced.

    A completion that reaches the target wraps to 0, so the lift re-enters the pool at the
    least attractive end of the factor rather than staying at the cap. Idempotency is owned by
    the caller: workout completion runs this once, inside the completion transaction.
    """
    target = max(1, int(target))
    advanced = 0
    for exercise_id in sorted(done_exercises(conn, session_id=session_id, for_date=for_date)):
        row = conn.execute(
            "SELECT done_count FROM exercise_dwell_state WHERE exercise_id = ?",
            (exercise_id,),
        ).fetchone()
        count = (int(row["done_count"]) if row is not None else 0) + 1
        if count >= target:
            count = 0
        _upsert(conn, exercise_id, count)
        advanced += 1
    return advanced


def set_count(conn: sqlite3.Connection, exercise_id: str, count: int) -> None:
    """Set one counter directly (the Settings -> Resolver dwell panel)."""
    _upsert(conn, str(exercise_id), max(0, int(count)))


def reconcile(conn: sqlite3.Connection, target: int) -> int:
    """Zero counters that the new target has left at or above the cap; return how many.

    Called when the dwell target changes (and available for a manual repair). Without it a
    lowered target would strand every over-cap lift outside automatic selection until its next
    completion.
    """
    target = max(1, int(target))
    rows = conn.execute(
        "SELECT exercise_id FROM exercise_dwell_state WHERE done_count >= ?",
        (target,),
    ).fetchall()
    for row in rows:
        _upsert(conn, str(row["exercise_id"]), 0)
    return len(rows)
