-- 0098_exercise_note — per-exercise setup notes shown in the iPhone workout screen.
--
-- A note belongs to the athlete, not to the exercise taxonomy: it records practical setup
-- details such as a rack pin or seat height. Keeping it out of the checked-in exercise
-- overrides means editing a note does not rewrite training configuration. One current note
-- per exercise; clearing a note deletes its row.

CREATE TABLE exercise_note (
    exercise_id          TEXT PRIMARY KEY,
    note                 TEXT NOT NULL CHECK (length(trim(note)) > 0),
    updated_at           TEXT NOT NULL,
    updated_by_device_id TEXT
);
