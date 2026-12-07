#!/usr/bin/env python3
"""Type-check the tree with mypy, at the level the code actually holds.

The project is annotated throughout and mypy finds real defects (it caught an
undefined `logger` in the bridge that only a runtime error would have shown), but
nothing ran it. This is that missing step: one command, two pools, no config
drift from `engine/pyproject.toml`.

    python tools/check_types.py          # strict-ish: warnings are failures
    python tools/check_types.py --quiet  # summary only

Exit codes: 0 clean, 1 issues found, 2 mypy is not installed.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
POOLS = (
    # (label, working directory, targets)
    ("connector", ROOT, ["bridge", "variants", "tools"]),
    ("engine", ROOT / "engine", ["src"]),
)


def run_pool(label: str, cwd: Path, targets: list[str]) -> tuple[int, str]:
    command = [sys.executable, "-m", "mypy", "--ignore-missing-imports", *targets]
    completed = subprocess.run(command, cwd=cwd, capture_output=True, text=True, encoding="utf-8")
    output = (completed.stdout or "") + (completed.stderr or "")
    if completed.returncode not in (0, 1):  # 2 = mypy itself failed (usage/config)
        return completed.returncode, output
    return completed.returncode, output


def main() -> int:
    parser = argparse.ArgumentParser(description="Run mypy over the connector and the engine.")
    parser.add_argument("--quiet", action="store_true", help="Only print the final summary.")
    options = parser.parse_args()

    try:
        version = subprocess.run(
            [sys.executable, "-m", "mypy", "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    except OSError:
        version = None
    if version is None or version.returncode != 0:
        print("mypy is not installed: pip install mypy", file=sys.stderr)
        return 2

    failed: list[str] = []
    for label, cwd, targets in POOLS:
        code, output = run_pool(label, cwd, targets)
        lines = [line for line in output.strip().splitlines() if line.strip()]
        status = "ok" if code == 0 else "FAILED"
        if code == 0:
            print(f"{label:10} {status:7} {len(targets)} target(s)")
        else:
            failed.append(label)
            print(f"{label:10} {status:7} {len(targets)} target(s)")
            if not options.quiet:
                for line in lines:
                    print("   ", line)

    if failed:
        print(f"\nFAILED: {', '.join(failed)}")
        return 1
    print("\nAll pools type-check cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
