"""Migration regressions: existing installs must not crash on save_deal."""

import sqlite3

from src.searcher.adapters.base import Deal
from src.searcher.pricing import ShippingQuote, build_price_quote
from src.storage.manager import StorageManager
from src.storage.schema import (
    DEALS_COLUMNS,
    PRICE_HISTORY_COLUMNS,
    SCHEMA_VERSION,
    get_db,
)


def _make_legacy_db(path):
    """A v2 database created before the `currency` column existed."""
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE deals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            price_eur REAL NOT NULL,
            condition TEXT,
            category TEXT,
            site_name TEXT,
            first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL,
            times_seen INTEGER DEFAULT 1
        );
        CREATE TABLE runs (
            id TEXT PRIMARY KEY, prompt TEXT NOT NULL, condition TEXT,
            category TEXT, started_at TEXT NOT NULL, completed_at TEXT,
            total_deals INTEGER DEFAULT 0, new_deals INTEGER DEFAULT 0,
            status TEXT DEFAULT 'running', error_message TEXT
        );
        CREATE TABLE alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
            rule_name TEXT NOT NULL, message TEXT NOT NULL,
            severity TEXT DEFAULT 'info', sent INTEGER DEFAULT 0, sent_at TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE price_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, deal_id INTEGER NOT NULL,
            url TEXT NOT NULL, price_eur REAL NOT NULL,
            original_price_eur REAL, original_currency TEXT DEFAULT 'EUR',
            condition TEXT, availability TEXT, seller_name TEXT,
            seller_rating REAL, shipping_cost_eur REAL, run_id TEXT NOT NULL,
            timestamp TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE migrations (version INTEGER PRIMARY KEY,
                                 applied_at TEXT DEFAULT (datetime('now')));
        INSERT INTO migrations (version) VALUES (2);
    """)
    conn.commit()
    conn.close()


def test_legacy_db_gains_missing_columns(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    _make_legacy_db(db_path)

    db = get_db(db_path)
    cols = {r[1] for r in db.execute("PRAGMA table_info(deals)")}
    assert DEALS_COLUMNS.keys() <= cols, "every column the manager writes must exist"
    history_cols = {r[1] for r in db.execute("PRAGMA table_info(price_history)")}
    assert PRICE_HISTORY_COLUMNS.keys() <= history_cols
    assert db.execute("SELECT MAX(version) FROM migrations").fetchone()[0] == SCHEMA_VERSION


def test_save_deal_works_on_legacy_db(tmp_path):
    """Regression: this raised 'table deals has no column named currency'."""
    db_path = str(tmp_path / "legacy.db")
    _make_legacy_db(db_path)

    storage = StorageManager(db_path)
    storage.save_deal(Deal(url="https://x/1", title="DJI", price_eur=339.0,
                           condition="new", category="electronics", site_name="alza"))

    saved = storage.get_deal_by_url("https://x/1")
    assert saved is not None
    assert saved.price_eur == 339.0
    assert saved.currency if hasattr(saved, "currency") else True


def test_save_deal_persists_effective_price_and_kind(tmp_path):
    storage = StorageManager(str(tmp_path / "deals.db"))
    deal = Deal(
        url="https://x/1",
        title="X",
        price_eur=100.0,
        price_quote=build_price_quote(
            100.0, shipping=ShippingQuote(cost_eur=5.0)
        ),
    )
    storage.save_deal(deal)

    saved = storage.get_deal_by_url("https://x/1")
    assert saved.effective_price_eur == 105.0
    assert saved.price_kind == "regular"
    assert saved.shipping_cost_eur == 5.0


def test_legacy_rows_read_as_effective_equal_to_listed(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    _make_legacy_db(db_path)
    storage = StorageManager(db_path)
    storage.save_deal(
        Deal(url="https://x/1", title="DJI", price_eur=339.0, condition="new")
    )

    saved = storage.get_deal_by_url("https://x/1")
    assert saved.effective_price_eur == 339.0
    assert saved.price_kind == "unknown"


def test_migration_preserves_existing_rows(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    _make_legacy_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO deals (url, title, price_eur, first_seen, last_seen)"
        " VALUES ('https://old/1', 'Old', 10.0, '2026-01-01', '2026-01-01')"
    )
    conn.commit()
    conn.close()

    StorageManager(db_path)
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM deals").fetchone()[0] == 1
    conn.close()


def test_migration_is_idempotent(tmp_path):
    db_path = str(tmp_path / "x.db")
    get_db(db_path)
    db2 = get_db(db_path)  # second open must not fail
    assert "currency" in {r[1] for r in db2.execute("PRAGMA table_info(deals)")}
    assert db2.execute("SELECT MAX(version) FROM migrations").fetchone()[0] == SCHEMA_VERSION


def _make_v7_db(path):
    """Create a database already migrated to version 7 (no priority column)."""
    db = get_db(path)
    # Downgrade: drop the priority column that migration 8 added, reset version.
    try:
        db.execute("ALTER TABLE scheduled_jobs DROP COLUMN priority")
    except Exception:  # noqa: BLE001 - older schemas may not have the table
        pass
    db.execute("DELETE FROM migrations WHERE version = ?", (SCHEMA_VERSION,))
    db.execute("INSERT INTO migrations (version) VALUES (7)")
    db.close()


def test_v7_db_upgrades_to_v8(tmp_path):
    db_path = str(tmp_path / "v7.db")
    _make_v7_db(db_path)

    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT MAX(version) FROM migrations").fetchone()[0] == 7
    conn.close()

    db = get_db(db_path)
    assert db.execute("SELECT MAX(version) FROM migrations").fetchone()[0] == SCHEMA_VERSION
    cols = {r[1] for r in db.execute("PRAGMA table_info(scheduled_jobs)")}
    assert "priority" in cols
    db.close()


def test_v7_db_upgrades_preserving_job_data(tmp_path):
    db_path = str(tmp_path / "v7data.db")
    _make_v7_db(db_path)

    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO scheduled_jobs (id, prompt, mode, trigger, trigger_value, "
        "every_unit, enabled, next_run_at) VALUES "
        "('job-1', 'test prompt', 'watchdog', 'at', '05:00', 'minutes', 1, "
        "'2026-01-01T05:00:00+00:00')"
    )
    conn.commit()
    conn.close()

    db = get_db(db_path)
    row = db.execute("SELECT * FROM scheduled_jobs WHERE id = 'job-1'").fetchone()
    assert row is not None
    assert row["prompt"] == "test prompt"
    assert row["priority"] == "normal"  # default applied by migration 8
    db.close()


def test_v8_db_is_idempotent(tmp_path):
    db_path = str(tmp_path / "v8.db")
    get_db(db_path)  # creates v8
    db2 = get_db(db_path)  # second open must not fail
    assert db2.execute("SELECT MAX(version) FROM migrations").fetchone()[0] == SCHEMA_VERSION
    cols = {r[1] for r in db2.execute("PRAGMA table_info(scheduled_jobs)")}
    assert "priority" in cols
    db2.close()