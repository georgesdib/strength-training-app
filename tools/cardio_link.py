#!/usr/bin/env python
"""Operator CLI for cardio-to-session linking.

The reusable implementation lives in :mod:`strength_coach.features.cardio_link`;
the background scheduler and web write paths use it directly. This wrapper keeps the
existing command-line entry point and the historical ``tools.cardio_link`` imports used
by tests and the Health export promotion tool.

    python tools/cardio_link.py --db data/coach.db --dry-run
    python tools/cardio_link.py --db data/coach.db --apply
    python tools/cardio_link.py --db data/coach.db --report
    python tools/cardio_link.py --db data/coach.db --link <workout-key-hex>=<session_id>
    python tools/cardio_link.py --db data/coach.db --unlink <workout-key-hex>
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from strength_coach.features.cardio_link import (  # noqa: F401
    ATTEMPT_BACKOFF_SECONDS,
    ATTEMPT_MAX,
    AUTO_OVERLAP,
    BAND_VERSION,
    QUEUE_OVERLAP,
    SERVER_ZONE,
    STRENGTH_TYPES,
    Candidate,
    Deferred,
    earliest_retry_at,
    evaluate,
    main,
    write_links,
)

if __name__ == "__main__":
    raise SystemExit(main())
