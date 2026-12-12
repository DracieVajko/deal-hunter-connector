#!/usr/bin/env python3
"""Behavioural smoke test for the bridge.

Runs the real bridge as a subprocess, exactly the way the Node worker does, and
checks the parts that can be verified without a browser: every read-only tool
answers, stdout is exactly one JSON object, error paths carry a code, and the
watchlist round-trip works.

    python tools/check_bridge.py
    python tools/check_bridge.py --with-search     # slow: real browser

A search is opt-in because it opens a browser and can take minutes. No model is
needed or configured: the bridge runs the engine's deterministic path.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "bridge" / "deal_hunter_bridge.py"

failures: list[str] = []
checks = 0


def check(condition: bool, message: str) -> None:
    global checks
    checks += 1
    if not condition:
        failures.append(message)


def call(tool: str, args: dict | None = None, overrides: dict | None = None) -> tuple[int, dict, str]:
    command = [sys.executable, "-u", str(BRIDGE)]
    if overrides:
        command += ["--overrides", json.dumps(overrides, ensure_ascii=False)]
    command.append(tool)
    if args is not None:
        command += ["--json", json.dumps(args, ensure_ascii=False)]
    completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=900)
    payload: dict = {}
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        payload = {}
    return completed.returncode, payload, completed.stderr


def expect_ok(tool: str, args: dict | None = None, overrides: dict | None = None) -> dict:
    code, payload, stderr = call(tool, args, overrides)
    check(payload.get("ok") is True, f"{tool}: expected ok=true, got {payload or stderr[-300:]}")
    check(code == 0, f"{tool}: expected exit 0, got {code}")
    check(payload.get("tool") == tool, f"{tool}: response names tool '{payload.get('tool')}'")
    data = payload.get("data") or {}
    check(isinstance(data, dict), f"{tool}: data must be an object")
    return data


def expect_error(tool: str, args: dict | None, code: str) -> None:
    exit_code, payload, _ = call(tool, args)
    check(payload.get("ok") is False, f"{tool}: expected ok=false")
    error = payload.get("error") or {}
    check(error.get("code") == code, f"{tool}: expected error {code}, got {error.get('code')}")
    check(bool(error.get("message")), f"{tool}: error needs a message")
    check(exit_code != 0, f"{tool}: a failure must not exit 0")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--with-search", action="store_true", help="Also run one live search.")
    options = parser.parse_args()

    status = expect_ok("status")
    check(bool(status.get("engine_dir")), "status: engine_dir is required")
    check("database" in status, "status: database block is required")
    check(status.get("database", {}).get("deals", 0) >= 0, "status: deal count must be a number")
    check("price_history" in status.get("database", {}), "status: price history size is required")
    check(isinstance(status["database"].get("price_tracking_ready"), bool),
          "status: price tracking readiness must be explicit")
    check(len(status["database"].get("price_tracking_note", "")) > 20,
          "status: price tracking note must explain what a zero means")
    check((status.get("judging") or {}).get("mode") == "deterministic",
          "status: judging must be declared deterministic")
    check("llm" not in status, "status: the bridge must not report a model chain")

    health = expect_ok("health")
    check(health.get("engine_ready") is True, "health: the engine must be reported ready")
    check(isinstance(health.get("browsers"), list), "health: browser detection must be reported")
    check(isinstance(health.get("browser_ready"), bool),
          "health: browser readiness must be explicit")
    check(health.get("judging") == "deterministic", "health: no model is probed")
    check("providers" not in health, "health: no model providers are probed")

    sites = expect_ok("sites")
    check(len(sites.get("sites") or []) > 0, "sites: the catalogue must not be empty")
    check(all("id" in site for site in sites.get("sites") or []), "sites: every row needs an id")

    history = expect_ok("history", {"limit": 3})
    check(history.get("returned", 0) <= 3, "history: limit must be respected")
    check(isinstance(history.get("deals"), list), "history: deals must be a list")

    alerts = expect_ok("alerts", {})
    check("counts" in alerts, "alerts: counts block is required")
    check("new_lows_withheld_no_history" in alerts,
          "alerts: must say how many new lows were withheld for lack of history")

    reports = expect_ok("reports", {"limit": 5})
    check("directory" in reports, "reports: directory is required")

    deals = history.get("deals") or []
    if deals:
        deal = expect_ok("deal", {"url": deals[0]["url"], "days": 7})
        check("deal" in deal and "price_history" in deal, "deal: row and history are required")
        check(deal["deal"]["url"] == deals[0]["url"], "deal: must return the requested URL")

        expect_ok("watchlist", {"action": "add", "url": deals[0]["url"], "title": "smoke test", "target_price": 1})
        listed = expect_ok("watchlist", {"action": "list"})
        urls = [item.get("url") for item in listed.get("items") or []]
        check(deals[0]["url"] in urls, "watchlist: the added URL must be listed")
        removed = expect_ok("watchlist", {"action": "remove", "url": deals[0]["url"]})
        check(removed.get("removed") is True, "watchlist: remove must report success")
    else:
        print("note: no stored deals, so deal/watchlist round-trip was skipped")


    login_state = expect_ok("login", {"action": "status"})
    check(login_state.get("action") == "status", "login: status reports its action")
    check(isinstance(login_state.get("shops"), list) and login_state["shops"],
          "login: every sign-in shop is listed")
    check("cdp_reachable" in login_state, "login: CDP reachability is reported")
    check("sessions" in login_state.get("session_dir", ""),
          "login: sessions live beside the database, not inside the engine")
    check(all("session_saved" in row for row in login_state["shops"]),
          "login: each shop states whether a session is saved")

    price_state = expect_ok("prices", {"action": "stats"})
    check("price_history" in price_state, "prices: price_history block is required")
    check(isinstance(price_state["price_history"].get("rows"), int), "prices: row count must be a number")
    check("ready" in price_state["price_history"], "prices: readiness flag is required")

    cache = expect_ok("cache", {"action": "stats"})
    check("entries" in (cache.get("stats") or {}), "cache: stats must report entries")

    # Overrides are applied in memory and reported back, never written to config.yaml.
    overridden = expect_ok(
        "status",
        {},
        {"country": "CZ", "winners": 7, "max_sites": 2,
         "browser_headless": "headless", "shops_disable": ["nay"], "max_rounds": 1,
         "detail_enrichment": "off"},
    )
    applied = (overridden.get("overrides") or {}).get("applied") or []
    for key in ("country", "winners", "max_sites", "browser_headless", "max_rounds",
                "detail_enrichment"):
        check(key in applied, f"overrides: '{key}' must be reported as applied")
    check(overridden["search"]["user_country"] == "CZ", "overrides: country must take effect")
    check(overridden["search"]["winners_count"] == 7, "overrides: winners must take effect")
    check(overridden["search"]["max_rounds"] == 1, "overrides: max_rounds must take effect")
    check("nay" not in overridden["search"]["enabled_sites"], "overrides: shops_disable must take effect")
    check(overridden["browser"]["headless"] is True, "overrides: browser_headless must take effect")

    # A model setting is no longer part of the surface: it must not be applied.
    ignored = expect_ok("status", {}, {"llm_mode": "none", "llm_endpoint": "http://127.0.0.1:1"})
    ignored_keys = (ignored.get("overrides") or {}).get("applied") or []
    check(not any(key.startswith("llm") for key in ignored_keys),
          "overrides: model settings must have no effect")

    # The engine's config.yaml must stay untouched by an override run.
    config_text = (ROOT / "engine" / "config.yaml").read_text(encoding="utf-8")
    check("100.88.219.120" not in config_text, "config.yaml must not point at a dead tailnet endpoint")
    check("65530" not in config_text, "overrides must never be written into config.yaml")


    # The override layer must declare what it patches, install idempotently and
    # be removable — the bridge never edits engine source, so this table is the
    # contract a reader can audit.
    sys.path.insert(0, str(ROOT / "bridge"))
    sys.path.insert(0, str(ROOT / "engine"))  # runtime_patches imports engine symbols
    import runtime_patches  # noqa: E402

    declared = {(row[0], row[1] or "", row[2]) for row in runtime_patches.PATCHED_SYMBOLS}
    check(len(declared) == 6, "patches: six engine symbols are patched, no more")
    check(
        all(why for _, _, _, why in runtime_patches.PATCHED_SYMBOLS),
        "patches: every patched symbol states why",
    )

    class _FakeConfig:
        pass

    state = runtime_patches.install(_FakeConfig(), deterministic=True, ranking_mode="off")
    check(state.deterministic and not state.armed, "patches: deterministic disarms the fallback")
    same = runtime_patches.install(_FakeConfig(), deterministic=True, ranking_mode="off")
    check(same is state, "patches: install is idempotent (same state object)")
    check(runtime_patches.uninstall() is True, "patches: uninstall restores the engine")

    import src.llm.client as client_module

    check(
        getattr(client_module.LLMClient._chat, "__module__", "") != "runtime_patches",
        "patches: _chat is the engine's own again after uninstall",
    )

    # The MCP/HTTP variants import the bridge by path from another directory; a
    # sibling import (runtime_patches) must survive that load order.
    mcp = ROOT / "variants" / "mcp" / "deal_hunter_mcp.py"
    request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "deals_status", "arguments": {}}}) + chr(10)
    mcp_run = subprocess.run(
        [sys.executable, str(mcp)], input=request, capture_output=True, text=True,
        encoding="utf-8", cwd=str(Path.home()), timeout=180,
    )
    check(
        '"result"' in mcp_run.stdout,
        "mcp variant: the bridge must load by path from an unrelated cwd",
    )

    expect_error("search", {}, "MISSING_PROMPT")
    expect_error("search", {"prompt": "x", "condition": "broken"}, "BAD_ARGUMENT")
    expect_error("history", {"limit": "many"}, "BAD_ARGUMENT")
    expect_error("deal", {"url": "https://example.invalid/nothing"}, "DEAL_NOT_FOUND")
    expect_error("nope", {}, "UNKNOWN_TOOL")

    if options.with_search:
        # A search a caller can trust without a model: no network call to any
        # provider, pure keyword search, price ordering, links kept.
        data = expect_ok(
            "search",
            {"prompt": "USB-C 65W charger", "max_sites": 1, "pages_per_site": 1,
             "max_rounds": 1, "winners": 2, "limit": 3, "detail_enrichment": "off"},
        )
        check(data.get("deterministic") is True, "search: deterministic mode reported")
        check(data.get("model_calls_blocked", 0) > 0,
              "search: deterministic mode must intercept model calls")
        check((data.get("ranking") or {}).get("model_answered") is False,
              "search: deterministic mode must not answer with a model")
        check("json_path" in data, "search: a JSON report path is required")
        check(isinstance(data.get("deals"), list), "search: deals must be a list")
        check("database_backup" in data, "search: the database backup must be reported")
        backup = data.get("database_backup")
        if backup:
            check(Path(backup).is_file(), "search: the reported backup file must exist")

    if failures:
        print(f"FAILED {len(failures)} of {checks} checks")
        for item in failures:
            print("  -", item)
        return 1
    print(f"OK {checks} checks")
    return 0


if __name__ == "__main__":
    sys.exit(main())
