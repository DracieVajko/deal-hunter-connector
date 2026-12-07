#!/usr/bin/env python3
"""Deal Hunter — local HTTP + OpenAPI surface.

For hosts that cannot speak stdio MCP but *can* call an HTTPS API: ChatGPT custom
GPT Actions, Gemini/Gemma tooling, n8n, Make, a Zapier-ish flow, or any agent
framework with "add an OpenAPI tool".

It serves three things from one process:

    GET  /openapi.json      OpenAPI 3.1 document, one operation per tool
    POST /tools/{name}      run one tool, JSON body = tool arguments
    GET  /health            liveness, engine path, tool count

Bind address is 127.0.0.1 by default and authentication is always on: a token is
required to bind anywhere else, and a fresh one is generated and printed when none
is supplied on loopback. This server runs native code (Playwright, Python):

    DEAL_HUNTER_TOKEN=secret python variants/http/deal_hunter_http.py --port 8791

Long searches do not fit a 30-60 s webhook timeout. Cap them: pass
`max_sites` and `pages_per_site` in the body, or call `deals_history` instead
of `deals_search` when a fresh scrape is not required.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "plugin" / "ghost.json"
BRIDGE = ROOT / "bridge" / "deal_hunter_bridge.py"
SERVER_NAME = "deal-hunter"

# Handled inside the Cindy plugin (plugin settings), not by the bridge. Not
# exposed over HTTP: there is no /kv to write outside Cindy.
LOCAL_ONLY = {"deals_configure"}


def load_bridge():
    spec = importlib.util.spec_from_file_location("deal_hunter_bridge", BRIDGE)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load the bridge from {BRIDGE}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BRIDGE_MODULE = load_bridge()


def manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def tools() -> dict[str, dict]:
    out = {}
    for entry in manifest().get("tools", []):
        name = entry["name"]
        if name in LOCAL_ONLY:
            continue
        out[name] = {
            "name": name,
            "bridge": name[len("deals_"):] if name.startswith("deals_") else name,
            "description": entry.get("description", ""),
            "schema": entry.get("parameters") or {"type": "object", "properties": {}},
        }
    return out


def openapi(host: str) -> dict:
    """Build the document from the manifest so it cannot drift from the tools."""
    paths: dict[str, dict] = {}
    for name, tool in tools().items():
        paths[f"/tools/{name}"] = {
            "post": {
                "operationId": name,
                "summary": name,
                "description": tool["description"],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": tool["schema"]}},
                },
                "responses": {
                    "200": {
                        "description": "Tool envelope: {ok, tool, data} or {ok:false, error}",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "400": {"description": "Bad arguments"},
                },
            }
        }
    paths["/health"] = {
        "get": {
            "operationId": "health",
            "summary": "Liveness and engine state",
            "responses": {"200": {"description": "Server is up"}},
        }
    }
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Deal Hunter",
            "version": manifest().get("version", "0.1.0"),
            "description": manifest().get("description", ""),
        },
        "servers": [{"url": host}],
        "paths": paths,
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    token = ""
    host = "127.0.0.1:8791"

    # -- helpers ------------------------------------------------------
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - stdlib hook
        sys.stderr.write("http %s\n" % (fmt % args))

    def send_json(self, payload: dict, status: int = 200) -> None:  # envelope writer
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def authorised(self) -> bool:
        if not self.token:
            return True
        header = self.headers.get("Authorization", "")
        return header == f"Bearer {self.token}"

    # -- routes -------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 - stdlib hook
        route = urlparse(self.path)
        path = route.path.rstrip("/") or "/"
        if path == "/openapi.json":
            self.send_json(openapi(self.host))
            return
        if path == "/health":
            self.send_json(
                {
                    "ok": True,
                    "server": SERVER_NAME,
                    "tools": len(tools()),
                    "engine": str(BRIDGE_MODULE.resolve_engine_dir(None))
                    if _engine_ok()
                    else None,
                }
            )
            return
        if path in ("/", ""):
            self.send_json({"ok": True, "openapi": "/openapi.json", "tools": "/tools/<name>"})
            return
        self.send_json({"ok": False, "error": {"code": "NOT_FOUND", "message": path}}, 404)

    def do_POST(self) -> None:  # noqa: N802 - stdlib hook
        if not self.authorised():
            self.send_json({"ok": False, "error": {"code": "UNAUTHORISED", "message": "Bearer token required."}}, 401)
            return

        route = urlparse(self.path)
        path = route.path.rstrip("/")
        if not path.startswith("/tools/"):
            self.send_json({"ok": False, "error": {"code": "NOT_FOUND", "message": path}}, 404)
            return

        name = path[len("/tools/"):]
        tool = tools().get(name)
        if tool is None:
            self.send_json(
                {"ok": False, "error": {"code": "UNKNOWN_TOOL", "message": f"No tool '{name}'."}},
                404,
            )
            return

        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            arguments = json.loads(raw or b"{}")
        except json.JSONDecodeError as exc:
            self.send_json({"ok": False, "error": {"code": "BAD_JSON", "message": str(exc)}}, 400)
            return
        if not isinstance(arguments, dict):
            self.send_json({"ok": False, "error": {"code": "BAD_BODY", "message": "Body must be a JSON object."}}, 400)
            return

        overrides = {}
        override_header = self.headers.get("X-Deal-Hunter-Overrides", "")
        if override_header:
            try:
                overrides = json.loads(override_header)
            except json.JSONDecodeError:
                self.send_json(
                    {"ok": False, "error": {"code": "BAD_OVERRIDES", "message": "X-Deal-Hunter-Overrides must be JSON."}},
                    400,
                )
                return

        try:
            data = BRIDGE_MODULE.run(tool["bridge"], arguments, None, overrides)
            self.send_json({"ok": True, "tool": name, "data": data})
        except BRIDGE_MODULE.BridgeError as exc:
            self.send_json({"ok": False, "tool": name, "error": {"code": exc.code, "message": exc.message}}, 400)
        except Exception as exc:  # noqa: BLE001 - never kill the server on one call
            self.send_json(
                {"ok": False, "tool": name, "error": {"code": "UNEXPECTED", "message": f"{type(exc).__name__}: {exc}"}},
                500,
            )


def _engine_ok() -> bool:
    try:
        BRIDGE_MODULE.resolve_engine_dir(None)
        return True
    except Exception:  # noqa: BLE001
        return False


def main(argv: list[str] | None = None) -> int:
    # Log lines can carry Slovak/Czech titles; keep the console from raising.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(Exception):
                reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Deal Hunter HTTP + OpenAPI server.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8791)
    parser.add_argument("--token", default=os.environ.get("DEAL_HUNTER_TOKEN", ""),
                        help="Bearer token required on /tools/* (default: DEAL_HUNTER_TOKEN).")
    options = parser.parse_args(argv)

    token = (options.token or "").strip()
    loopback = options.host in ("127.0.0.1", "::1", "localhost")
    if not token:
        if not loopback:
            print(
                "Refusing to start: this server runs native code (Playwright, Python) and "
                f"binds {options.host}. Set DEAL_HUNTER_TOKEN or pass --token.",
                file=sys.stderr,
            )
            return 2
        # Loopback-only, but still authenticated: print a fresh token once so the
        # caller can paste it into ChatGPT/curl without inventing one.
        token = secrets.token_urlsafe(24)
        print(f"Generated token for this run: {token}", file=sys.stderr)
        print("  reuse it with DEAL_HUNTER_TOKEN=<token> to keep clients working.",
              file=sys.stderr)

    Handler.token = token
    Handler.host = f"{options.host}:{options.port}"
    server = ThreadingHTTPServer((options.host, options.port), Handler)
    print(f"Deal Hunter HTTP on http://{Handler.host}", file=sys.stderr)
    print(f"  OpenAPI: http://{Handler.host}/openapi.json", file=sys.stderr)
    print(f"  Tools:   {len(tools())}", file=sys.stderr)
    if not loopback:
        print("  Bound to a non-loopback address: every /tools call needs the token.",
              file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("stopping", file=sys.stderr)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
