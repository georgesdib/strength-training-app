# REGIME-CHANGE DETECTION

**Status:** **retired 2026-12-18** (`DEC-REGIME-02`). **Informational only:** read-only, no
prescription effect, no alert and no automatic action. Removed from the weekly review, programme
summary facts and assistant allow-list; the CLI, `/api/regime` and the web **Legacy** panel remain
for historical review.

---

## 1. What it detects

A **regime change** is a persistent shift in what is actually being trained, not a single
missed session.

The signature is:

```text
a main lift's working volume falls sharply
while a same-pattern substitute rises
```

Example:

```text
SSB squat: 4 sets in the baseline window → 0 in the current window
split squat: 0 → 2 sets
```

The finding is a **question for the athlete**:

- was the main lift avoided because of an irritation?
- did equipment access change?
- was this a deliberate programme choice?
- was it a correct clinical decision?

It is not a verdict and it does not change a load, set or exercise.

## 2. Windows

- Compare the latest **8 or 12 weeks** with the immediately preceding window of equal length.
- Working sets only; warm-ups (`RIR 6`) are excluded.
- Exercises use their canonical identity; variants are not spliced.

## 3. Rule

For each **main lift**:

1. it must have at least **4 working sets** in the baseline window;
2. current volume must be **≤25%** of baseline;
3. find same-pattern-family exercises with a rise of at least **2 sets**, and at least 2
   current sets. A `_unilateral`, `_ballistic` or `_bw` variant shares its base pattern's
   family (split squat counts for SSB squat); no separate category table is kept.

The output keeps both:

- collapses **with** a rising substitute;
- collapses **without** one, labelled `no same-pattern substitute`.

The 4-set, 25% and 2-set thresholds are descriptive heuristics, not evidence-based limits.

## 4. Surfaces

```bash
strength-coach regime --weeks 8
strength-coach regime --weeks 12 --json
```

```text
GET /api/regime?weeks=8&date=YYYY-MM-DD
```

UI: **Legacy → Regime change → Check 8-week regime**.

Output:

- main lift;
- pattern;
- baseline/current sets and per-week rates;
- drop percentage;
- rising same-pattern substitutes;
- coverage and a review-question note.

## 5. What it does not do

The check is **informational only**: nothing reads it to change a prescription, so a wrong finding
costs only a review question.

Since 2026-12-18 (`DEC-REGIME-02`) it is also out of active analysis: `get_weekly_review`,
`get_programme_block_summary`, `strength://programme/current`, prompt facts and the method
allow-list no longer include it. The detector, CLI and REST route remain for the Legacy panel.

- no automatic prescription change;
- no diagnosis or injury verdict;
- no inference that avoidance was inappropriate;
- no cross-pattern comparison;
- no variant splicing;
- no conclusion from sparse data.

Category mapping follows the readiness movement categories, so a squat main lift can be
compared with unilateral squat work; a bench can be compared with another horizontal press.

## 6. Files

- `features/regime_change.py`
- `utils/exercises.py` (`pattern_family`)
- `cli.py` (`regime`)
- `web/server.py` (`/api/regime`)
- `web/static` Prescribe panel
- `tests/test_regime_change.py`, `tests/test_web.py`
- `docs/technical/methodology/TRAINING-GUIDELINES.md` §8

## Related

- **UI surface:** [UI-MAP.md](../reference/UI-MAP.md)
- **Evidence:** [REFERENCES.md](../reference/REFERENCES.md)
- **Decisions:** [DECISIONS.md](../decisions/DECISIONS.md)
- **Open questions:** [OPEN-QUESTIONS.md](../reference/OPEN-QUESTIONS.md)
- **Roadmap:** [ROADMAP.md](../../../ROADMAP.md)
