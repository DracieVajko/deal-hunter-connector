#!/usr/bin/env python3
"""Build an unsigned local .cindy package from plugin/.

Why this exists: building the official package is `ghost_forge_pack`, which runs
inside Cindy with plugin authoring enabled. That tool was not available in the
session that created this repository, so this script writes the same layout by
hand — a plain ZIP with `ghost.json` at the archive root, which is exactly what
a Forge-built package contains (verified against tuya-home-0.3.1.cindy).

What this does NOT do: sign, validate against Cindy's schema, install, or
publish. It checks what can be checked here (manifest parses, referenced files
exist, no placeholder icon) and leaves the rest to Cindy:

    python tools/build_package.py
    # then import deal-hunter-<version>.cindy in Cindy's plugin page,
    # or use ghost_forge_pack on plugin/ in a Cindy session with Forge enabled.
"""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin"

# Shipping the test suite would put a script inside the package that cannot run
# there (it checks paths above the package root). It belongs to the repository.
EXCLUDE_DIRS = {"tests", "__pycache__", ".git"}
EXCLUDE_SUFFIXES = {".pyc", ".cindy", ".log"}


def collect_files() -> list[Path]:
    files: list[Path] = []
    for path in sorted(PLUGIN.rglob("*")):
        if path.is_dir():
            continue
        if EXCLUDE_DIRS & set(path.relative_to(PLUGIN).parts):
            continue
        if path.suffix in EXCLUDE_SUFFIXES:
            continue
        files.append(path)
    return files


def verify(manifest: dict, files: list[Path]) -> list[str]:
    problems: list[str] = []
    names = {str(path.relative_to(PLUGIN)).replace("\\", "/") for path in files}
    for required in ("ghost.json", manifest.get("entry", ""), (manifest.get("node") or {}).get("entry", ""),
                     manifest.get("settingsHtml", ""), (manifest.get("readme") or {}).get("en", "")):
        if required and required not in names:
            problems.append(f"missing required file: {required}")
    for item in manifest.get("skill", {}).get("items", []):
        skill = f"{item.get('dir', '').strip('/')}/SKILL.md"
        if skill not in names:
            problems.append(f"bundled skill file missing: {skill}")
    if manifest.get("icon") and manifest["icon"] not in names:
        problems.append(f"icon declared but not shipped: {manifest['icon']}")
    if not manifest.get("icon"):
        print("note: no icon set — the package ships without one (allowed, no placeholder).")
    if any(name.endswith("ghost.json") and name != "ghost.json" for name in names):
        problems.append("ghost.json must sit at the archive root, not in a subfolder")
    return problems


def main() -> int:
    manifest_path = PLUGIN / "ghost.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = collect_files()

    problems = verify(manifest, files)
    if problems:
        print("REFUSING to package:")
        for problem in problems:
            print("  -", problem)
        return 1

    version = manifest["version"]
    target = PLUGIN / f"{manifest['id']}-{version}.cindy"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, str(path.relative_to(PLUGIN)).replace("\\", "/"))

    with zipfile.ZipFile(target) as archive:
        if archive.testzip() is not None:
            print("archive is corrupt")
            return 1
        written = archive.namelist()
        if "ghost.json" not in written:
            print("archive has no root ghost.json")
            return 1

    size = target.stat().st_size
    print(f"built {target}")
    print(f"  {len(written)} files, {size / 1024:.1f} KiB")
    print(f"  id={manifest['id']} version={version} command=${manifest.get('command')}")
    for name in sorted(written):
        print("   ", name)
    print("\nUnsigned local package. Import it in Cindy's plugin page, or run")
    print("ghost_forge_pack on plugin/ inside Cindy with plugin authoring enabled.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
