"""Generate HTML API documentation for the Python package and maintainer tools."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "docs" / "api"
GENERATED = SOURCE / "generated"
OUTPUT = ROOT / "dist" / "python-api"


def _run(args: list[str]) -> None:
    """Run a documentation command from the repository root and surface failures."""
    subprocess.run(args, cwd=ROOT, check=True)


def main() -> None:
    """Regenerate Sphinx sources for all production Python and build the HTML reference."""
    GENERATED.mkdir(parents=True, exist_ok=True)
    for package in ("strength_coach", "tools"):
        _run(
            [
                sys.executable,
                "-m",
                "sphinx.ext.apidoc",
                "--force",
                "--separate",
                "--private",
                "-o",
                str(GENERATED),
                str(ROOT / package),
            ]
        )
    _run([sys.executable, "-m", "sphinx", "-b", "html", str(SOURCE), str(OUTPUT)])


if __name__ == "__main__":
    main()
