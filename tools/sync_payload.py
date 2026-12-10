#!/usr/bin/env python3
"""Copy the bridge and the engine into the plugin package.

A `.cindy` package is a zip of `plugin/` alone, so anything the plugin runs has
to live inside it. The worker used to resolve its bridge two directories up the
repository and the bridge resolved an engine next to it; installed, both paths
pointed outside the package and every tool failed with ENGINE_CRASHED.

The engine is the upstream Auto Deal Researcher, copied rather than edited, so
this script is a copy step, not a build step:

    python tools/sync_payload.py            # copy tracked files into plugin/
    python tools/sync_payload.py --check    # exit 1 if the copy is stale

What is copied is exactly what git tracks. That is deliberate: `engine/data/`,
`engine/browser_profile/`, `engine/deals.db` and `.env` are ignored in this
repository and must never end up in a package.

Two things differ from the repository copy:

* `engine/tests/` is left out. The suite resolves paths above the package root
  and needs a dev environment, so shipping it would put a script in the package
  that cannot run there. It stays in the repository.
* the packaged `engine/config.yaml` writes its database, reports and browser
  profile one level further up. In the repository the engine sits in `engine/`
  and writes to `state/` beside it; inside a plugin the engine sits in
  `<plugin>/engine/`, and `../state` would land inside the package, where the
  next plugin update deletes it. `../../state` is the install root, which
  survives updates.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin"

# (source directory, destination directory inside the package, exclusions)
SOURCES = [
    ("bridge", PLUGIN / "bridge", ()),
    ("engine", PLUGIN / "engine", ("tests",)),
]

# Paths in the engine config are relative to the engine directory. Inside the
# package that is one level deeper than in the repository, so writable output
# has to climb one extra level to stay outside the package.
CONFIG_REWRITES = [
    ('"../state/reports"', '"../../state/reports"'),
    ('"../state/deals.db"', '"../../state/deals.db"'),
    ('"./browser_profile"', '"../../browser_profile"'),
]

CONFIG_HEADER = (
    "# Packaged copy. Written by tools/sync_payload.py from engine/config.yaml.\n"
    "# Database, reports and the browser profile live in the plugin install root,\n"
    "# outside this folder, so a plugin update does not delete them.\n"
)


def tracked_files() -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", *[source for source, _, _ in SOURCES]],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def wanted(rel: str) -> Path | None:
    """Map a repository path to its packaged path, or None when it is skipped."""
    for source, destination, excluded in SOURCES:
        if rel != source and not rel.startswith(source + "/"):
            continue
        tail = rel[len(source):].lstrip("/")
        if tail.split("/")[0] in excluded:
            return None
        return (destination / tail) if tail else None
    return None


def render(source: Path) -> bytes:
    """The bytes to write for one file, after the config rewrite."""
    data = source.read_bytes()
    if source.name == "config.yaml" and source.parent.name == "engine":
        text = data.decode("utf-8")
        for old, new in CONFIG_REWRITES:
            text = text.replace(old, new)
        data = (CONFIG_HEADER + text).encode("utf-8")
    return data


def plan() -> dict[Path, bytes]:
    payload: dict[Path, bytes] = {}
    for rel in tracked_files():
        target = wanted(rel)
        if target is None:
            continue
        source = ROOT / rel
        if not source.is_file():
            continue
        payload[target] = render(source)
    return payload


def existing(destination: Path) -> set[Path]:
    """Files currently in the destination, ignoring interpreter leftovers."""
    if not destination.is_dir():
        return set()
    return {
        path
        for path in destination.rglob("*")
        if path.is_file()
        and "__pycache__" not in path.parts
        and path.suffix != ".pyc"
    }


def main(argv: list[str]) -> int:
    check = "--check" in argv
    payload = plan()
    problems: list[str] = []

    for target, data in sorted(payload.items()):
        if not target.is_file() or target.read_bytes() != data:
            problems.append(f"stale or missing: {target.relative_to(ROOT)}")

    for source, destination, _ in SOURCES:
        if not destination.is_dir():
            continue
        for path in sorted(existing(destination)):
            if path not in payload:
                problems.append(f"not in the source tree any more: {path.relative_to(ROOT)}")

    if problems:
        if check:
            print(f"plugin payload is stale ({len(problems)} problem(s)):", file=sys.stderr)
            for problem in problems[:20]:
                print(f"  {problem}", file=sys.stderr)
            if len(problems) > 20:
                print(f"  … and {len(problems) - 20} more", file=sys.stderr)
            print("Run: python tools/sync_payload.py", file=sys.stderr)
            return 1
        for problem in problems:
            if problem.startswith("not in the source tree"):
                stale = ROOT / problem.split(": ", 1)[1]
                stale.unlink(missing_ok=True)

    if not check:
        for target, data in payload.items():
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.is_file() or target.read_bytes() != data:
                target.write_bytes(data)
        for path in sorted(existing(PLUGIN), reverse=True):
            for _, destination, _ in SOURCES:
                if destination.is_dir() and path.is_relative_to(destination) and path not in payload:
                    path.unlink(missing_ok=True)

    total = sum(len(data) for data in payload.values())
    state = "up to date" if not problems else f"synced {len(payload)} files"
    print(f"{state}: {len(payload)} files, {total / 1024:.0f} KiB in plugin/bridge and plugin/engine")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
