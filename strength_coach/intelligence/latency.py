"""Measured latency metadata for the MCP tool catalogue.

The values come from the extended HTTP benchmark on the ODROID (2026-12-05): the production
database (384 sessions / 8,119 sets / 1,018 readiness days), 12 measured requests and 3 warm-ups
per capability, real Streamable HTTP transport against a temporary high-rate-limit instance.
They are historical measurements, not runtime guarantees.

This module is the single source for the numbers used in tool descriptions. Update it only with a
new measured run; never copy the values into another component.
"""

from __future__ import annotations

MEASURED_ON = "2026-12-05"
SOURCE = (
    "ODROID, production database (384 sessions, 8,119 sets, 1,018 readiness days), "
    "real MCP HTTP, 12 measured requests and 3 warm-ups per capability"
)

#: capability name -> (p95 in milliseconds over the transport named below, classification)
MEASURED: dict[str, tuple[int, str]] = {
    "get_exercise_progression": (44, "fast"),
    "get_prescription": (41, "fast"),
    "get_vbt_analysis": (119, "fast"),
    "get_adherence_analysis": (221, "fast"),
    "compare_training_periods": (88, "fast"),
    "get_readiness_history": (421, "fast"),
    "get_programme_block_summary": (130, "fast"),
    "get_training_overview": (536, "slow"),
    "get_session_details": (5439, "very_slow"),
    "get_weekly_review": (896, "slow"),
    "get_longevity_assessment": (382, "slow"),
}

#: Capabilities whose figure comes from a different run than SOURCE.
PROVISIONAL: dict[str, str] = {}

#: Registered capabilities deliberately not exposed as MCP tools. They have no measured MCP
#: latency because they cannot be called over that transport; the reason is recorded so the
#: omission is a decision rather than a forgotten wrapper.
NO_MCP_TOOL: dict[str, str] = {
    "get_session_review_facts": (
        "health-class session review facts; the web review endpoint owns the explicit consent "
        "surface, so the capability is not offered over MCP"
    ),
}

#: Entries measured outside the HTTP benchmark: name -> (date, how it was measured).
#: Kept separate so the tool description never calls an in-process figure an HTTP one.
DIRECT: dict[str, tuple[str, str]] = {
    "get_longevity_assessment": (
        "2026-12-05",
        "in-process capability service on the ODROID, production database "
        "(384 sessions, 231 MB), 12 measured requests after 3 warm-ups; not an MCP HTTP measurement",
    ),
}

_GUIDANCE = {
    "fast": "Prefer this capability when it supplies sufficient evidence.",
    "slow": (
        "Invoke it when its additional evidence is materially useful, and avoid repeated calls "
        "in one task."
    ),
    "very_slow": (
        "Use it only when its full evidence is needed; avoid repeated calls and consider whether a "
        "narrower or faster capability answers the question first."
    ),
}


def classification(name: str) -> str:
    return MEASURED[name][1]


def measured_p95(name: str) -> int:
    return MEASURED[name][0]


def description(name: str) -> str:
    """Latency guidance appended to a tool description."""
    if name not in MEASURED:
        raise KeyError(f"no latency measurement for {name!r}")
    p95, kind = MEASURED[name]
    if name in DIRECT:
        measured_on, how = DIRECT[name]
        return (
            f"\n\nMeasured latency: {kind} (p95 {p95:,} ms on {measured_on}; {how}). "
            "This is a historical benchmark, not a runtime guarantee. "
            f"{_GUIDANCE[kind]} Never omit or alter required evidence merely to avoid latency."
        )
    source = PROVISIONAL.get(name, SOURCE)
    return (
        f"\n\nMeasured latency: {kind} (HTTP p95 {p95:,} ms on {MEASURED_ON}; {source}). "
        "This is a historical benchmark, not a runtime guarantee. "
        f"{_GUIDANCE[kind]} Never omit or alter required evidence merely to avoid latency."
    )


def catalogue() -> list[dict[str, object]]:
    return [
        {
            "capability": name,
            "p95_ms": p95,
            "classification": kind,
            "measured_on": DIRECT[name][0] if name in DIRECT else MEASURED_ON,
            "transport": "direct" if name in DIRECT else "http",
        }
        for name, (p95, kind) in sorted(MEASURED.items())
    ]
