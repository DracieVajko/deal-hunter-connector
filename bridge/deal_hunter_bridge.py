#!/usr/bin/env python3
"""Deal Hunter bridge — one JSON in, one JSON out.

This file is the single seam between the Auto Deal Researcher engine (the
Python project vendored under ``engine/``) and every agent surface that wants
to use it: the Cindy plugin's Node worker, the stdio MCP variant, and a
Claude Code / Codex skill calling the CLI directly.

Design rules
------------
* The engine is never modified. The bridge adds a ``sys.path`` entry and
  changes into the engine directory, then calls the engine's own public
  functions (``run_search``, ``StorageManager``, ``PriceTracker`` ...).
* Exactly one JSON object is written to stdout per run. Anything the engine
  prints (rich tables, typer echoes, warnings) is redirected to stderr, so a
  caller can always parse stdout with a single ``json.loads``.
* Failures are structured: ``{"ok": false, "error": {"code", "message"}}``.
  A traceback goes to stderr, never to stdout.
* Read-only by default. Only ``search`` and ``watchlist add/remove`` write
  anything, and ``search`` writes reports, never the engine's source.

Usage
-----
    python deal_hunter_bridge.py status
    python deal_hunter_bridge.py search --json '{"prompt": "Mini PC 32 GB"}'
    python deal_hunter_bridge.py history --since-days 7 --limit 5
    python deal_hunter_bridge.py --engine-dir /path/to/engine sites

Every tool accepts ``--json '{...}'`` (merged last, wins), ``--key value``
pairs (kebab-case becomes snake_case) and bare ``--flag`` / ``--no-flag``
booleans.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import logging
import os
import shutil
import sys
import traceback
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any

BRIDGE_VERSION = "1.0.0"

# Every tool the bridge exposes. Kept in one place so the manifest, the MCP
# variant and the tests cannot drift apart.
TOOLS: dict[str, str] = {
    "status": "Engine, config and vault-free health summary. No network.",
    "health": "Probe the configured LLM providers and the local browser.",
    "sites": "Marketplace catalogue with enabled state and profile readiness.",
    "search": "Run one deal search and return the ranked report.",
    "history": "Deals and runs already stored in the engine database.",
    "deal": "One stored deal with its price history and trend.",
    "alerts": "Price drops, new lows, fake promos and user alert rules.",
    "watchlist": "List, add, remove or trend watched listings.",
    "reports": "List stored reports or read the newest one.",
    "cache": "Inspect or clear the engine's response cache.",
    "prices": "Price-tracking state, and seed it from the deals already stored.",
    "login": "Which shops need a sign-in, and open a visible browser to do it once.",
}


class BridgeError(Exception):
    """A failure the caller can act on, carrying a stable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# Settings the plugin may override without editing the engine's config.yaml.
# "Override, never rewrite": the engine file stays the user's, and every value
# below is applied in memory for the duration of one process.
OVERLAY_KEYS = (
    "country",
    "winners",
    "max_sites",
    "pages_per_site",
    "max_rounds",
    "domain",
    "condition_default",
    "llm_mode",
    "llm_endpoint",
    "llm_model",
    "browser_id",
    "browser_headless",
    "cdp_endpoint",
    "shops_enable",
    "shops_disable",
    "detail_enrichment",
    "ranking_fallback",
    # Defaults an unattended run should not have to repeat:
    "alerts_days",
    "alerts_threshold_pct",
    "watchlist_alert_pct",
    "search_limit",
    "prune_after_days",
)


def clean_overrides(raw: dict | None) -> dict:
    """Keep only known keys with usable values."""
    clean: dict[str, Any] = {}
    for key in OVERLAY_KEYS:
        value = (raw or {}).get(key)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        clean[key] = value
    return clean


def apply_overlay(config, overrides: dict) -> list[str]:
    """Apply plugin overrides to a loaded config and return what changed.

    Called from two places: once for read-only tools, and once inside the
    wrapper around the engine's own config loader so a search sees the same
    values. Returns the keys that actually took effect, which is what `status`
    reports as overridden.
    """
    applied: list[str] = []
    if not overrides:
        return applied

    search = getattr(config, "search", None)
    if search is not None:
        if "country" in overrides:
            search.user_country = str(overrides["country"]).upper()
            applied.append("country")
        if "winners" in overrides:
            search.winners_count = int(overrides["winners"])
            applied.append("winners")
        if "max_sites" in overrides:
            search.max_sites = int(overrides["max_sites"])
            applied.append("max_sites")
        if "pages_per_site" in overrides:
            search.pages_per_site = int(overrides["pages_per_site"])
            applied.append("pages_per_site")
        if "max_rounds" in overrides:
            search.max_rounds = int(overrides["max_rounds"])
            applied.append("max_rounds")
        if "condition_default" in overrides:
            search.default_filters = dict(search.default_filters or {})
            search.default_filters["condition"] = str(overrides["condition_default"])
            applied.append("condition_default")

        enable = as_name_set(overrides.get("shops_enable"))
        disable = as_name_set(overrides.get("shops_disable"))
        if enable or disable:
            changed = 0
            for site in search.websites:
                name = (site.name or "").lower()
                if name in disable:
                    site.enabled = False
                    changed += 1
                elif name in enable:
                    site.enabled = True
                    changed += 1
            if changed:
                applied.append("shops")

    if "prune_after_days" in overrides and search is not None:
        search.prune_after_days = int(overrides["prune_after_days"])
        applied.append("prune_after_days")

    output = getattr(config, "output", None)
    if output is not None and "domain" in overrides:
        output.domain = str(overrides["domain"])
        applied.append("domain")

    llm = getattr(config, "llm", None)
    if llm is not None:
        endpoint = overrides.get("llm_endpoint")
        model = overrides.get("llm_model")
        if endpoint or model:
            if not llm.local:
                applied_note = "llm_endpoint" if endpoint else "llm_model"
                applied.append(applied_note + "_skipped_no_local")
            else:
                primary = llm.local[0]
                if endpoint:
                    primary.endpoint = str(endpoint).rstrip("/")
                    applied.append("llm_endpoint")
                if model:
                    primary.model = str(model)
                    applied.append("llm_model")
        mode = overrides.get("llm_mode")
        if mode in ("local", "cloud", "none"):
            # Consumed by search (the engine's own CLI applies it per run) and
            # reported by status; it is not stored on the config model, which
            # would reject an unknown field.
            applied.append("llm_mode")

    for default_key in ("alerts_days", "alerts_threshold_pct",
                        "watchlist_alert_pct", "search_limit", "prune_after_days"):
        if default_key in overrides:
            # Consumed by the tools themselves, not by the engine config.
            applied.append(default_key)

    if "ranking_fallback" in overrides:
        # Consumed by tool_search; recorded here so status can report it.
        applied.append("ranking_fallback")

    # Detail pages are the slowest part of a bazos run (one navigation per
    # listing). ADS_BAZOS_DETAILS is the adapter's own switch, read per call.
    if "detail_enrichment" in overrides:
        enabled = as_bool(overrides["detail_enrichment"])
        os.environ["ADS_BAZOS_DETAILS"] = "1" if enabled else "0"
        applied.append("detail_enrichment")

    browser = getattr(config, "browser", None)
    if browser is not None:
        if overrides.get("browser_id"):
            browser.browser_id = str(overrides["browser_id"])
            applied.append("browser_id")
        headless = overrides.get("browser_headless")
        if headless not in (None, "", "default"):
            browser.headless = as_bool(headless)
            applied.append("browser_headless")
        if overrides.get("cdp_endpoint"):
            browser.cdp_endpoint = str(overrides["cdp_endpoint"])
            applied.append("cdp_endpoint")

    return applied


