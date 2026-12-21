#!/usr/bin/env python3
"""Compare the connector's engine copy with the upstream engine tree.

The two trees are kept separate on purpose (see FORK.md and AGENTS.md), but a
change made in one has to be made in the other. This check makes the drift
visible: it compares the files both trees share and reports which differences
are documented in FORK.md and which are not.

Runtime and user data are ignored - only code, docs and config are compared.

Usage:
    python tools/check_fork_parity.py            # summary + undocumented drift
    python tools/check_fork_parity.py --list     # every file, by category
    python tools/check_fork_parity.py --strict   # exit 1 on undocumented drift
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FORK_ROOT = HERE.parent / "engine"
UPSTREAM_ROOT = HERE.parent.parent / "engine" / "engine"
FORK_NOTES = FORK_ROOT / "FORK.md"

# Directories that hold runtime state, user data or build output.
IGNORED_DIRS = {
    "__pycache__",
    ".git",
    ".hypothesis",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "browser_profile",
    "data",
    "dist",
    "flows",
    "node_modules",
    "reports",
    "state",
    "venv",
}
# Generated or machine-local files.
IGNORED_SUFFIXES = {".db", ".log", ".pyc", ".sqlite", ".sqlite3"}
IGNORED_NAMES = {".env", "config.yaml", "deals.db", ".selector_health.log"}


def _ignored(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    if name in IGNORED_NAMES:
        return True
    if rel.endswith(".egg-info") or "/egg-info/" in rel:
        return True
    return any(part in IGNORED_DIRS for part in rel.split("/")) or Path(name).suffix in IGNORED_SUFFIXES


def _digest(path: Path) -> str:
    data = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def _walk(root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if _ignored(rel):
            continue
        try:
            files[rel] = _digest(path)
        except OSError:
            continue
    return files


def _documented_paths() -> set[str]:
    """Path-like tokens mentioned in FORK.md (its file column uses backticks)."""
    if not FORK_NOTES.exists():
        return set()
    text = FORK_NOTES.read_text(encoding="utf-8", errors="replace")
    tokens = re.findall(r"`([^`\s]+)`", text)
    suffixes = (".py", ".md", ".yaml", ".yml", ".toml", ".json", ".mjs", ".js")
    return {t.lstrip("./") for t in tokens if "/" in t or t.endswith(suffixes)}


def _is_documented(rel: str, documented: set[str]) -> bool:
    name = rel.rsplit("/", 1)[-1]
    for token in documented:
        if rel.endswith(token) or name == token:
            return True
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--strict", action="store_true", help="exit 1 when a difference is not in FORK.md")
    parser.add_argument("--list", action="store_true", help="list every file, not just undocumented ones")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    for root, label in ((FORK_ROOT, "fork"), (UPSTREAM_ROOT, "upstream")):
        if not root.is_dir():
            print(f"error: {label} tree not found: {root}", file=sys.stderr)
            return 2

    fork = _walk(FORK_ROOT)
    upstream = _walk(UPSTREAM_ROOT)
    documented = _documented_paths()

    identical = sorted(k for k in fork if k in upstream and fork[k] == upstream[k])
    differing = sorted(k for k in fork if k in upstream and fork[k] != upstream[k])
    only_fork = sorted(k for k in fork if k not in upstream)
    only_upstream = sorted(k for k in upstream if k not in fork)

    undocumented = [k for k in differing + only_fork + only_upstream if not _is_documented(k, documented)]

    report = {
        "fork_root": str(FORK_ROOT),
        "upstream_root": str(UPSTREAM_ROOT),
        "counts": {
            "identical": len(identical),
            "differing": len(differing),
            "only_fork": len(only_fork),
            "only_upstream": len(only_upstream),
            "undocumented": len(undocumented),
        },
        "differing": differing,
        "only_fork": only_fork,
        "only_upstream": only_upstream,
        "undocumented": undocumented,
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        counts = report["counts"]
        print(f"fork     : {FORK_ROOT}")
        print(f"upstream : {UPSTREAM_ROOT}")
        print(
            "identical={identical} differing={differing} only_fork={only_fork} "
            "only_upstream={only_upstream}".format(**counts)
        )
        print(f"undocumented drift: {counts['undocumented']} (record it in FORK.md)")
        if args.list:
            for title, keys in (
                ("differing", differing),
                ("only in fork", only_fork),
                ("only in upstream", only_upstream),
            ):
                print(f"\n{title} ({len(keys)}):")
                for key in keys:
                    print(f"  {key}")
        elif undocumented:
            print("\nnot mentioned in FORK.md:")
            for key in undocumented:
                print(f"  {key}")

    if args.strict and undocumented:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
