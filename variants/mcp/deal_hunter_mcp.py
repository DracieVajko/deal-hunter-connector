#!/usr/bin/env python3
"""Deal Hunter — stdio MCP server.

The same tools the Cindy plugin exposes (minus `deals_configure`, which is plugin-local), for hosts that speak MCP instead:
Claude Code, Codex, or a plain ``mcpServers`` entry.

Two deliberate choices:

* Tool definitions are **read from** ``plugin/ghost.json``, so the MCP surface
  cannot drift from the plugin's. The bridge tool for ``deals_search`` is
  ``search`` — the prefix is the only mapping rule.
* Calls run the bridge in-process (imported from ``bridge/``), so there is no
  shell in the middle and the engine's own stdout noise stays out of the
  protocol: the bridge redirects it to stderr, and this server redirects stderr
  to stderr. stdout carries protocol lines only.

Run it directly to see the tool list:

    python variants/mcp/deal_hunter_mcp.py --list
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import sys
from pathlib import Path

SERVER_NAME = "deal-hunter"

# Tools handled inside the Cindy plugin (they write the plugin's own settings),
# not by the engine bridge. They are not offered here: outside Cindy there is no
# /kv to write, and the same effect comes from --overrides or DEAL_HUNTER_OVERRIDES.
LOCAL_ONLY = {"deals_configure"}
SERVER_VERSION = "0.1.0"
PROTOCOL_VERSION = "2024-11-05"

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "plugin" / "ghost.json"
BRIDGE = ROOT / "bridge" / "deal_hunter_bridge.py"


def load_bridge():
    """Import the bridge file by path; it is not an installed package."""
    spec = importlib.util.spec_from_file_location("deal_hunter_bridge", BRIDGE)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load the bridge from {BRIDGE}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_tools() -> list[dict]:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    tools = []
    for entry in manifest.get("tools", []):
        name = entry["name"]
        if name in LOCAL_ONLY:
            continue
        bridge_name = name[len("deals_"):] if name.startswith("deals_") else name
        tools.append(
            {
                "name": name,
                "description": entry.get("description", ""),
                "inputSchema": entry.get("parameters") or {"type": "object", "properties": {}},
                "_bridge": bridge_name,
            }
        )
    return tools


def write(message: dict) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def tool_result(request_id, payload: dict) -> None:
    write({"jsonrpc": "2.0", "id": request_id, "result": payload})


def error_envelope(request_id, code: int, message: str) -> None:
    write({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


def run_tool(bridge, tool: dict, arguments: dict) -> dict:
    """Run one tool and shape the answer as MCP content."""
    try:
        data = bridge.run(tool["_bridge"], arguments or {}, None)
        text = json.dumps({"ok": True, "tool": tool["name"], "data": data},
                          ensure_ascii=False, indent=2)
        return {"content": [{"type": "text", "text": text}], "isError": False}
    except bridge.BridgeError as exc:
        text = json.dumps({"ok": False, "tool": tool["name"],
                           "error": {"code": exc.code, "message": exc.message}},
                          ensure_ascii=False, indent=2)
        return {"content": [{"type": "text", "text": text}], "isError": True}
    except Exception as exc:  # noqa: BLE001 - report, never crash the server
        text = json.dumps({"ok": False, "tool": tool["name"],
                           "error": {"code": "UNEXPECTED", "message": f"{type(exc).__name__}: {exc}"}},
                          ensure_ascii=False, indent=2)
        return {"content": [{"type": "text", "text": text}], "isError": True}


def handle(bridge, tools_by_name, request: dict) -> None:
    request_id = request.get("id")
    method = request.get("method")
    params = request.get("params") or {}

    if method == "initialize":
        tool_result(request_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        )
        return

    if method in ("notifications/initialized", "initialized"):
        return  # notification: no reply

    if method == "tools/list":
        tool_result(request_id,
            {
                "tools": [
                    {
                        "name": tool["name"],
                        "description": tool["description"],
                        "inputSchema": tool["inputSchema"],
                    }
                    for tool in tools_by_name.values()
                ]
            },
        )
        return

    if method == "tools/call":
        name = params.get("name") or ""
        tool = tools_by_name.get(name)
        if tool is None:
            error_envelope(request_id, -32602, f"Unknown tool '{name}'.")
            return
        tool_result(request_id, run_tool(bridge, tool, params.get("arguments") or {}))
        return

    if method == "ping":
        tool_result(request_id, {})
        return

    error_envelope(request_id, -32601, f"Method not found: {method}")


def main(argv: list[str] | None = None) -> int:
    # Listing titles are Slovak/Czech/German. A cp1252 console raises
    # UnicodeEncodeError mid-response, which a host reads as a crash, so the
    # protocol streams are pinned to UTF-8 before anything is written.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(Exception):
                reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Deal Hunter MCP server (stdio).")
    parser.add_argument("--list", action="store_true", help="Print the tool list and exit.")
    namespace = parser.parse_args(argv)

    tools = load_tools()
    if namespace.list:
        for tool in tools:
            print(f"{tool['name']:<16} -> bridge:{tool['_bridge']:<9} {tool['description'][:70]}…")
        return 0

    bridge = load_bridge()
    tools_by_name = {tool["name"]: tool for tool in tools}

    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        try:
            request = json.loads(text)
        except json.JSONDecodeError:
            error_envelope(None, -32700, "Invalid JSON.")
            continue
        handle(bridge, tools_by_name, request)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