def as_name_set(value: Any) -> set[str]:
    if value is None or value == "":
        return set()
    if isinstance(value, str):
        items = value.replace(";", ",").split(",")
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = [value]
    return {str(item).strip().lower() for item in items if str(item).strip()}


def as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on", "headless")


# ----------------------------------------------------------------------------
# Plumbing
# ----------------------------------------------------------------------------


def resolve_engine_dir(explicit: str | None) -> Path:
    """Find the engine directory without guessing silently."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env = os.environ.get("DEAL_HUNTER_ENGINE", "").strip()
    if env:
        candidates.append(Path(env).expanduser())
    here = Path(__file__).resolve()
    candidates.append(here.parent.parent / "engine")
    candidates.append(here.parent / "engine")

    for candidate in candidates:
        resolved = candidate.resolve()
        if (resolved / "src" / "cli" / "app.py").is_file():
            return resolved
    raise BridgeError(
        "ENGINE_NOT_FOUND",
        "No Auto Deal Researcher engine found. Pass --engine-dir, set "
        "DEAL_HUNTER_ENGINE, or keep the engine next to bridge/ in engine/. "
        f"Tried: {[str(c) for c in candidates]}",
    )


def to_jsonable(value: Any, _depth: int = 0) -> Any:
    """Convert engine objects (dataclasses, enums, paths) to JSON values."""
    if _depth > 8:
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (datetime,)):
        return value.isoformat()
    if is_dataclass(value) and not isinstance(value, type):
        return {k: to_jsonable(v, _depth + 1) for k, v in asdict(value).items()}
    if isinstance(value, dict):
        return {str(k): to_jsonable(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_jsonable(v, _depth + 1) for v in value]
    # sqlite3.Row and similar mapping-like rows
    if hasattr(value, "keys") and callable(value.keys):
        try:
            return {str(k): to_jsonable(value[k], _depth + 1) for k in value.keys()}
        except Exception:  # noqa: BLE001 - fall through to str()
            pass
    return str(value)


class Engine:
    """Lazily imported engine handles, bound to one engine directory."""

    def __init__(self, directory: Path, overrides: dict | None = None) -> None:
        self.dir = directory
        self._original_cwd = Path.cwd()
        self.overrides = clean_overrides(overrides)
        self.applied_overrides: list[str] = []
        self._config = None
        self._storage = None
        self._browser = None
        self._search_patched = False
        os.chdir(self.dir)
        if str(self.dir) not in sys.path:
            sys.path.insert(0, str(self.dir))


    # -- config ---------------------------------------------------------
    def config(self):
        if self._config is None:
            from src.config import load_config

            config_file = Path(os.environ.get("DEAL_HUNTER_CONFIG", "config.yaml"))
            if not config_file.is_absolute():
                config_file = self.dir / config_file
            config = load_config(str(config_file))
            self.applied_overrides = apply_overlay(config, self.overrides)
            # Keep currency conversion table in sync with config, exactly as
            # the engine's own CLI does before a run.
            from src.searcher.currency import set_rates

            search = getattr(config, "search", None)
            set_rates(getattr(search, "currency_rates", None))
            self._config = config
            # Cookie sessions follow the database (state/sessions), not the code.
            os.environ.setdefault("DEAL_HUNTER_SESSIONS", str(self.db_path().parent / "sessions"))
        return self._config

    def browser(self):
        """A BrowserManager bound to this engine, created on demand."""
        if getattr(self, "_browser", None) is None:
            from src.browser.manager import BrowserManager

            self._browser = BrowserManager(self.config())
        return self._browser

    def watchlist_path(self) -> Path:
        """The watchlist file sits beside the database, not inside the engine copy."""
        return self.db_path().parent / "watchlist.json"

    def restore_cwd(self) -> None:
        """Put the process back where the caller left it.

        The engine resolves config, database and report paths relative to its
        own directory, so the bridge chdirs there; a long-lived MCP/HTTP worker
        would otherwise hand a changed working directory to whatever runs next.
        """
        with contextlib.suppress(OSError):
            os.chdir(self._original_cwd)

    def reload_config(self):
        self._config = None
        return self.config()

    def patch_search_loader(self) -> None:
        """Make the engine's own search load the config with overrides applied.

        ``run_search`` calls a module-level ``_load_config`` and would otherwise
        read config.yaml untouched, so plugin settings would silently stop at
        the tools that load config themselves. This wraps that one function for
        the life of this process; nothing on disk changes.
        """
        if self._search_patched or not self.overrides:
            return
        # ``src/cli/__init__.py`` rebinds the name ``app`` on the package to the
        # Typer instance, so ``src.cli.app`` is not the module. Go through
        # importlib, which returns the real module from sys.modules.
        import importlib

        app_module: Any = importlib.import_module("src.cli.app")

        original = app_module._load_config
        engine = self

        def patched(*args, **kwargs):
            config = original(*args, **kwargs)
            engine.applied_overrides = apply_overlay(config, engine.overrides)
            return config

        app_module._load_config = patched
        self._search_patched = True

    # -- storage --------------------------------------------------------
    def storage(self):
        if self._storage is None:
            from src.storage.manager import StorageManager

            db_path = self.config().storage.db_path
            path = Path(db_path)
            if not path.is_absolute():
                path = self.dir / db_path
            self._storage = StorageManager(str(path))
        return self._storage

    def db_path(self) -> Path:
        path = Path(self.config().storage.db_path)
        return path if path.is_absolute() else self.dir / path


# ----------------------------------------------------------------------------
# Ranking and the no-model fallback
# ----------------------------------------------------------------------------


# The override layer lives in bridge/runtime_patches.py: one table of patched
# symbols, one idempotent install(), one uninstall(). This module only decides
# which mode a call runs in and reports what the layer observed.
# This module is executed as a script (worker) and imported by path (MCP/HTTP),
# so its own directory has to be importable before asking for a sibling module.
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import runtime_patches  # noqa: E402  (same directory as this file)

logger = logging.getLogger(__name__)


def install_ranking_hooks(config, mode: str, sample_limit: int = 40) -> runtime_patches.PatchState:
    """Backwards-compatible entry point: ranking mode only, model allowed."""
    return runtime_patches.install(
        config,
        deterministic=False,
        ranking_mode=mode,
        sample_limit=sample_limit,
    )


# ----------------------------------------------------------------------------
# Tools
# ----------------------------------------------------------------------------


def tool_status(engine: Engine, args: dict) -> dict:
    config = engine.config()
    search = config.search
    storage = engine.storage()

    deals = storage.get_all_deals()
    # "0 price drops" means two very different things depending on this number:
    # no price history at all (nothing to compare) or a quiet week (a real
    # answer). Status has to say which one it is, or an agent will report
    # "no changes" when the truth is "no data".
    try:
        rows = storage.db.execute("SELECT COUNT(*) FROM price_history").fetchone()
        price_history_rows = int(rows[0]) if rows else 0
    except Exception:  # noqa: BLE001 - a missing table is 0 history, not a crash
        price_history_rows = 0
    try:
        rows = storage.db.execute("SELECT COUNT(*) FROM alert_rules WHERE is_active = 1").fetchone()
        active_rules = int(rows[0]) if rows else 0
    except Exception:  # noqa: BLE001
        active_rules = 0

    by_site: dict[str, int] = {}
    conditions: dict[str, int] = {}
    for deal in deals:
        by_site[deal.site_name or "?"] = by_site.get(deal.site_name or "?", 0) + 1
        conditions[deal.condition or "?"] = conditions.get(deal.condition or "?", 0) + 1

    browsers: list[dict] = []
    try:
        from src.browser.browsers import detect_all

        for profile, path in detect_all():
            browsers.append(
                {
                    "id": getattr(profile, "id", ""),
                    "name": getattr(profile, "name", ""),
                    "installed": bool(path),
                    "path": path or "",
                }
            )
    except Exception as exc:  # noqa: BLE001 - browser detection is best effort
        browsers = [{"error": str(exc)}]

    watchlist_count = 0
    try:
        from src.history.watchlist import WatchlistManager

        watchlist_count = len(WatchlistManager(path=engine.watchlist_path()).get_all())
    except Exception:  # noqa: BLE001 - watchlist is optional
        watchlist_count = 0

    primary_local = config.llm.local[0] if config.llm.local else None
    overridden = sorted(set(engine.applied_overrides))
    return {
        "engine_dir": str(engine.dir),
        "bridge_version": BRIDGE_VERSION,
        "python": sys.version.split()[0],
        "config_file": str(Path(os.environ.get("DEAL_HUNTER_CONFIG", "config.yaml"))),
        "overrides": {
            "requested": engine.overrides,
            "applied": overridden,
            "note": "Applied in memory for this call only; config.yaml is never rewritten.",
        },
        "search": {
            "user_country": search.user_country,
            "winners_count": search.winners_count,
            "max_sites": search.max_sites,
            "pages_per_site": search.pages_per_site,
            "max_rounds": search.max_rounds,
            "enabled_sites": [
                site.name for site in search.websites if getattr(site, "enabled", False)
            ],
            "all_sites": [site.name for site in search.websites],
            "default_filters": to_jsonable(search.default_filters),
            "output_domain": config.output.domain,
        },
        "llm": {
            "local": [
                {"type": item.type, "endpoint": item.endpoint, "model": item.model}
                for item in config.llm.local
            ],
            "api_fallback": [
                {"provider": item.provider, "model": item.model, "key_env": item.api_key_env,
                 "key_set": bool(os.environ.get(item.api_key_env, "").strip())}
                for item in config.llm.api_fallback
            ],
            "mode": engine.overrides.get("llm_mode") or "auto",
            "primary_endpoint": primary_local.endpoint if primary_local else "",
            "primary_model": primary_local.model if primary_local else "",
        },
        "browser": {
            "browser_id": config.browser.browser_id or "",
            "headless": bool(config.browser.headless),
            "cdp_endpoint": config.browser.cdp_endpoint,
            "user_data_dir": config.browser.user_data_dir,
        },
        "database": {
            "path": str(engine.db_path()),
            "deals": len(deals),
            "by_site": dict(sorted(by_site.items(), key=lambda kv: -kv[1])[:8]),
            "by_condition": dict(sorted(conditions.items(), key=lambda kv: -kv[1])),
            "newest_seen": max((d.last_seen for d in deals), default=""),
            "runs": len(storage.get_all_runs(limit=500)),
            "price_history": price_history_rows,
            "active_alert_rules": active_rules,
            "price_tracking_ready": price_history_rows > 0,
            "price_tracking_note": (
                "Price history has rows, so drops and new lows are real answers."
                if price_history_rows
                else "Price history is empty: drops, new lows and fake promos can only "
                     "report 0 because there is nothing to compare yet, not because "
                     "nothing changed."
            ),
        },
        "watchlist_items": watchlist_count,
        "browsers": browsers,
        "output_dir": config.output.directory,
    }


def tool_health(engine: Engine, args: dict) -> dict:
    config = engine.config()
    local = bool(args.get("local", True))
    cloud = bool(args.get("cloud", True))
    local_timeout = float(args.get("local_timeout", 10.0))
    cloud_timeout = float(args.get("cloud_timeout", 20.0))

    from src.llm.health import run_checks

    statuses = asyncio.run(
        run_checks(
            config,
            local=local,
            cloud=cloud,
            local_timeout=local_timeout,
            request_timeout=cloud_timeout,
        )
    )

    browsers: list[dict] = []
    try:
        from src.browser.browsers import detect_all, resolve

        selected_path, _note = resolve(None)
        for profile, path in detect_all():
            browsers.append(
                {
                    "id": getattr(profile, "id", ""),
                    "name": getattr(profile, "name", ""),
                    "installed": bool(path),
                }
            )
        selected = selected_path
    except Exception as exc:  # noqa: BLE001
        selected = None
        browsers = [{"error": str(exc)}]

    providers = []
    for status in statuses:
        providers.append(
            {
                "provider": getattr(status, "provider", ""),
                "kind": getattr(status, "kind", ""),
                "status": getattr(status, "status", ""),
                "model": getattr(status, "model", ""),
                "latency_s": round(float(getattr(status, "latency", 0.0) or 0.0), 2),
                "detail": getattr(status, "detail", ""),
                "hint": getattr(status, "hint", ""),
            }
        )
    healthy = [p for p in providers if p["status"] == "ok"]
    return {
        "providers": providers,
        "healthy_count": len(healthy),
        "search_ready": bool(healthy),
        "browsers": browsers,
        "selected_browser": selected,
    }


def tool_sites(engine: Engine, args: dict) -> dict:
    config = engine.config()
    from src.searcher.site_registry import SITES
    from src.searcher.site_profiles import load_profiles

    profiles = load_profiles()
    configured = {site.name: site for site in config.search.websites}
    rows = []
    for spec in SITES:
        cfg = configured.get(spec.id)
        rows.append(
            {
                "id": spec.id,
                "name": spec.name,
                "base_url": spec.base_url,
                "status": spec.status,
                "country": spec.country,
                "currency": spec.currency,
                "seller_type": spec.seller_type,
                "has_warranty": spec.has_warranty,
                "categories": list(spec.categories),
                "conditions": list(spec.conditions),
                "enabled": bool(cfg.enabled) if cfg else False,
                "configured": cfg is not None,
                "profile_ready": spec.id in profiles,
                "notes": spec.notes,
            }
        )
    # Configured sites that the catalogue does not know about (custom entries).
    known = {spec.id for spec in SITES}
    extras = [
        {
            "id": name,
            "name": name,
            "base_url": site.base_url,
            "status": "custom",
            "enabled": bool(site.enabled),
            "configured": True,
            "profile_ready": name in profiles,
        }
        for name, site in configured.items()
        if name not in known
    ]
    return {
        "sites": rows + extras,
        "enabled": [r["id"] for r in rows + extras if r.get("enabled")],
        "profiles_loaded": sorted(profiles.keys()),
        "user_country": config.search.user_country,
    }


def _record_sightings(engine: Engine, rows: list[dict], run_id: str = "") -> int:
    """Write one price_history row per listing.

    The engine only records a sighting when ``save_deal`` is given a run id, and
    its own pipeline never passes one — so a search used to find twenty listings
    and leave ``price_history`` empty. Every price alert is computed from that
    table, which is why they always reported zero. This records the observation
    the search just made: the price that was actually on the page.
    """
    if not rows:
        return 0
    from src.searcher.adapters.base import Deal

    storage = engine.storage()
    recorded = 0
    for row in rows:
        url = (row or {}).get("url")
        if not url:
            continue
        deal = Deal(
            url=url,
            title=row.get("title") or "",
            price_eur=float(row.get("price_eur") or 0.0),
            currency=row.get("currency") or "EUR",
            condition=row.get("condition") or "unknown",
            category=row.get("category") or "general",
            site_name=row.get("site_name") or "",
        )
        try:
            if storage.record_price_sighting(deal, run_id) is not None:
                recorded += 1
        except Exception as exc:  # noqa: BLE001 - one bad row must not fail the run
            logger.warning("Could not record a price sighting for %s: %s", url, exc)
    return recorded


def _backup_database(engine: Engine, keep: int = 5) -> str | None:
    """Copy the deal database before a search touches it.

    The engine prunes deals it did not see, so a run that finds nothing can
    delete real history; a copy is cheap and the loss is not. Old backups are
    pruned to `keep`.
    """
    try:
        db_path = engine.db_path()
        if not db_path.is_file():
            return None
        folder = db_path.parent / "backup"
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        target = folder / f"deals-{stamp}.db"
        shutil.copy2(db_path, target)
        backups = sorted(folder.glob("deals-*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in backups[keep:]:
            with contextlib.suppress(OSError):
                stale.unlink()
        return str(target)
    except OSError as exc:
        logger.warning("Could not back up the deal database: %s", exc)
        return None


def _candidate_rows(
    scraped: list[dict], kept: list[dict], filtered: list[dict]
) -> list[dict]:
    """Every listing the search saw, with its link and what became of it.

    A search that keeps nothing has still found adverts a person can open. The
    report only lists what survived ranking, so when the model rejects the batch
    the links vanished and the answer could describe the market but not point at
    one advert. Each row therefore carries the url, the price and a status, plus
    the engine's reason when it recorded one.
    """
    reasons = {
        row.get("url"): row.get("reason") for row in filtered or [] if row.get("url")
    }
    kept_urls = {row.get("url") for row in kept or [] if row.get("url")}
    rows = []
    seen: set[str] = set()
    for row in scraped or []:
        url = row.get("url")
        # The ranking layer records the same listing on every pass it makes, so
        # the raw list repeats urls; a candidate list with duplicates is noise.
        if not url or url in seen:
            continue
        seen.add(url)
        status = "kept" if url in kept_urls else "not_kept"
        rows.append(
            {
                **row,
                "status": status,
                "reason": reasons.get(url)
                or (
                    ""
                    if status == "kept"
                    else "Dropped before the report; read the listing yourself."
                ),
            }
        )
    rows.sort(key=lambda item: (item.get("price_eur") or 0))
    return rows


def _write_candidates(outcome, rows: list[dict]) -> dict:
    """Write the candidate list next to the report so the links outlive the chat."""
    if not rows or not getattr(outcome, "json_path", None):
        return {}
    base = Path(outcome.json_path)
    md_path = base.with_name(f"{base.stem}-candidates.md")
    json_path = base.with_name(f"{base.stem}-candidates.json")
    lines = [
        "# Candidates",
        "",
        f"{len(rows)} listings this search saw, kept or not. "
        "Kept ones are in the report; the rest are here with their links.",
        "",
        "| Price | Status | Listing | Shop | Note |",
        "|---|---|---|---|---|",
    ]
    for row in rows:
        mark = "kept" if row.get("status") == "kept" else "not kept"
        price = row.get("price_eur")
        price_text = f"{price:.0f} €" if isinstance(price, (int, float)) else "?"
        title = (row.get("title") or "listing").replace("|", "/")
        note = (row.get("reason") or "").replace("|", "/")
        lines.append(
            f"| {price_text} | {mark} | [{title}]({row.get('url')}) | "
            f"{row.get('site_name') or ''} | {note} |"
        )
    try:
        md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        json_path.write_text(
            json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    except OSError as exc:
        logger.warning("Could not write the candidate list: %s", exc)
        return {}
    return {"md_path": str(md_path), "json_path": str(json_path)}


def tool_search(engine: Engine, args: dict) -> dict:
    prompt = (args.get("prompt") or "").strip()
    if not prompt:
        raise BridgeError("MISSING_PROMPT", "search needs a non-empty 'prompt'.")

    sites = args.get("sites") or None
    if isinstance(sites, str):
        sites = [s.strip() for s in sites.split(",") if s.strip()]

    engine.config()
    engine.patch_search_loader()

    backup_path = None if args.get("backup") is False else _backup_database(engine)

    # The engine caches scraped pages for an hour, including runs that scraped
    # nothing — which makes the next "search now" return the same empty list
    # without opening a browser. An interactive tool must not do that, so a
    # search is fresh by default and `fresh: false` opts back into the cache.
    cache_cleared = None
    if args.get("fresh") is not False:
        try:
            engine.config()
            from src.searcher.search_cache import SearchCache

            cache_cleared = SearchCache().clear()
        except Exception as exc:  # noqa: BLE001 - a cache problem must not block a search
            logger.warning("Could not clear the search cache: %s", exc)

    # A scrape must never silently become an empty report: see RankingState.
    ranking_mode = str(
        args.get("ranking_fallback")
        or engine.overrides.get("ranking_fallback")
        or "auto"
    ).lower()
    requested_mode = str(
        args.get("llm") or engine.overrides.get("llm_mode") or "auto"
    ).lower()
    deterministic = requested_mode == "none"
    # One install for the whole call: deterministic and ranking are flags on the
    # same layer, not two competing wrappers around LLMClient._chat.
    ranking_state = runtime_patches.install(
        engine.config(),
        deterministic=deterministic,
        ranking_mode="off" if deterministic else ranking_mode,
        overlay_applier=lambda config: apply_overlay(config, engine.overrides),
    )

    # Imported here so a broken optional dependency cannot break --help/status.
    from src.cli.app import run_search

    llm_mode = None if deterministic else (args.get("llm") or engine.overrides.get("llm_mode") or None)
    kwargs: dict[str, Any] = {
        "condition": args.get("condition") or "any",
        "category": args.get("category"),
        "winners": args.get("winners"),
        "output_format": args.get("output_format"),
        "min_price": as_str(args.get("min_price")),
        "max_price": as_str(args.get("max_price")),
        "brand": args.get("brand"),
        "location": args.get("location"),
        "shipping": args.get("shipping"),
        "seller_type": args.get("seller_type"),
        "sort": args.get("sort"),
        "extra_filters": args.get("extra_filters"),
        "country": args.get("country"),
        "max_sites": args.get("max_sites"),
        "sites": sites,
        "llm_mode": llm_mode,
        "debug": bool(args.get("debug", False)),
        "domain": args.get("domain"),
    }
    kwargs = {k: v for k, v in kwargs.items() if v is not None}

    try:
        outcome = asyncio.run(run_search(prompt, **kwargs))
    except SystemExit as exc:  # the engine calls typer.Exit on bad input
        raise BridgeError("SEARCH_REJECTED", f"Search refused (exit {exc.code}).") from None
    except Exception as exc:  # noqa: BLE001 - surface the engine's own words
        raise BridgeError("SEARCH_FAILED", f"{type(exc).__name__}: {exc}") from exc
    finally:
        # Leave the process with a stock engine: a long-lived MCP/HTTP worker
        # must not carry this call's mode into the next one.
        runtime_patches.uninstall()

    payload: dict = {}
    if outcome.json_path and Path(outcome.json_path).is_file():
        try:
            payload = json.loads(Path(outcome.json_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BridgeError("REPORT_UNREADABLE", f"{outcome.json_path}: {exc}") from None

    limit = int(
        args.get("max_deals") or args.get("limit")
        or engine.overrides.get("search_limit") or 15
    )
    deals = payload.get("deals") or []
    # Every search is a price observation. Record it, or price tracking can
    # never have a second data point and every alert stays at zero forever.
    sightings = _record_sightings(engine, deals) if deals else 0
    candidates = _candidate_rows(
        ranking_state.scraped, deals, payload.get("filtered_out") or []
    )
    candidate_paths = _write_candidates(outcome, candidates)
    return {
        "prompt": prompt,
        "deal_count": outcome.deal_count,
        "sites_searched": outcome.sites,
        "results_dir": outcome.results_dir,
        "json_path": outcome.json_path,
        "md_path": outcome.md_path,
        "database_backup": backup_path,
        "site_plan": payload.get("site_plan"),
        "price_alerts": payload.get("price_alerts") or [],
        "deals": deals[:limit],
        "deals_truncated": max(0, len(deals) - limit),
        "filtered_out_count": payload.get("filtered_out_count", 0),
        "cache_cleared": cache_cleared,
        "price_sightings_recorded": sightings,
        "deterministic": deterministic,
        "model_calls_blocked": ranking_state.blocked_calls,
        "ranking": ranking_state.as_dict(),
        # Every listing the search saw, each with its link, so an empty report
        # never means an answer without anything to open.
        "candidates": candidates,
        "candidates_total": len(candidates),
        "candidates_md_path": candidate_paths.get("md_path"),
        "candidates_json_path": candidate_paths.get("json_path"),
    }


def as_str(value: Any) -> str | None:
    return None if value is None else str(value)


def tool_history(engine: Engine, args: dict) -> dict:
    storage = engine.storage()
    since_days = int(args.get("since_days") or 0)
    site = (args.get("site") or "").lower().strip()
    condition = (args.get("condition") or "").lower().strip()
    query = (args.get("q") or "").lower().strip()
    min_price = args.get("min_price")
    max_price = args.get("max_price")
    limit = int(args.get("max_deals") or args.get("limit") or 20)

    cutoff = ""
    if since_days > 0:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=since_days)).isoformat()

    rows = []
    for deal in storage.get_all_deals():
        if cutoff and (deal.last_seen or "") < cutoff:
            continue
        if site and site not in (deal.site_name or "").lower():
            continue
        if condition and condition not in (deal.condition or "").lower():
            continue
        if query and query not in (deal.title or "").lower():
            continue
        if min_price is not None and float(deal.price_eur or 0) < float(min_price):
            continue
        if max_price is not None and float(deal.price_eur or 0) > float(max_price):
            continue
        rows.append(
            {
                "url": deal.url,
                "title": deal.title,
                "price_eur": deal.price_eur,
                "effective_price_eur": deal.effective_price_eur,
                "price_kind": deal.price_kind,
                "condition": deal.condition,
                "category": deal.category,
                "site_name": deal.site_name,
                "seller_name": deal.seller_name,
                "availability": deal.availability,
                "first_seen": deal.first_seen,
                "last_seen": deal.last_seen,
                "times_seen": deal.times_seen,
            }
        )

    sort = (args.get("sort") or "last_seen").lower()
    if sort in ("price", "price_asc"):
        rows.sort(key=lambda r: (r["effective_price_eur"] or r["price_eur"] or 0))
    elif sort == "price_desc":
        rows.sort(key=lambda r: (r["effective_price_eur"] or r["price_eur"] or 0), reverse=True)
    elif sort == "first_seen":
        rows.sort(key=lambda r: r["first_seen"] or "", reverse=True)
    else:
        rows.sort(key=lambda r: r["last_seen"] or "", reverse=True)

    total = len(rows)
    runs = [
        to_jsonable(run) for run in storage.get_all_runs(limit=int(args.get("runs") or 5))
    ]
    return {
        "total_matching": total,
        "returned": min(total, limit),
        "filters": {
            "since_days": since_days,
            "site": site,
            "condition": condition,
            "q": query,
            "min_price": min_price,
            "max_price": max_price,
            "sort": sort,
        },
        "deals": rows[:limit],
        "recent_runs": runs,
    }


def tool_deal(engine: Engine, args: dict) -> dict:
    url = (args.get("url") or "").strip()
    if not url:
        raise BridgeError("MISSING_URL", "deal needs a 'url'.")
    storage = engine.storage()
    stored = storage.get_deal_by_url(url)
    if stored is None:
        raise BridgeError("DEAL_NOT_FOUND", f"No stored deal for {url}")

    days = int(args.get("days") or 30)
    history = storage.get_price_history(url, days=days)
    trend: dict = {}
    try:
        trend = storage.get_price_trend(url, days=days)
    except Exception as exc:  # noqa: BLE001 - trend is a nice-to-have
        trend = {"error": f"{type(exc).__name__}: {exc}"}

    rule = None
    try:
        rule = storage.get_price_alert_rule(url)
    except Exception:  # noqa: BLE001
        rule = None

    return {
        "deal": to_jsonable(stored),
        "price_history": to_jsonable(history),
        "trend": to_jsonable(trend),
        "alert_rule": to_jsonable(rule),
        "days": days,
    }


def tool_alerts(engine: Engine, args: dict) -> dict:
    from src.intelligence.price_tracker import PriceTracker

    storage = engine.storage()
    tracker = PriceTracker(storage)
    days = int(args.get("days") or engine.overrides.get("alerts_days") or 7)
    threshold = float(
        args.get("threshold_pct") or engine.overrides.get("alerts_threshold_pct") or 5.0
    )
    low_days = int(args.get("low_days") or 30)
    promo_threshold = float(args.get("promo_threshold_pct") or 30.0)

    def collect(fn, *fn_args, **fn_kwargs) -> list:
        try:
            return [to_jsonable(item) for item in fn(*fn_args, **fn_kwargs)]
        except Exception as exc:  # noqa: BLE001 - one bad check must not hide the rest
            return [{"error": f"{type(exc).__name__}: {exc}"}]

    # The engine calls any single observation a "new low", because one sighting
    # is trivially the lowest price ever seen. Keep those out of the answer and
    # say how many were held back, so a seeded baseline does not look like a
    # market event.
    new_lows = collect(tracker.check_new_lows, days=low_days)
    withheld_lows = 0
    if new_lows:
        try:
            counts = {
                row[0]: int(row[1])
                for row in storage.db.execute(
                    "SELECT url, COUNT(*) FROM price_history GROUP BY url"
                ).fetchall()
            }
        except Exception:  # noqa: BLE001 - without counts, do not filter
            counts = {}
        if counts:
            kept, dropped = [], 0
            for item in new_lows:
                meta = item.get("metadata") if isinstance(item, dict) else None
                url = (meta or {}).get("url") if isinstance(meta, dict) else None
                if url and counts.get(url, 0) < 2:
                    dropped += 1
                    continue
                kept.append(item)
            new_lows, withheld_lows = kept, dropped

    result: dict[str, Any] = {
        "price_drops": collect(tracker.check_price_drops, threshold_pct=threshold, days=days),
        "new_lows": new_lows,
        "new_lows_withheld_no_history": withheld_lows,
        "fake_promos": collect(tracker.check_fake_promos, threshold_pct=promo_threshold, days=low_days),
        "rules": collect(storage.list_price_alert_rules),
    }

    max_price = args.get("below_price")
    if max_price is not None:
        result["below_price"] = collect(
            tracker.get_deals_below_price,
            max_price_eur=float(max_price),
            condition=args.get("condition") or "any",
        )
    target = args.get("target_price")
    if target is not None:
        result["nearing_target"] = collect(
            tracker.get_deals_nearing_target,
            target_price_eur=float(target),
            margin_pct=float(args.get("margin_pct") or 5.0),
        )
    result["counts"] = {
        key: len(result[key]) for key in ("price_drops", "new_lows", "fake_promos", "rules")
    }
    if withheld_lows:
        result["note"] = (
            f"{withheld_lows} listing(s) were withheld from new_lows because they have only "
            "one price observation. A new low needs at least two sightings to mean anything."
        )
    return result


async def _check_watched(engine: "Engine", storage, manager, urls: list[str]) -> list[dict]:
    """Re-read the price of each watched listing, in the engine's own browser."""
    from src.cli.commands.watch import _fetch_product

    browser = engine.browser()
    page = await browser.get_page(session_id="watchlist")
    results: list[dict] = []
    try:
        for url in urls:
            info = await _fetch_product(page, url)
            price = info.get("price")
            item = manager.record_check(url, price)
            if price is not None:
                try:
                    from src.domain.deal import Deal

                    storage.record_price_sighting(
                        Deal(url=url, title=info.get("title") or url, price_eur=price,
                             site_name="watchlist", condition="any"),
                        "",
                    )
                except Exception as exc:  # noqa: BLE001 - history is a bonus
                    logger.debug("Could not record a sighting for %s: %s", url, exc)
            title = (info.get("title") or "").strip()
            gone = price is None and ("404" in title.lower() or "nenájdená" in title.lower())
            results.append(
                {
                    "url": url,
                    "title": title,
                    "gone": gone,
                    "price_eur": price,
                    "stock": info.get("stock"),
                    "target_price_eur": getattr(item, "target_price_eur", None),
                    "target_price_reached": getattr(item, "target_price_reached", None),
                    "error": info.get("error"),
                }
            )
    finally:
        await page.close()
        await browser.close()
    return results


