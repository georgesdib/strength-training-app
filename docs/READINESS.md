# Readiness — retired

The daily readiness subsystem was removed on 2026-12-06 (`DEC-READINESS-25`). The web and iOS
clients no longer capture a readiness form or score, the prescription engine and the exercise
resolver no longer read one, and the intelligence capability that exposed its history is gone.
The four historical tables (`readiness_day`, `readiness_entry`, `readiness_override`,
`readiness_registry`) stay read-only; nothing rewrites or deletes them.

What remains is the per-lift **performance adjustment**, which is retrospective and independent of
preparedness: see [LIFT-ADJUSTMENT.md](technical/readiness/LIFT-ADJUSTMENT.md). Illness is still captured on Today and
drives `MOD-ILL-001`; see [SYMPTOM-LOGGING.md](technical/readiness/SYMPTOM-LOGGING.md).

The audit trail for the removal lives in [DECISIONS.md](technical/decisions/DECISIONS.md) (`DEC-READINESS-25`), and the
superseded derivation and evidence documents are kept as historical records:

- [READINESS-SCORE.md](archive/readiness/READINESS-SCORE.md) — the retired composite score.
- [READINESS-WEIGHT-EVIDENCE.md](archive/readiness/READINESS-WEIGHT-EVIDENCE.md) — why the weights were what they were.
- [READINESS-EXERCISE-SELECTION-PLAN.md](archive/readiness/READINESS-EXERCISE-SELECTION-PLAN.md) — the retired
  selection gate.
- [WORKOUT-TYPE-READINESS-EVIDENCE.md](archive/readiness/WORKOUT-TYPE-READINESS-EVIDENCE.md) — historical evidence.

## Related

- **Decisions:** [DECISIONS.md](technical/decisions/DECISIONS.md)
- **Open questions:** [OPEN-QUESTIONS.md](technical/reference/OPEN-QUESTIONS.md)
- **Roadmap:** [ROADMAP.md](../ROADMAP.md)
- [LIFT-ADJUSTMENT.md](technical/readiness/LIFT-ADJUSTMENT.md)
- [SYMPTOM-LOGGING.md](technical/readiness/SYMPTOM-LOGGING.md)
