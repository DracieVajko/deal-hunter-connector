"""Regression tests for the two ways a run used to destroy data.

Both were found in production, not by the suite:

1. A search discarded every scrape because `_execute_round` mutated the caller's
   dedupe set (covered indirectly by the search-round tests);
2. `prune_missing()` was global, so a bazos-only run deleted alza and nkon rows
   that the run never had a chance to see.

These tests pin the second one, plus the session store the login flow depends on.
"""

from __future__ import annotations

from datetime import timedelta

from src.domain.deal import Deal
from src.storage.manager import StorageManager
from src.utils.time import utcnow


def _deal(url: str, site: str, days_old: int) -> Deal:
    deal = Deal(url=url, title=f"{site} listing", price_eur=100.0, site_name=site)
    return deal


def _seed(storage: StorageManager, site: str, count: int, days_old: int) -> list[str]:
    """Insert *count* deals for *site*, dated *days_old* days in the past."""
    urls = []
    for index in range(count):
        url = f"https://{site}.example/{index}"
        storage.save_deal(_deal(url, site, days_old))
        urls.append(url)
    stamp = (utcnow() - timedelta(days=days_old)).date().isoformat()
    storage.db.execute("UPDATE deals SET last_seen = ? WHERE site_name = ?", (stamp, site))
    return urls


def _count(storage: StorageManager, site: str) -> int:
    row = storage.db.execute(
        "SELECT COUNT(*) FROM deals WHERE site_name = ?", (site,)
    ).fetchone()
    return int(row[0])


def test_prune_is_scoped_to_the_searched_sites(tmp_path):
    storage = StorageManager(str(tmp_path / "deals.db"))
    _seed(storage, "bazos", 5, days_old=60)
    _seed(storage, "alza", 3, days_old=60)

    result = storage.prune_missing(max_age_days=30, sites=["bazos"])

    assert result["pruned"] == 5
    assert _count(storage, "bazos") == 0
    # The shops this run never opened must survive untouched.
    assert _count(storage, "alza") == 3


def test_prune_without_sites_keeps_the_old_global_behaviour(tmp_path):
    storage = StorageManager(str(tmp_path / "deals.db"))
    _seed(storage, "bazos", 2, days_old=60)
    _seed(storage, "alza", 2, days_old=60)

    storage.prune_missing(max_age_days=30)

    assert _count(storage, "bazos") == 0
    assert _count(storage, "alza") == 0


def test_prune_leaves_recent_deals_alone(tmp_path):
    storage = StorageManager(str(tmp_path / "deals.db"))
    _seed(storage, "bazos", 2, days_old=1)

    result = storage.prune_missing(max_age_days=30, sites=["bazos"])

    assert result["pruned"] == 0
    assert _count(storage, "bazos") == 2


def test_session_store_round_trip(tmp_path, monkeypatch):
    from src.searcher import sessions

    monkeypatch.setattr(sessions, "SESSION_DIR", tmp_path / "sessions")

    assert sessions.has_session("ebay") is False
    path = sessions.save_cookies("ebay", [{"name": "c", "value": "1", "domain": ".ebay.de"}])
    assert path.is_file()
    assert sessions.has_session("ebay") is True
    assert sessions.load_cookies("ebay")[0]["name"] == "c"
    assert sessions.remove_session("ebay") is True
    assert sessions.has_session("ebay") is False


def test_sessions_follow_the_configured_directory(tmp_path, monkeypatch):
    """The bridge points this at state/sessions so a replaced engine keeps logins."""
    import importlib

    from src.searcher import sessions

    monkeypatch.setenv("DEAL_HUNTER_SESSIONS", str(tmp_path / "state" / "sessions"))
    reloaded = importlib.reload(sessions)
    try:
        assert reloaded.SESSION_DIR == tmp_path / "state" / "sessions"
    finally:
        monkeypatch.delenv("DEAL_HUNTER_SESSIONS", raising=False)
        importlib.reload(sessions)


def test_watchlist_record_check_writes_price_and_target(tmp_path):
    from src.history.watchlist import WatchlistManager

    manager = WatchlistManager(path=tmp_path / "watchlist.json")
    manager.add_item("https://bazos.example/1", "listing", target_price_eur=100.0)

    item = manager.record_check("https://bazos.example/1", 90.0)

    assert item is not None
    assert item.last_price_eur == 90.0
    assert item.target_price_reached is True
    assert item.price_history[-1]["price_eur"] == 90.0
    # A second manager reading the same file sees the write.
    assert WatchlistManager(path=tmp_path / "watchlist.json").get_item(
        "https://bazos.example/1"
    ).last_price_eur == 90.0


def test_watchlist_record_check_unknown_url_is_ignored(tmp_path):
    from src.history.watchlist import WatchlistManager

    manager = WatchlistManager(path=tmp_path / "watchlist.json")
    assert manager.record_check("https://bazos.example/missing", 10.0) is None