def tool_watchlist(engine: Engine, args: dict) -> dict:
    from src.history.watchlist import WatchlistManager

    storage = engine.storage()
    manager = WatchlistManager(storage=storage, path=engine.watchlist_path())
    action = (args.get("action") or "list").lower()

    if action == "list":
        items = [to_jsonable(item) for item in manager.get_all()]
        items.sort(key=lambda item: item.get("added_at") or "", reverse=True)
        limit = int(args.get("max_items") or args.get("limit") or 50)
        return {"count": len(items), "items": items[:limit]}

    if action == "add":
        url = (args.get("url") or "").strip()
        if not url:
            raise BridgeError("MISSING_URL", "watchlist add needs a 'url'.")
        item = manager.add_item(
            url=url,
            title=args.get("title") or url,
            target_price_eur=float(args.get("target_price") or 0.0),
            condition=args.get("condition") or "any",
            category=args.get("category") or "any",
            site_name=args.get("site_name") or "",
            alert_threshold_pct=float(
                args.get("alert_threshold_pct")
                or engine.overrides.get("watchlist_alert_pct")
                or 5.0
            ),
        )
        return {"added": True, "item": to_jsonable(item)}

    if action == "remove":
        url = (args.get("url") or "").strip()
        if not url:
            raise BridgeError("MISSING_URL", "watchlist remove needs a 'url'.")
        return {"removed": manager.remove_item(url), "url": url}

    if action == "check":
        urls = [(args.get("url") or "").strip()] if args.get("url") else [
            item.url for item in manager.get_all()
        ]
        urls = [u for u in urls if u]
        if not urls:
            return {"action": "check", "checked": 0, "results": [],
                    "note": "The watchlist is empty, so there was nothing to check."}
        import asyncio

        results = asyncio.run(_check_watched(engine, storage, manager, urls))
        return {
            "action": "check",
            "checked": len(results),
            "below_target": [r for r in results if r.get("target_price_reached")],
            "gone": [r for r in results if r.get("gone")],
            "results": results,
        }

    if action == "trend":
        url = (args.get("url") or "").strip()
        if not url:
            raise BridgeError("MISSING_URL", "watchlist trend needs a 'url'.")
        return {"url": url, "trend": to_jsonable(manager.get_price_trend(url, days=int(args.get("days") or 30)))}

    raise BridgeError("BAD_ACTION", f"Unknown watchlist action '{action}' (list|add|remove|trend).")


