#!/usr/bin/env python3
"""Generate the Rust resolver API reference as rustdoc HTML."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "rust" / "Cargo.toml"


def _cargo() -> str | None:
    """Return the cargo binary on PATH, else the usual rustup location."""
    found = shutil.which("cargo")
    if found:
        return found
    candidate = Path.home() / ".cargo" / "bin" / "cargo"
    return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None


def main(argv: list[str] | None = None) -> int:
    """Run cargo doc for the workspace and write rust/target/doc."""
    parser = argparse.ArgumentParser(
        prog="tools/build_rust_docs.py",
        description="Build the Rust API reference with rustdoc into rust/target/doc.",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="open the generated documentation after building (cargo doc --open)",
    )
    args = parser.parse_args(argv)
    cargo = _cargo()
    if cargo is None:
        print(
            "cargo not found; install Rust with rustup or add cargo to PATH",
            file=sys.stderr,
        )
        return 1
    command = [
        cargo,
        "doc",
        "--manifest-path",
        str(MANIFEST),
        "--no-deps",
        "--locked",
    ]
    if args.open:
        command.append("--open")
    env = {**os.environ, "RUSTDOCFLAGS": "-D warnings"}
    try:
        completed = subprocess.run(command, cwd=ROOT, env=env, check=False)
    except OSError as exc:
        print(f"could not run cargo doc: {exc}", file=sys.stderr)
        return 1
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
