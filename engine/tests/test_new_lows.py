"""New lows must mean a price actually fell.

The first implementation compared every sighting against the URL's minimum, so
the baseline observation of each listing (the first time we ever saw it) counted
as a "new low". On the live database that produced 25 lows of which 23 had a
price that never changed - noise an alert should not send.
"""

from __future__ import annotations

from datetime import timedelta

from src.domain.deal import Deal
from src.storage.manager import StorageManager
from src.utils.time import utcnow


def _sight(storage: StorageManager, url: str, price: float, minutes_ago: int) -> None:
    """Record one price observation, then back-date it.

    Uses the public sighting API so the run row and the foreign key are handled
    the same way a real search handles them.
    """
    deal = Deal(url=url, title="listing", price_eur=price, site_name="bazos")
    storage.save_deal(deal)
    storage.record_price_sighting(deal, "")
    stamp = (utcnow() - timedelta(minutes=minutes_ago)).isoformat()
    storage.db.execute(
        "UPDATE price_history SET timestamp = ? WHERE url = ? AND timestamp = ("
        "  SELECT MAX(timestamp) FROM price_history WHERE url = ?)",
        (stamp, url, url),
    )


def test_single_sighting_is_not_a_new_low(tmp_path):
    storage = StorageManager(str(tmp_path / "deals.db"))
    _sight(storage, "https://bazos.example/1", 100.0, minutes_ago=5)
    assert storage.detect_new_lows(days=30) == []


def test_unchanged_price_is_not_a_new_low(tmp_path):
    storage = StorageManager(str(tmp_path / "deals.db"))
    _sight(storage, "https://bazos.example/1", 100.0, minutes_ago=60)
    _sight(storage, "https://bazos.example/1", 100.0, minutes_ago=5)
    assert storage.detect_new_lows(days=30) == []


def test_strict_drop_is_a_new_low(tmp_path):
    storage = StorageManager(str(tmp_path / "deals.db"))
    _sight(storage, "https://bazos.example/1", 120.0, minutes_ago=60)
    _sight(storage, "https://bazos.example/1", 95.0, minutes_ago=5)

    lows = storage.detect_new_lows(days=30)

    assert len(lows) == 1
    assert lows[0]["price"] == 95.0


def test_price_that_recovered_is_not_a_new_low(tmp_path):
    storage = StorageManager(str(tmp_path / "deals.db"))
    _sight(storage, "https://bazos.example/1", 90.0, minutes_ago=90)
    _sight(storage, "https://bazos.example/1", 120.0, minutes_ago=60)
    _sight(storage, "https://bazos.example/1", 95.0, minutes_ago=5)

    # 95 is lower than the previous 120 but not a new low: 90 was already seen.
    assert storage.detect_new_lows(days=30) == []


def test_drop_older_than_the_window_is_ignored(tmp_path):
    storage = StorageManager(str(tmp_path / "deals.db"))
    _sight(storage, "https://bazos.example/1", 120.0, minutes_ago=60 * 24 * 40)
    _sight(storage, "https://bazos.example/1", 95.0, minutes_ago=60 * 24 * 40 + 60)

    assert storage.detect_new_lows(days=30) == []