def tool_reports(engine: Engine, args: dict) -> dict:
    config = engine.config()
    base = Path(config.output.directory)
    if not base.is_absolute():
        base = engine.dir / base
    if not base.exists():
        return {"directory": str(base), "reports": [], "count": 0}

    files: list[Path] = [p for p in base.rglob("*") if p.suffix in (".md", ".json", ".csv", ".xlsx")]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    limit = int(args.get("max_files") or args.get("limit") or 10)
    listed = [
        {
            "path": str(path),
            "name": path.name,
            "suffix": path.suffix,
            "size": path.stat().st_size,
            "modified": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
        }
        for path in files[:limit]
    ]

    content = ""
    if args.get("read"):
        target = Path(args.get("path") or "") if args.get("path") else newest_file(files, ".md")
        if target is None:
            raise BridgeError("NO_REPORT", "No report available to read.")
        if not target.is_absolute():
            target = base / target
        if not target.is_file():
            raise BridgeError("NO_REPORT", f"Report not found: {target}")
        text = target.read_text(encoding="utf-8", errors="replace")
        max_chars = int(args.get("max_chars") or 20000)
        content = text[:max_chars]
        listed.insert(0, {"path": str(target), "name": target.name, "suffix": target.suffix,
                          "size": target.stat().st_size, "modified": ""})

    return {
        "directory": str(base),
        "count": len(files),
        "reports": listed[:limit],
        "content": content,
    }


