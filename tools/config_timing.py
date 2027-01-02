"""Time configuration reads, core start-up and prescription builds (issue #172).

Run it from the web service's checkout, on the machine that serves the app:

    .venv/bin/python tools/config_timing.py data/coach.db

The source database is opened read-only. Builds use a temporary copy, which is deleted at the
end. The output holds timings and error type names only, never training or health data.
"""
import datetime
import json
import platform
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from strength_coach import settings_profile
from strength_coach.prescribe import engine, gather, rust_prescriber
from strength_coach.prescribe.resolver_settings import ResolverSettings
from strength_coach.store import db

RUNS = 3
source = Path(sys.argv[1] if len(sys.argv) > 1 else "data/coach.db").resolve()
if not source.is_file():
    sys.exit(f"database not found: {source}")
day = datetime.date.today().isoformat()


def timed(call):
    start = time.perf_counter()
    call()
    return 1000 * (time.perf_counter() - start)


def show(name, samples, extra=""):
    print(f"{name:<34}{statistics.median(samples):>9.1f} ms   max {max(samples):.1f}{extra}", flush=True)


print(platform.machine(), "python", platform.python_version())
with tempfile.TemporaryDirectory(prefix="timing-172-") as folder:
    copy = Path(folder) / "coach.db"
    origin, target = sqlite3.connect(f"file:{source}?mode=ro", uri=True), sqlite3.connect(copy)
    origin.backup(target)
    origin.close()
    target.close()
    conn = db.connect(copy)
    try:
        show("config: first read", [timed(gather.load_config_bundle)])
        show("settings: first resolve", [timed(lambda: settings_profile.feature_settings(conn, day))])
        show("settings: repeat", [timed(lambda: settings_profile.feature_settings(conn, day)) for _ in range(20)])
        show("settings page data", [timed(lambda: settings_profile.state(conn, day)) for _ in range(20)])

        settings = ResolverSettings.load(conn, day)
        cli = settings.rust_cli_path
        print("rust resolver on:", settings.rust_enabled, "| core found:", Path(cli).is_file())
        if not Path(cli).is_file():
            sys.exit(f"core not found at {cli}: run this from the folder the web service uses")
        filler = json.dumps({"rows": [{"id": f"exercise_{i}", "value": i} for i in range(5500)]})
        for name, text in (("core: start, empty input", "{}"), (f"core: start, {len(filler) // 1024} KB input", filler)):
            show(name, [timed(lambda text=text: subprocess.run(
                [cli, "--context-only"], input=text.encode(), capture_output=True)) for _ in range(20)])

        core = []
        run = rust_prescriber._run_rust_process

        def measured(*args, **kwargs):
            start = time.perf_counter()
            try:
                return run(*args, **kwargs)
            finally:
                core.append(1000 * (time.perf_counter() - start))

        rust_prescriber._run_rust_process = measured
        for kind in ("squat", "hinge", "bench_squat", "bench_hinge", "accessory"):
            options = {} if kind != "accessory" else {
                "minimum_session": True, "minimum_accessories_only": True, "minimum_target_minutes": 45}
            total, inside, error = [], [], ""
            for _ in range(RUNS):
                engine.clear_prescription_cache()
                core.clear()

                def build(kind=kind, options=options):
                    global error
                    try:
                        engine.build_prescription(conn, for_date=day, session_type=kind, rust_seed=42, **options)
                    except Exception as exc:  # report the kind only: messages can hold training data
                        error = f"   BUILD FAILED: {type(exc).__name__}"

                total.append(timed(build))
                inside.append(sum(core))
            show(f"prescription: {kind}", total, f"   core {statistics.median(inside):.1f}{error}")
    finally:
        conn.close()
