#!/usr/bin/env python3
"""Manifest and wiring assertions for the Deal Hunter plugin.

These are not style checks. Each one encodes something that would ship a broken
plugin if it drifted: a tool the agent can call but the brain cannot dispatch, a
bridge call the brain makes but the engine does not implement, a skill whose
frontmatter no longer matches the manifest, an error hint for an error code that
stopped existing.

Run from anywhere:

    python plugin/tests/check_manifest.py
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
ROOT = PLUGIN.parent
GHOST = PLUGIN / "ghost.json"
MAIN = PLUGIN / "main.js"
WORKER = PLUGIN / "node" / "worker.cjs"
BRIDGE = ROOT / "bridge" / "deal_hunter_bridge.py"
MCP = ROOT / "variants" / "mcp" / "deal_hunter_mcp.py"

failures: list[str] = []
checks = 0


def check(condition: bool, message: str) -> None:
    global checks
    checks += 1
    if not condition:
        failures.append(message)


def main() -> int:
    manifest = json.loads(GHOST.read_text(encoding="utf-8"))
    main_js = MAIN.read_text(encoding="utf-8")
    worker_js = WORKER.read_text(encoding="utf-8")
    bridge_src = BRIDGE.read_text(encoding="utf-8")
    mcp_src = MCP.read_text(encoding="utf-8")

    # --- identity and required files -------------------------------------
    check(manifest.get("schemaVersion") == 3, "ghost.json schemaVersion must be 3")
    check(bool(re.match(r"^[a-z0-9][a-z0-9-]*$", manifest.get("id", ""))), "id must be a lowercase slug")
    check(bool(manifest.get("name")), "name is required")
    check(bool(manifest.get("version")), "version is required")
    check(bool(manifest.get("minCindyVersion")), "minCindyVersion is required")
    check((PLUGIN / manifest.get("entry", "")).is_file(), "entry file must exist")
    check((PLUGIN / manifest.get("settingsHtml", "")).is_file(), "settingsHtml file must exist")
    check(bool(manifest.get("command")), "command is required")
    icon = manifest.get("icon")
    check(bool(icon), "the manifest must declare an icon")
    if icon:
        icon_path = PLUGIN / icon
        check(icon_path.is_file(), f"declared icon is not shipped: {icon}")
        if icon_path.is_file():
            png_signature = bytes([0x89, 0x50, 0x4E, 0x47])
            check(icon_path.read_bytes()[:4] == png_signature, "the icon must be a PNG")
            check(icon_path.stat().st_size <= 184_320, "the icon must stay at or below 180 KiB")

    node = manifest.get("node") or {}
    check(bool(node), "this plugin cannot work without a node worker")
    check(node.get("protocol") == "json-rpc-stdio", "node.protocol must be json-rpc-stdio")
    check(node.get("lifecycle") in (None, "on-demand", "resident"), "node.lifecycle must be on-demand or resident")
    worker_path = PLUGIN / (node.get("entry") or "")
    check(worker_path.is_file(), "node.entry must point at a shipped worker")
    for extra in node.get("entries") or []:
        check((PLUGIN / extra).is_file(), f"node.entries file missing: {extra}")
    for banned in ("command", "args", "shell", "env"):
        check(banned not in node, f"node must not declare '{banned}'")

    # --- tools: manifest <-> main.js --------------------------------------
    tool_names = [tool.get("name", "") for tool in manifest.get("tools", [])]
    check(len(tool_names) == len(set(tool_names)), "tool names must be unique")
    check(len(tool_names) > 0, "at least one tool is required")
    for name in tool_names:
        check(bool(re.match(r"^[a-z][a-z0-9_]*$", name)), f"tool name '{name}' must be snake_case")
        check(f"{name}:" in main_js, f"main.js has no TOOLS entry for '{name}'")

    declared_in_main = set(re.findall(r"^\s{2}([a-z][a-z0-9_]*):\s*\{ (?:bridge|local):", main_js, re.MULTILINE))
    check(
        declared_in_main == set(tool_names),
        f"main.js and ghost.json disagree: only in main {sorted(declared_in_main - set(tool_names))}, "
        f"only in manifest {sorted(set(tool_names) - declared_in_main)}",
    )

    # --- tools: main.js -> bridge ----------------------------------------
    bridge_map = dict(
        (plugin_tool, bridge_tool)
        for plugin_tool, bridge_tool in re.findall(
            r"^\s{2}([a-z][a-z0-9_]*):\s*\{\s*bridge:\s*'([a-z]+)'", main_js, re.MULTILINE
        )
    )
    local_map = dict(
        (plugin_tool, handler)
        for plugin_tool, handler in re.findall(
            r"^\s{2}([a-z][a-z0-9_]*):\s*\{\s*local:\s*'([a-z]+)'", main_js, re.MULTILINE
        )
    )
    check(len(bridge_map) + len(local_map) == len(tool_names), "every tool needs a bridge or a local handler in main.js")
    check(bool(local_map), "expected at least one plugin-local tool (settings writes)")

    # A local handler must actually exist in the LOCAL_HANDLERS map.
    handlers_block = ""
    if "const LOCAL_HANDLERS = {" in main_js:
        handlers_block = main_js.split("const LOCAL_HANDLERS = {", 1)[1].split("}", 1)[0]
    declared_handlers = set(re.findall(r"([a-z][a-z0-9_]*)\s*:", handlers_block))
    for tool, handler in local_map.items():
        check(handler in declared_handlers,
              f"{tool} points at a local handler '{handler}' that LOCAL_HANDLERS does not map")

    bridge_impl = set(re.findall(r'^    "([a-z]+)": tool_', bridge_src, re.MULTILINE))
    for plugin_tool, bridge_tool in bridge_map.items():
        check(bridge_tool in bridge_impl, f"{plugin_tool} calls bridge '{bridge_tool}', which does not exist")

    # Every bridge tool should be reachable from the manifest, or it is dead code.
    exposed = set(bridge_map.values())
    check(
        exposed == bridge_impl,
        f"bridge tools not exposed: {sorted(bridge_impl - exposed)}, "
        f"exposed but missing: {sorted(exposed - bridge_impl)}",
    )

    # --- overlay keys: brain <-> bridge ----------------------------------
    bridge_overlay = set(re.findall(r"^    \"([a-z_]+)\",", bridge_src.split("OVERLAY_KEYS = (")[1].split(")")[0], re.MULTILINE))
    main_overlay = set(re.findall(r"'([a-z_]+)'", main_js.split("const OVERRIDE_KEYS = [")[1].split("];")[0]))
    check(
        bridge_overlay == main_overlay,
        f"overlay keys disagree: only in bridge {sorted(bridge_overlay - main_overlay)}, "
        f"only in main.js {sorted(main_overlay - bridge_overlay)}",
    )
    check(len(bridge_overlay) >= 10, "the settings surface must stay substantial")

    # Every overlay key must be editable through deals_configure.
    configure = [tool for tool in manifest.get("tools", []) if tool.get("name") == "deals_configure"]
    check(len(configure) == 1, "deals_configure must exist exactly once")
    configure_props = set((configure[0].get("parameters", {}).get("properties") or {}).keys())
    for key in sorted(main_overlay):
        check(key in configure_props, f"setting '{key}' is applied but not exposed by deals_configure")

    # --- variants: which tools they deliberately drop --------------------
    for variant in ("variants/mcp/deal_hunter_mcp.py", "variants/http/deal_hunter_http.py"):
        path = ROOT / variant
        check(path.is_file(), f"{variant} must exist")
        text = path.read_text(encoding="utf-8")
        local_only = set(re.findall(r"LOCAL_ONLY = \{([^}]*)\}", text)[0].replace('"', "").replace("'", "").split(","))
        local_only = {item.strip() for item in local_only if item.strip()}
        check(
            local_only == set(local_map),
            f"{variant} LOCAL_ONLY {sorted(local_only)} must equal the plugin-local tools {sorted(local_map)}",
        )

    # --- recommendations -------------------------------------------------
    recommendations = manifest.get("recommendations") or []
    check(0 < len(recommendations) <= 24, "recommendations must be 1..24 entries")
    seen_ids = set()
    for entry in recommendations:
        rid = entry.get("id", "")
        check(bool(re.match(r"^[a-z0-9][a-z0-9-]{0,63}$", rid)), f"recommendation id '{rid}' must be a short slug")
        check(rid not in seen_ids, f"duplicate recommendation id '{rid}'")
        seen_ids.add(rid)
        check(1 <= len(entry.get("label", "")) <= 120, f"recommendation '{rid}' label must be 1..120 chars")
        prompt = entry.get("prompt", "")
        check(1 <= len(prompt) <= 8000, f"recommendation '{rid}' prompt must be 1..8000 chars")
        check("deal-hunter " in prompt or "deals_" in prompt,
              f"recommendation '{rid}' must name the plugin tools it expects the agent to call")

    # --- MCP variant maps the same tools ---------------------------------
    mcp_prefix = 'name[len("deals_"):]'
    check(mcp_prefix in mcp_src, "the MCP variant must derive bridge names by stripping deals_")
    for name in tool_names:
        check(name.startswith("deals_"), f"'{name}' must keep the deals_ prefix the MCP variant strips")
        if name in local_map:
            # Plugin-local tools are excluded from the variants on purpose.
            check(name in mcp_src, f"{name} must be listed in the MCP variant's LOCAL_ONLY")
            continue
        bridge_tool = name[len("deals_"):]
        check(bridge_tool in bridge_impl, f"MCP variant maps {name} to a missing bridge tool {bridge_tool}")

    # --- error codes ------------------------------------------------------
    hint_codes = set(re.findall(r"^\s{2}([A-Z][A-Z0-9_]+):", main_js, re.MULTILINE))
    bridge_codes = set(re.findall(r'BridgeError\(\s*"([A-Z][A-Z0-9_]+)"', bridge_src))
    bridge_codes |= set(re.findall(r'"code":\s*"([A-Z][A-Z0-9_]+)"', bridge_src))
    # Codes also appear as plain literals (e.g. "MISSING_PROMPT" if ... else "X").
    bridge_codes |= set(re.findall(r'"([A-Z][A-Z0-9_]{4,})"', bridge_src))
    # The worker raises codes through fail(), error objects and ternaries, so any
    # quoted upper-case token counts as "this code exists".
    worker_codes = set(re.findall(r"'([A-Z][A-Z0-9_]+)'", worker_js))
    worker_codes |= set(re.findall(r'"([A-Z][A-Z0-9_]+)"', worker_js))
    check(hint_codes, "main.js must carry an error-code hint table")
    for code in sorted(hint_codes):
        check(
            code in bridge_codes or code in worker_codes or code in {"TIMEOUT", "INTERNAL", "BRIDGE_FAILED", "UNKNOWN_TOOL"},
            f"hint for '{code}' points at an error code nothing raises",
        )
    check("PYTHON_NOT_FOUND" in worker_codes, "the worker must report a missing interpreter")
    check("TIMEOUT" in hint_codes, "a search that runs past the ceiling needs an explanation")

    # --- bundled skill matches the manifest ------------------------------
    skill_entry = (manifest.get("skill", {}).get("items") or [{}])[0]
    skill_dir = PLUGIN / (skill_entry.get("dir") or "")
    skill_file = skill_dir / "SKILL.md"
    check(skill_file.is_file(), "skill.items[0].dir must contain SKILL.md")
    if skill_file.is_file():
        front = skill_file.read_text(encoding="utf-8").split("---")[1]
        name = re.search(r"^name:\s*(.+)$", front, re.MULTILINE)
        description = re.search(r"^description:\s*(.+)$", front, re.MULTILINE)
        check(name is not None and name.group(1).strip() == skill_entry.get("name"),
              "SKILL.md name must equal skill.items[0].name")
        # A description containing ": " has to be quoted or YAML reads it as a mapping.
        value = description.group(1).strip() if description else ""
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        check(value == skill_entry.get("description"),
              "SKILL.md description must equal skill.items[0].description")

    # --- docs that must stay true ----------------------------------------
    check((PLUGIN / "tests" / "smoke.mjs").is_file(), "plugin/tests/smoke.mjs must exist")
    readme = (PLUGIN / "README.md").read_text(encoding="utf-8")
    check((PLUGIN / "README.md").is_file(), "the marketplace README is required")
    check("pip install -r" in readme and "requirements.txt" in readme,
          "README must keep the engine install step")
    for tool in tool_names:
        check(tool in main_js, f"{tool} missing from the brain")

    # --- the two shipped skills must not drift ---------------------------------
    variant_skill = ROOT / "variants" / "claude-skill" / "SKILL.md"
    if skill_file.is_file() and variant_skill.is_file():

        def skill_body(path, strip_host_note=False):
            parts = path.read_text(encoding="utf-8").split("---", 2)
            text = parts[2].strip() if len(parts) >= 3 else ""
            if strip_host_note:
                text = text.split("<!-- host-specific -->", 1)[0].strip()
            return text

        check(
            skill_body(skill_file) == skill_body(variant_skill, strip_host_note=True),
            "the bundled skill and the claude-skill variant must share one body; only the "
            "section after <!-- host-specific --> may differ",
        )

    # --- shipped payload: bridge and engine live inside the package -------
    # A package is a zip of plugin/ alone. Anything the worker runs has to be in
    # here, or the installed plugin fails with ENGINE_CRASHED on the first tool.
    payload_bridge = PLUGIN / "bridge" / "deal_hunter_bridge.py"
    payload_engine = PLUGIN / "engine"
    check(payload_bridge.is_file(), "the bridge must ship inside the package (plugin/bridge)")
    check((payload_engine / "src" / "cli" / "app.py").is_file(),
          "the engine must ship inside the package (plugin/engine/src/cli/app.py)")
    check((payload_engine / "requirements.txt").is_file(), "the engine requirements must ship with it")
    check(not (payload_engine / "tests").exists(),
          "engine/tests stays in the repository; it cannot run from inside a package")
    for ignored in ("data", "browser_profile", "deals.db", ".env"):
        check(not (payload_engine / ignored).exists(), f"the package must never carry engine/{ignored}")

    packaged_config = payload_engine / "config.yaml"
    if packaged_config.is_file():
        config_text = packaged_config.read_text(encoding="utf-8")
        for needle in ("state/deals.db", "state/reports", "browser_profile"):
            match = re.search(rf'"([^"]*{re.escape(needle)}[^"]*)"', config_text)
            check(match is not None, f"packaged config must still set {needle}")
            if match:
                check(match.group(1).startswith("../../"),
                      f"packaged config writes {needle} inside the package; it must climb out with ../../")

    if "BRIDGE_CANDIDATES" in worker_js:
        first = re.search(r"const BRIDGE_CANDIDATES = \[\s*path\.resolve\(__dirname, ([^)]*)\)", worker_js)
        check(first is not None and first.group(1).count("'..'") == 1,
              "the worker must try the packaged bridge (one level up) before the repository layout")
    else:
        check(False, "the worker must resolve the bridge from the package, with a fallback")

    if failures:
        print(f"FAILED {len(failures)} of {checks} checks")
        for item in failures:
            print("  -", item)
        return 1
    print(f"OK {checks} checks")
    return 0


if __name__ == "__main__":
    sys.exit(main())