def newest_file(files: list[Path], suffix: str) -> Path | None:
    for path in files:
        if path.suffix == suffix:
            return path
    return None


def tool_cache(engine: Engine, args: dict) -> dict:
    """Inspect or clear the engine's response cache.

    An empty search result is sometimes a stale cache entry from an earlier,
    interrupted run — that is the one failure mode where clearing state is the
    correct answer rather than a cover-up. Read by default.
    """
    engine.config()
    from src.searcher.search_cache import SearchCache

    cache = SearchCache()
    action = (args.get("action") or "stats").lower()
    if action == "clear":
        cleared = cache.clear()
        return {"cleared": cleared, "stats": to_jsonable(cache.stats()), "action": "clear"}
    if action != "stats":
        raise BridgeError("BAD_ACTION", f"Unknown cache action '{action}' (stats|clear).")
    return {"action": "stats", "stats": to_jsonable(cache.stats())}


def tool_login(engine: Engine, args: dict) -> dict:
    """Sign in to a shop once, and report which shops are ready.

    ``status`` lists the shops that need a login, which of them already have
    saved cookies, and whether a user-owned browser is reachable over CDP.
    ``open`` launches a visible browser at the shop's sign-in page, waits
    `seconds` for the human, then stores the cookies.
    """
    action = (args.get("action") or "status").lower()
    if action not in ("status", "open", "forget"):
        raise BridgeError("BAD_ACTION", f"Unknown login action '{action}' (status|open|forget).")

    engine.config()
    from src.searcher import sessions as session_store

    if action == "forget":
        site = (args.get("site") or "").strip().lower()
        if not site:
            raise BridgeError("MISSING_ARGUMENT", "login forget needs 'site'.")
        removed = session_store.remove_session(site)
        return {"action": "forget", "site": site, "removed": removed}

    known = session_store.known_sites()
    rows = [
        {
            "site": site,
            "session_saved": session_store.has_session(site),
            "cookies": len(session_store.load_cookies(site)),
            "file": str(session_store.session_path(site)),
        }
        for site in known
    ]

    cdp_endpoint = engine.config().browser.cdp_endpoint
    cdp_reachable = _cdp_reachable(cdp_endpoint)
    result = {
        "action": action,
        "session_dir": str(session_store.SESSION_DIR),
        "cdp_endpoint": cdp_endpoint,
        "cdp_reachable": cdp_reachable,
        "shops": rows,
        "ready": [row["site"] for row in rows if row["session_saved"]],
    }
    if action == "status":
        result["note"] = (
            "A saved session is reused automatically. If your own browser is already "
            "signed in, start it with --remote-debugging-port=9222 and the engine will "
            "attach to it instead of using its own profile."
            if not cdp_reachable
            else "A browser is answering on the CDP endpoint: the engine will attach to "
            "it, so every login in that profile is already available."
        )
        return result

    site = (args.get("site") or "").strip().lower()
    if not site:
        raise BridgeError("MISSING_ARGUMENT", "login open needs 'site'.")
    seconds = int(args.get("seconds") or 240)
    seconds = max(30, min(seconds, 840))

    import asyncio

    from src.browser.browsers import resolve

    url = _login_url(engine, site)
    executable, note = resolve(None)
    saved = asyncio.run(_interactive_login(engine, site, url, seconds, executable))
    result.update(
        {
            "site": site,
            "url": url,
            "seconds": seconds,
            "browser": executable or note,
            "cookies_saved": saved,
            "session_saved": saved > 0,
        }
    )
    return result


