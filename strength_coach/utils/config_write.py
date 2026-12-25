"""Serialised, atomic writes to the checked-in configuration and generated files.

The web server is threaded and a background worker regenerates the catalogue/docs
files, so a taxonomy edit, an exercise add, a session-template save and a generated
refresh can all be in flight at once. They are whole-file read-modify-writes over
overlapping inputs (the generators read the taxonomy, catalogue source and templates
the editors write), so they share one process-wide lock: an edit and a refresh never
interleave, and a refresh never reads a half-updated pair of source files.

The lock lives here, in the lowest layer, because both sides must hold the *same*
object: `strength_coach.store`/`web` on one side and the `tools/` generators on the
other (the tools already import `strength_coach`, and are themselves imported both as
`tools.build_catalogue` and as a top-level `build_catalogue`, so a lock defined in
`tools/` could exist twice in one process). It is re-entrant because the operations
nest: an exercise add holds it while calling the taxonomy save and the catalogue
regeneration, and the docs worker holds it while calling each generator.

This serialises threads in one process only. A separate CLI process editing the same
files while the server runs is not excluded; the atomic replace below at least keeps
every individual file whole for such a reader, and the exercise-add rollback refuses
to restore over a file that changed underneath it.
"""

from __future__ import annotations

import os
import stat
import tempfile
import threading
from pathlib import Path

#: The one lock for taxonomy/catalogue/template/generated-file writes. Hold it for the
#: whole read-modify-write (or generate-and-write), not just the final replace.
CONFIG_WRITE_LOCK = threading.RLock()


def atomic_write_text(path: Path, text: str) -> None:
    """Replace `path` with `text` atomically: a reader sees the old file or the new one.

    The temporary file is created in the target's directory (same filesystem, so
    `os.replace` is atomic) with a unique name, so concurrent writers cannot collide
    on a shared `.tmp` path. An existing file's permission bits are carried over;
    `mkstemp` alone would silently tighten a checked-in file to 0600.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = 0o644
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
