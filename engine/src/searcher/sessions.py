"""Saved per-site cookie sessions for sites that need a real browser login."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

def _sessions_dir() -> Path:
    """Cookie files live with the rest of the user's state.

    ``DEAL_HUNTER_SESSIONS`` is set by the bridge to the database's folder, so a
    copied or replaced engine keeps the logins; the default keeps standalone
    engine use working.
    """
    configured = os.environ.get("DEAL_HUNTER_SESSIONS", "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[2] / "data" / "sessions"


SESSION_DIR = _sessions_dir()


def session_path(site_id: str) -> Path:
    """Return the cookie file for one site id."""
    return SESSION_DIR / f"{site_id}.json"


def save_cookies(site_id: str, cookies: list[dict]) -> Path:
    """Persist cookies for *site_id*, creating the folder when needed."""
    path = session_path(site_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cookies, indent=2), encoding="utf-8")
    return path


def remove_session(site_id: str) -> bool:
    """Delete a saved session. Returns True when a file was removed."""
    path = session_path(site_id)
    if path.is_file():
        path.unlink()
        return True
    return False


def known_sites() -> list[str]:
    """Site ids that can have a saved session (configured or adapter-driven)."""
    from src.config import load_config
    from src.searcher.adapters import ADAPTER_REGISTRY

    config = load_config()
    wanted = {s.strip().lower() for s in config.browser.login_sites if s.strip()}
    wanted |= {n for n, c in ADAPTER_REGISTRY.items() if getattr(c, "requires_login", False)}
    wanted |= {w.name.lower() for w in config.search.websites if getattr(w, "enabled", False)}
    return sorted(wanted)


def has_session(site_id: str) -> bool:
    """True when a saved cookie file exists for *site_id*."""
    return session_path(site_id).is_file()


def load_cookies(site_id: str) -> list[dict]:
    """Load saved cookies; a missing or malformed file means no session."""
    path = session_path(site_id)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        logger.warning("Ignoring malformed session for %s: %s", site_id, exc)
        return []
    return data if isinstance(data, list) else []


async def apply_session(context, site_id: str) -> bool:
    """Add saved cookies to *context*. Returns True when cookies were applied."""
    cookies = load_cookies(site_id)
    if not cookies:
        return False
    try:
        await context.add_cookies(cookies)
    except Exception as exc:  # noqa: BLE001 - a bad cookie must not stop a run
        logger.warning("Could not apply session for %s: %s", site_id, exc)
        return False
    return True


__all__ = [
    "SESSION_DIR",
    "apply_session",
    "has_session",
    "load_cookies",
    "session_path",
]