def _cdp_reachable(endpoint: str) -> bool:
    """True when something answers on the DevTools endpoint."""
    if not endpoint:
        return False
    try:
        import requests

        response = requests.get(f"{endpoint.rstrip('/')}/json/version", timeout=2)
        return response.status_code == 200
    except Exception:  # noqa: BLE001 - unreachable is the normal case
        return False


def _login_url(engine: Engine, site: str) -> str:
    """The page a human should see when signing in to *site*."""
    from src.searcher.site_registry import by_id

    spec = by_id(site)
    if spec is not None:
        return spec.base_url
    for website in engine.config().search.websites:
        if (website.name or "").lower() == site:
            return website.base_url
    raise BridgeError("UNKNOWN_SITE", f"No shop or catalogue entry named '{site}'.")


async def _interactive_login(
    engine: Engine, site: str, url: str, seconds: int, executable: str | None
) -> int:
    """Open a visible browser, let the human sign in, then save the cookies."""
    import asyncio

    from playwright.async_api import async_playwright

    from src.searcher import sessions as session_store

    config = engine.config()
    profile = Path(config.browser.user_data_dir)
    if not profile.is_absolute():
        profile = engine.dir / profile
    profile.mkdir(parents=True, exist_ok=True)

    logger.info("Opening %s for %s — sign in, then wait for it to close", url, site)
    async with async_playwright() as playwright:
        launch: dict = {
            "user_data_dir": str(profile),
            "headless": False,
            "viewport": {"width": 1440, "height": 900},
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        if executable:
            launch["executable_path"] = executable
        context = await playwright.chromium.launch_persistent_context(**launch)
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            # Give the human time; the browser is visible, so the clock is theirs.
            await asyncio.sleep(seconds)
            cookies = await context.cookies()
        finally:
            await context.close()

    if cookies:
        session_store.save_cookies(site, cookies)
    return len(cookies)


def tool_prices(engine: Engine, args: dict) -> dict:
    """Inspect price tracking, or seed it from the deals already stored.

    ``backfill`` writes one baseline sighting per stored listing that has no
    history yet, using the price that is already in the database — it invents
    nothing. Without at least one baseline, "no price drops" is unfalsifiable.
    """
    action = (args.get("action") or "stats").lower()
    if action not in ("stats", "backfill"):
        raise BridgeError("BAD_ACTION", f"Unknown prices action '{action}' (stats|backfill).")

    storage = engine.storage()
    stats = storage.db.execute(
        "SELECT COUNT(*), COUNT(DISTINCT url), MIN(timestamp), MAX(timestamp) FROM price_history"
    ).fetchone()
    total = int(stats[0] or 0)

    recorded = 0
    if action == "backfill":
        rows = storage.db.execute(
            """
            SELECT url, title, price_eur, currency, condition, category, site_name
            FROM deals
            WHERE price_eur > 0
              AND url NOT IN (SELECT DISTINCT url FROM price_history)
            """
        ).fetchall()
        recorded = _record_sightings(
            engine,
            [dict(row) for row in rows],
            run_id=f"backfill-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}",
        )
        stats = storage.db.execute(
            "SELECT COUNT(*), COUNT(DISTINCT url), MIN(timestamp), MAX(timestamp) FROM price_history"
        ).fetchone()
        total = int(stats[0] or 0)

    return {
        "action": action,
        "backfilled": recorded,
        "price_history": {
            "rows": total,
            "urls": int(stats[1] or 0),
            "oldest": stats[2] or "",
            "newest": stats[3] or "",
            "ready": total > 0,
        },
        "note": (
            "A drop needs at least two sightings of the same listing on different days. "
            "A single baseline means alerts can start working from the next run."
            if total
            else "No price history at all: run a search, or backfill from stored deals, "
                 "before trusting a zero from deals_alerts."
        ),
    }


TOOL_IMPL = {
    "status": tool_status,
    "health": tool_health,
    "sites": tool_sites,
    "search": tool_search,
    "history": tool_history,
    "deal": tool_deal,
    "alerts": tool_alerts,
    "watchlist": tool_watchlist,
    "reports": tool_reports,
    "cache": tool_cache,
    "prices": tool_prices,
    "login": tool_login,
}


# ----------------------------------------------------------------------------
# Argument parsing
# ----------------------------------------------------------------------------


def parse_tool_args(raw: list[str]) -> dict:
    """Turn ``--key value`` / ``--flag`` / ``--json '{}'`` into a dict."""
    args: dict[str, Any] = {}
    index = 0
    while index < len(raw):
        token = raw[index]
        if not token.startswith("--"):
            raise BridgeError("BAD_ARGUMENT", f"Expected a --flag, got '{token}'.")
        key = token[2:]
        if "=" in key:
            key, inline = key.split("=", 1)
            value: Any = _coerce(inline)
            index += 1
        elif key.startswith("no-"):
            args[key[3:].replace("-", "_")] = False
            index += 1
            continue
        elif index + 1 < len(raw) and not raw[index + 1].startswith("--"):
            value = _coerce(raw[index + 1])
            index += 2
        else:
            value = True
            index += 1

        name = key.replace("-", "_")
        if name == "json":
            if not isinstance(value, str):
                raise BridgeError("BAD_ARGUMENT", "--json needs a JSON object string.")
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError as exc:
                raise BridgeError("BAD_ARGUMENT", f"--json is not valid JSON: {exc}") from None
            if not isinstance(parsed, dict):
                raise BridgeError("BAD_ARGUMENT", "--json must contain an object.")
            args.update(parsed)
        else:
            args[name] = value
    return args


def _coerce(text: str) -> Any:
    lowered = text.strip().lower()
    if lowered in ("true", "yes"):
        return True
    if lowered in ("false", "no"):
        return False
    if lowered in ("null", "none"):
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        pass
    try:
        return float(text)
    except (TypeError, ValueError):
        return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="deal_hunter_bridge",
        description="JSON bridge to the Auto Deal Researcher engine.",
    )
    parser.add_argument("--engine-dir", help="Engine directory (default: ../engine).")
    parser.add_argument(
        "--overrides",
        default="",
        help="JSON object of plugin settings applied in memory (see OVERLAY_KEYS).",
    )
    parser.add_argument("--version", action="version", version=f"deal-hunter-bridge {BRIDGE_VERSION}")
    parser.add_argument("tool", nargs="?", help=", ".join(TOOLS))
    parser.add_argument("args", nargs=argparse.REMAINDER, help="Tool arguments.")
    return parser


def manifest_path() -> Path:
    """The plugin manifest, whether the bridge runs from the repository or from
    an installed package.

    In the repository the bridge sits beside `plugin/`, so the manifest is one
    level up and back down; a package ships the bridge inside `plugin/`, so the
    manifest is simply one level up. Nothing here guesses at content: a path is
    used only when the file exists.
    """
    base = Path(__file__).resolve().parent.parent
    for candidate in (base / "plugin" / "ghost.json", base / "ghost.json"):
        if candidate.is_file():
            return candidate
    return base / "plugin" / "ghost.json"


_SCHEMAS_CACHE: dict[str, dict] | None = None


def tool_schemas() -> dict[str, dict]:
    """Load the argument schemas the plugin manifest publishes.

    The manifest is the single source of truth for what a tool accepts, so the
    bridge validates against it instead of keeping a second copy. When the file
    is not next to the bridge (a bare checkout of bridge/ alone), validation is
    skipped rather than guessed.
    """
    global _SCHEMAS_CACHE
    if _SCHEMAS_CACHE is not None:
        return _SCHEMAS_CACHE
    schemas: dict[str, dict] = {}
    try:
        manifest = json.loads(manifest_path().read_text(encoding="utf-8"))
        for entry in manifest.get("tools", []):
            name = entry.get("name", "")
            verb = name[len("deals_"):] if name.startswith("deals_") else name
            parameters = entry.get("parameters") or {}
            if verb and parameters:
                schemas[verb] = parameters
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("Tool schemas unavailable (%s); skipping argument validation", exc)
    _SCHEMAS_CACHE = schemas
    return schemas


_JSON_TYPES: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "array": list,
    "object": dict,
}


def validate_arguments(tool: str, args: dict) -> None:
    """Reject arguments that the manifest says are invalid.

    Only what the manifest actually declares is enforced: required keys, enums
    and primitive types. Unknown keys are logged rather than rejected, because
    callers have historically passed extras (and rejecting them silently would
    be a breaking change in a patch fix).
    """
    schema = tool_schemas().get(tool)
    if not schema:
        return
    properties = schema.get("properties") or {}

    for required in schema.get("required") or []:
        value = args.get(required)
        if value is None or (isinstance(value, str) and not value.strip()):
            # search.prompt keeps its established code so existing callers and
            # the plugin's hint table do not need a migration for a validation fix.
            code = "MISSING_PROMPT" if (tool == "search" and required == "prompt") else "MISSING_ARGUMENT"
            raise BridgeError(code, f"{tool} needs '{required}'.")

    for key, value in args.items():
        spec = properties.get(key)
        if spec is None:
            logger.debug("%s: ignoring undeclared argument %r", tool, key)
            continue
        if value is None:
            continue

        allowed = spec.get("enum")
        if allowed and value not in allowed:
            raise BridgeError(
                "BAD_ARGUMENT",
                f"{tool}.{key} must be one of {', '.join(map(str, allowed))}; got {value!r}.",
            )

        expected = spec.get("type")
        python_type = _JSON_TYPES.get(expected or "")
        if python_type is None:
            continue
        assert isinstance(python_type, (type, tuple))  # narrowed for mypy
        # bool is a subclass of int; do not let true pass as an integer.
        if expected == "integer" and isinstance(value, bool):
            raise BridgeError("BAD_ARGUMENT", f"{tool}.{key} must be an integer.")
        if not isinstance(value, python_type):
            raise BridgeError(
                "BAD_ARGUMENT",
                f"{tool}.{key} must be of type {expected}.",
            )

        if expected == "array" and isinstance(value, list):
            item_type = _JSON_TYPES.get(((spec.get("items") or {}).get("type")) or "")
            if isinstance(item_type, type) and any(not isinstance(item, item_type) for item in value):
                raise BridgeError(
                    "BAD_ARGUMENT",
                    f"{tool}.{key} must be a list of {(spec.get('items') or {}).get('type')}.",
                )


def run(tool: str, args: dict, engine_dir: str | None, overrides: dict | None = None) -> dict:
    if tool not in TOOL_IMPL:
        raise BridgeError("UNKNOWN_TOOL", f"Unknown tool '{tool}'. Known: {', '.join(TOOLS)}")
    validate_arguments(tool, args or {})
    engine = Engine(resolve_engine_dir(engine_dir), overrides)
    try:
        return TOOL_IMPL[tool](engine, args)
    finally:
        engine.restore_cwd()


def main(argv: list[str] | None = None) -> int:
    real_stdout = sys.stdout
    # Everything the engine prints — rich tables, typer echoes, warnings —
    # leaves through stderr, so stdout carries exactly one JSON object.
    sys.stdout = sys.stderr
    # INFO by default: the worker forwards stderr lines as progress, which is
    # what keeps a long search from looking dead to the host. DEAL_HUNTER_LOG
    # turns it down (WARNING) or up (DEBUG).
    level_name = os.environ.get("DEAL_HUNTER_LOG", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(stream=sys.stderr, level=level,
                        format="%(levelname)s %(name)s: %(message)s")
    for stream in (sys.stderr, real_stdout):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(Exception):
                reconfigure(encoding="utf-8", errors="replace")

    parser = build_parser()
    try:
        namespace = parser.parse_args(argv)
    except SystemExit as exc:  # --help and --version
        sys.stdout = real_stdout
        return int(exc.code or 0)

    if not namespace.tool:
        sys.stdout = real_stdout
        real_stdout.write(json.dumps({
            "ok": True,
            "bridge_version": BRIDGE_VERSION,
            "tools": [{"name": name, "description": text} for name, text in TOOLS.items()],
        }, ensure_ascii=False) + "\n")
        return 0

    try:
        overrides: dict = {}
        if namespace.overrides:
            try:
                parsed = json.loads(namespace.overrides)
            except json.JSONDecodeError as exc:
                raise BridgeError("BAD_ARGUMENT", f"--overrides is not valid JSON: {exc}") from None
            if not isinstance(parsed, dict):
                raise BridgeError("BAD_ARGUMENT", "--overrides must be a JSON object.")
            overrides = parsed
        args = parse_tool_args(namespace.args)
        data = run(namespace.tool, args, namespace.engine_dir, overrides)
        response = {"ok": True, "tool": namespace.tool, "data": to_jsonable(data)}
        code = 0
    except BridgeError as exc:
        response = {
            "ok": False,
            "tool": namespace.tool,
            "error": {"code": exc.code, "message": exc.message},
        }
        code = 2
    except Exception as exc:  # noqa: BLE001 - never let a traceback reach stdout
        traceback.print_exc(file=sys.stderr)
        response = {
            "ok": False,
            "tool": namespace.tool,
            "error": {"code": "UNEXPECTED", "message": f"{type(exc).__name__}: {exc}"},
        }
        code = 1

    sys.stdout = real_stdout
    real_stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
    real_stdout.flush()
    return code


if __name__ == "__main__":
    raise SystemExit(main())
