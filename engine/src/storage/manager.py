"""SQLite storage manager for deal deduplication and history."""

import json
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from src.domain.deal import Deal
from src.searcher.pricing import comparable_price
from src.storage.schema import get_db
from src.utils.time import today_iso, utcnow, utcnow_iso, utcnow_stamp


@dataclass
class StoredDeal:
    url: str
    title: str
    price_eur: float
    condition: str
    category: str
    site_name: str
    first_seen: str      # ISO date
    last_seen: str       # ISO date
    times_seen: int = 1
    availability: str = "unknown"
    seller_name: str = ""
    seller_rating: float = 0.0
    shipping_cost_eur: float = 0.0
    original_currency: str = "EUR"
    metadata: str = "{}"
    effective_price_eur: float = 0.0
    price_kind: str = "unknown"


@dataclass
class PriceHistoryEntry:
    id: int
    deal_id: int
    url: str
    price_eur: float
    original_price_eur: float | None
    original_currency: str
    condition: str
    availability: str
    seller_name: str
    seller_rating: float
    shipping_cost_eur: float
    run_id: str
    timestamp: str
    effective_price_eur: float = 0.0
    price_kind: str = "unknown"


@dataclass
class RunRecord:
    id: str
    prompt: str
    condition: str
    category: str
    started_at: str
    completed_at: str | None
    total_deals: int
    new_deals: int
    status: str
    error_message: str | None


def _row_to_stored_deal(row) -> StoredDeal:
    """Map a deals row to StoredDeal, tolerating extra/missing columns.

    The deals table has an autoincrement ``id`` primary key while ``url`` is
    only UNIQUE, so rows must be selected by url explicitly and the extra
    columns (id, currency) dropped.
    """
    data = dict(row)
    return StoredDeal(
        url=data["url"],
        title=data["title"],
        price_eur=data["price_eur"],
        condition=data.get("condition") or "unknown",
        category=data.get("category") or "general",
        site_name=data.get("site_name") or "",
        first_seen=data.get("first_seen") or "",
        last_seen=data.get("last_seen") or "",
        times_seen=data.get("times_seen") or 1,
        availability=data.get("availability") or "unknown",
        seller_name=data.get("seller_name") or "",
        seller_rating=data.get("seller_rating") or 0.0,
        shipping_cost_eur=data.get("shipping_cost_eur") or 0.0,
        original_currency=data.get("original_currency") or "EUR",
        metadata=data.get("metadata") or "{}",
        effective_price_eur=data.get("effective_price_eur") or data["price_eur"],
        price_kind=data.get("price_kind") or "unknown",
    )


class StorageManager:
    def __init__(self, db_path: str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db = get_db(db_path)

    def get_deal_by_url(self, url: str) -> StoredDeal | None:
        row = self.db.execute("SELECT * FROM deals WHERE url = ?", (url,)).fetchone()
        return _row_to_stored_deal(row) if row else None

    def get_deal_by_id(self, deal_id: int) -> StoredDeal | None:
        row = self.db.execute("SELECT * FROM deals WHERE id = ?", (deal_id,)).fetchone()
        return _row_to_stored_deal(row) if row else None

    def save_deal(self, deal: Deal, run_id: str = "") -> None:
        existing = self.get_deal_by_url(deal.url)
        today = today_iso()
        quote = getattr(deal, "price_quote", None)

        shipping_cost = getattr(deal, "shipping_cost_eur", 0.0)
        if quote is not None and quote.shipping.cost_eur is not None:
            shipping_cost = quote.shipping.cost_eur
        metadata = dict(getattr(deal, "metadata", {}) or {})
        if quote is not None:
            metadata["price_quote"] = quote.as_dict()

        deal_data = {
            "url": deal.url,
            "title": deal.title,
            "price_eur": deal.price_eur,
            "currency": deal.currency,
            "condition": deal.condition,
            "category": deal.category,
            "site_name": deal.site_name,
            "availability": getattr(deal, "availability", "unknown"),
            "seller_name": getattr(deal, "seller_name", ""),
            "seller_rating": getattr(deal, "seller_rating", 0.0),
            "shipping_cost_eur": shipping_cost,
            "original_currency": getattr(deal, "original_currency", "EUR"),
            "metadata": json.dumps(metadata, ensure_ascii=False),
            "effective_price_eur": comparable_price(deal),
            "price_kind": quote.kind.value if quote is not None else "unknown",
        }

        if existing:
            # Preserve an existing price_quote when the new deal doesn't provide
            # one, so price_history can still detect fake promos / regular prices.
            existing_metadata = {}
            if existing.metadata:
                try:
                    existing_metadata = json.loads(existing.metadata)
                except (json.JSONDecodeError, TypeError):
                    existing_metadata = {}
            if "price_quote" not in metadata and "price_quote" in existing_metadata:
                metadata["price_quote"] = existing_metadata["price_quote"]
            # deal_data was built before preservation; refresh the metadata entry
            deal_data["metadata"] = json.dumps(metadata, ensure_ascii=False)
            # Update existing deal (row is addressed by its UNIQUE url)
            self.db.execute(
                """
                UPDATE deals SET
                    title = ?, price_eur = ?, currency = ?, condition = ?,
                    category = ?, site_name = ?, last_seen = ?, times_seen = ?,
                    availability = ?, seller_name = ?, seller_rating = ?,
                    shipping_cost_eur = ?, original_currency = ?, metadata = ?,
                    effective_price_eur = ?, price_kind = ?
                WHERE url = ?
                """,
                (
                    deal_data["title"], deal_data["price_eur"], deal_data["currency"],
                    deal_data["condition"], deal_data["category"], deal_data["site_name"],
                    today, existing.times_seen + 1, deal_data["availability"],
                    deal_data["seller_name"], deal_data["seller_rating"],
                    deal_data["shipping_cost_eur"], deal_data["original_currency"],
                    deal_data["metadata"], deal_data["effective_price_eur"],
                    deal_data["price_kind"], deal.url,
                ),
            )
        else:
            # Insert new deal
            self.db.execute(
                """
                INSERT INTO deals (
                    url, title, price_eur, currency, condition, category, site_name,
                    first_seen, last_seen, times_seen, availability, seller_name,
                    seller_rating, shipping_cost_eur, original_currency, metadata,
                    effective_price_eur, price_kind
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    deal_data["url"], deal_data["title"], deal_data["price_eur"],
                    deal_data["currency"], deal_data["condition"], deal_data["category"],
                    deal_data["site_name"], today, today, 1, deal_data["availability"],
                    deal_data["seller_name"], deal_data["seller_rating"],
                    deal_data["shipping_cost_eur"], deal_data["original_currency"],
                    deal_data["metadata"], deal_data["effective_price_eur"],
                    deal_data["price_kind"],
                ),
            )

        # Record price history
        if run_id:
            self.record_price_sighting(deal, run_id)

    def record_price_sighting(self, deal: Deal, run_id: str) -> int | None:
        """Record a price sighting in price_history table."""
        # price_history.deal_id is NOT NULL, so the deal row must exist first.
        row = self.db.execute("SELECT id FROM deals WHERE url = ?", (deal.url,)).fetchone()
        if row is None:
            self.save_deal(deal)
            row = self.db.execute("SELECT id FROM deals WHERE url = ?", (deal.url,)).fetchone()

        effective_run_id = f"manual_{utcnow_stamp()}" if not run_id else run_id
        # Keep the foreign key (price_history.run_id -> runs.id) satisfied even
        # when a sighting is recorded for a run that was never explicitly created.
        existing_run = self.db.execute(
            "SELECT 1 FROM runs WHERE id = ?", (effective_run_id,)
        ).fetchone()
        if existing_run is None:
            self.db["runs"].insert(
                {
                    "id": effective_run_id,
                    "prompt": "manual",
                    "condition": "any",
                    "category": "any",
                    "started_at": utcnow_iso(),
                    "completed_at": utcnow_iso(),
                    "total_deals": 0,
                    "new_deals": 0,
                    "status": "completed",
                },
                pk="id",
                replace=True,
            )
        sighting = {
            "deal_id": row["id"],
            "url": deal.url,
            "price_eur": deal.price_eur,
            "original_price_eur": getattr(deal, "original_price_eur", deal.price_eur),
            "original_currency": getattr(deal, "original_currency", "EUR"),
            "condition": deal.condition,
            "availability": getattr(deal, "availability", "unknown"),
            "seller_name": getattr(deal, "seller_name", ""),
            "seller_rating": getattr(deal, "seller_rating", 0.0),
            "shipping_cost_eur": getattr(deal, "shipping_cost_eur", 0.0),
            "run_id": effective_run_id,
            "timestamp": utcnow_iso(),
            "effective_price_eur": comparable_price(deal),
            "price_kind": (
                deal.price_quote.kind.value if deal.price_quote else "unknown"
            ),
        }
        quote = getattr(deal, "price_quote", None)
        if quote is not None and quote.shipping.cost_eur is not None:
            sighting["shipping_cost_eur"] = quote.shipping.cost_eur
        result = self.db["price_history"].insert(sighting)
        return int(result.last_pk) if result and result.last_pk is not None else None

    def get_price_history(self, url: str, days: int = 30) -> list[dict]:
        """Get price history for a specific product URL."""
        cutoff = (utcnow() - timedelta(days=days)).isoformat()
        rows = self.db.execute("""
            SELECT * FROM price_history 
            WHERE url = ? AND timestamp >= ?
            ORDER BY timestamp DESC
        """, (url, cutoff)).fetchall()
        return [dict(row) for row in rows]

    def get_price_history_for_deal(self, deal_id: int) -> list[dict]:
        rows = self.db.execute("""
            SELECT * FROM price_history 
            WHERE deal_id = ?
            ORDER BY timestamp DESC
        """, (deal_id,)).fetchall()
        return [dict(row) for row in rows]

    def detect_price_drops(self, threshold_pct: float = 5.0, days: int = 7) -> list[dict]:
        """Find products with price drops >= threshold% in last N days."""
        cutoff = (utcnow() - timedelta(days=days)).isoformat()
        rows = self.db.execute("""
            SELECT ph.*, d.title, d.site_name, d.metadata
            FROM price_history ph
            JOIN deals d ON ph.url = d.url
            WHERE ph.timestamp >= ?
            ORDER BY ph.timestamp DESC
        """, (cutoff,)).fetchall()

        # Group by URL and find drops
        url_prices: dict[str, list[dict]] = {}
        for row in rows:
            url = row["url"]
            if url not in url_prices:
                url_prices[url] = []
            url_prices[url].append(dict(row))

        drops = []
        for url, prices in url_prices.items():
            if len(prices) >= 2:
                # Compare latest with earliest in window
                latest = prices[0]
                earliest = prices[-1]
                latest_price = latest["effective_price_eur"] or latest["price_eur"]
                earliest_price = earliest["effective_price_eur"] or earliest["price_eur"]
                if earliest_price > 0:
                    change_pct = ((latest_price - earliest_price) / earliest_price) * 100
                    if change_pct <= -threshold_pct:
                        drops.append({
                            "url": url,
                            "title": latest["title"],
                            "site_name": latest["site_name"],
                            "old_price": earliest_price,
                            "new_price": latest_price,
                            "change_pct": round(change_pct, 2),
                            "old_timestamp": earliest["timestamp"],
                            "new_timestamp": latest["timestamp"],
                        })
        return drops

    def detect_new_lows(self, days: int = 30) -> list[dict]:
        """Listings whose latest price is strictly below every earlier sighting.

        The first version compared each row against the URL's minimum and asked
        whether anything earlier was at or below it, so the *baseline* sighting
        of every listing counted as a new low: 23 of 25 reported "lows" had a
        price that never moved. A new low now means the newest observation is
        lower than all prior ones, which needs at least two sightings.
        """
        cutoff = (utcnow() - timedelta(days=days)).isoformat()
        rows = self.db.execute("""
            WITH ordered AS (
                SELECT ph.url,
                       d.title,
                       d.site_name,
                       COALESCE(ph.effective_price_eur, ph.price_eur) AS price,
                       ph.timestamp,
                       ROW_NUMBER() OVER (
                           PARTITION BY ph.url ORDER BY ph.timestamp DESC, ph.id DESC
                       ) AS rn,
                       MIN(COALESCE(ph.effective_price_eur, ph.price_eur)) OVER (
                           PARTITION BY ph.url
                           ORDER BY ph.timestamp
                           ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                       ) AS prior_min
                FROM price_history ph
                JOIN deals d ON ph.url = d.url
                WHERE ph.timestamp >= ?
            )
            SELECT url, title, site_name, price, timestamp
            FROM ordered
            WHERE rn = 1 AND prior_min IS NOT NULL AND price < prior_min
        """, (cutoff,)).fetchall()

        return [
            {
                "url": row["url"],
                "title": row["title"],
                "site_name": row["site_name"],
                "price": row["price"],
                "timestamp": row["timestamp"],
            }
            for row in rows
        ]

    def detect_fake_promos(self, threshold_pct: float = 30.0, days: int = 30) -> list[dict]:
        """Find listings where the 'regular price' is inflated vs historical prices.

        A 'fake promo' occurs when a listing's regular_price_eur (the 'was'
        price) is significantly higher than historical prices, making the current
        price appear to be a bigger discount than it really is.
        """
        cutoff = (utcnow() - timedelta(days=days)).isoformat()
        rows = self.db.execute("""
            SELECT ph.*, d.title, d.site_name, d.metadata
            FROM price_history ph
            JOIN deals d ON ph.url = d.url
            WHERE ph.timestamp >= ?
            ORDER BY ph.timestamp DESC
        """, (cutoff,)).fetchall()

        url_prices: dict[str, list[dict]] = {}
        for row in rows:
            url = row["url"]
            if url not in url_prices:
                url_prices[url] = []
            url_prices[url].append(dict(row))

        flags: list[dict] = []
        for url, prices in url_prices.items():
            if len(prices) < 2:
                continue

            latest = prices[0]
            current_price = latest.get("effective_price_eur") or latest["price_eur"]
            if current_price <= 0:
                continue

            latest_deal = latest.get("metadata")
            if not latest_deal:
                continue
            try:
                metadata = json.loads(latest_deal) if isinstance(latest_deal, str) else latest_deal
            except (json.JSONDecodeError, TypeError):
                continue

            price_quote = metadata.get("price_quote", {}) if isinstance(metadata, dict) else {}
            if not isinstance(price_quote, dict):
                continue

            regular_price = price_quote.get("regular_price_eur")
            if regular_price is None:
                continue

            historical_prices = [
                p.get("effective_price_eur") or p["price_eur"]
                for p in prices[1:]
                if p.get("effective_price_eur") or p.get("price_eur")
            ]

            if not historical_prices:
                continue

            max_historical = max(historical_prices)
            if max_historical <= 0:
                continue

            # A fake promo: the regular price is inflated vs what the item
            # has historically sold for. change_pct is negative when regular
            # exceeds historical max.
            change_pct = ((max_historical - regular_price) / regular_price) * 100
            if change_pct <= -threshold_pct:
                flags.append({
                    "url": url,
                    "title": latest.get("title", ""),
                    "site_name": latest.get("site_name", ""),
                    "price": current_price,
                    "kind": price_quote.get("kind", "unknown"),
                    "regular_price_eur": regular_price,
                    "effective_price_eur": current_price,
                    "change_pct": round(change_pct, 2),
                    "old_timestamp": prices[-1]["timestamp"],
                    "new_timestamp": latest["timestamp"],
                })
        return flags

    def get_price_trend(self, url: str, days: int = 30) -> dict:
        """Compute trend: dropping, rising, stable, volatile."""
        cutoff = (utcnow() - timedelta(days=days)).isoformat()
        rows = self.db.execute("""
            SELECT effective_price_eur, price_eur, timestamp FROM price_history 
            WHERE url = ? AND timestamp >= ?
            ORDER BY timestamp ASC
        """, (url, cutoff)).fetchall()

        if len(rows) < 2:
            return {"trend": "insufficient_data", "data_points": len(rows)}

        prices = [r["effective_price_eur"] or r["price_eur"] for r in rows]
        first_price = prices[0]
        last_price = prices[-1]
        change_pct = ((last_price - first_price) / first_price) * 100 if first_price > 0 else 0

        # Calculate volatility (std dev / mean)
        import statistics
        mean_price = statistics.mean(prices)
        volatility = statistics.stdev(prices) / mean_price if mean_price > 0 and len(prices) > 1 else 0

        if change_pct <= -5:
            trend = "dropping"
        elif change_pct >= 5:
            trend = "rising"
        elif volatility > 0.1:
            trend = "volatile"
        else:
            trend = "stable"

        return {
            "trend": trend,
            "change_pct": round(change_pct, 2),
            "volatility": round(volatility, 3),
            "min_price": min(prices),
            "max_price": max(prices),
            "data_points": len(prices),
        }

    def mark_seen_today(self, urls: list[str]) -> None:
        """Call after each run for all URLs found in this run."""
        today = today_iso()
        with self.db.conn:
            self.db.conn.executemany(
                "UPDATE deals SET last_seen = ? WHERE url = ?",
                [(today, url) for url in urls],
            )

    def prune_missing(
        self,
        max_age_days: int = 30,
        grace_period_days: int = 7,
        sites: list[str] | None = None,
    ) -> dict:
        """Prune deals that this run did not see.

        ``sites`` limits pruning to the shops the run actually searched. Without
        it a single-shop search deletes every older deal from the shops it never
        opened: a bazos-only run removed 80 alza/nkon rows in one call.
        Preserve price history even when a deal is pruned.
        """
        cutoff = (utcnow().date() - timedelta(days=max_age_days)).isoformat()
        grace_cutoff = (utcnow().date() - timedelta(days=grace_period_days)).isoformat()
        scope_sql = ""
        scope_args: tuple = ()
        if sites:
            placeholders = ",".join("?" for _ in sites)
            scope_sql = f" AND site_name IN ({placeholders})"
            scope_args = tuple(sites)

        with self.db.conn as conn:
            # Preserve price history even when deals are pruned: temporarily
            # disable FK enforcement so orphaned price_history rows survive.
            conn.execute("PRAGMA foreign_keys = OFF")
            # Count deals to be pruned
            to_prune = conn.execute(
                f"SELECT COUNT(*) FROM deals WHERE last_seen < ?{scope_sql}",
                (cutoff, *scope_args),
            ).fetchone()[0]

            # Hard delete old deals (price_history preserved)
            conn.execute(
                f"DELETE FROM deals WHERE last_seen < ?{scope_sql}",
                (cutoff, *scope_args),
            )
            conn.execute("PRAGMA foreign_keys = ON")

            # Mark recently missing (could add a status column if needed)
            conn.execute(
                f"UPDATE deals SET availability = 'missing' WHERE last_seen < ? "
                f"AND last_seen >= ?{scope_sql}",
                (grace_cutoff, cutoff, *scope_args),
            )

        return {
            "pruned": to_prune,
            "cutoff_date": cutoff,
            "grace_cutoff": grace_cutoff,
        }

    def get_all_deals(self) -> list[StoredDeal]:
        rows = self.db.execute("SELECT * FROM deals ORDER BY last_seen DESC").fetchall()
        return [_row_to_stored_deal(row) for row in rows]

    def is_known(self, url: str) -> bool:
        return self.get_deal_by_url(url) is not None

    # Run tracking
    def create_run(self, run_id: str, prompt: str, condition: str, category: str) -> None:
        self.db["runs"].insert({
            "id": run_id,
            "prompt": prompt,
            "condition": condition,
            "category": category,
            "started_at": utcnow_iso(),
            "completed_at": None,
            "total_deals": 0,
            "new_deals": 0,
            "status": "running",
        }, pk="id")

    def complete_run(self, run_id: str, total_deals: int, new_deals: int, status: str = "completed", error: str = "") -> None:
        self.db["runs"].update(run_id, {
            "completed_at": utcnow_iso(),
            "total_deals": total_deals,
            "new_deals": new_deals,
            "status": status,
            "error_message": error,
        })

    def get_last_completed_run(self) -> RunRecord | None:
        row = self.db.execute("""
            SELECT * FROM runs 
            WHERE status = 'completed' 
            ORDER BY completed_at DESC LIMIT 1
        """).fetchone()
        return RunRecord(**row) if row else None

    def get_run(self, run_id: str) -> RunRecord | None:
        row = self.db["runs"].get(run_id)
        return RunRecord(**row) if row else None

    def get_all_runs(self, limit: int = 50) -> list[RunRecord]:
        rows = self.db["runs"].rows_where(order_by="started_at DESC", limit=limit)
        return [RunRecord(**row) for row in rows]

    # Alerts
    def add_alert(self, run_id: str, rule_name: str, message: str, severity: str = "info") -> int:
        result = self.db["alerts"].insert({
            "run_id": run_id,
            "rule_name": rule_name,
            "message": message,
            "severity": severity,
            "sent": 0,
        })
        assert result.last_pk is not None
        return int(result.last_pk)

    def get_unsent_alerts(self) -> list[dict]:
        return [dict(r) for r in self.db["alerts"].rows_where("sent = 0", order_by="created_at")]

    def mark_alert_sent(self, alert_id: int) -> None:
        self.db["alerts"].update(alert_id, {"sent": 1, "sent_at": utcnow_iso()})

    # ------------------------------------------------------------------
    # Item specs research (replacement finder foundation)
    # ------------------------------------------------------------------

    def save_item_specs(
        self,
        item_name: str,
        category: str,
        specs: dict,
        review: dict,
        source_urls: list[str],
    ) -> None:
        """Upsert researched item specs into the item_specs table."""
        import json

        self.db.table("item_specs").insert(
            {
                "item_name": item_name,
                "category": category,
                "specs_json": json.dumps(specs, ensure_ascii=False),
                "review_json": json.dumps(review, ensure_ascii=False),
                "source_urls": json.dumps(source_urls, ensure_ascii=False),
                "researched_at": utcnow_iso(),
            },
            pk="item_name",
            replace=True,
        )

    def get_item_specs(self, item_name: str) -> dict | None:
        """Return cached item specs by item_name, or None if not researched."""
        import json

        rows = list(
            self.db["item_specs"].rows_where("item_name = ?", [item_name])
        )
        if not rows:
            return None
        row = rows[0]
        return {
            "item_name": row["item_name"],
            "category": row["category"],
            "specs": json.loads(row["specs_json"]),
            "review": json.loads(row["review_json"]),
            "source_urls": json.loads(row["source_urls"]),
            "researched_at": row["researched_at"],
        }

    # ------------------------------------------------------------------
    # Price alert rules (user-configurable price thresholds)
    # ------------------------------------------------------------------

    def save_price_alert_rule(
        self,
        url: str,
        title: str,
        target_price_eur: float,
        condition: str = "any",
        channels: list[str] | None = None,
        cooldown_minutes: int = 60,
    ) -> None:
        """Upsert a price alert rule for *url*."""
        import json

        self.db.table("alert_rules").insert(
            {
                "url": url,
                "title": title,
                "target_price_eur": float(target_price_eur),
                "condition": condition,
                "channels": json.dumps(channels or [], ensure_ascii=False),
                "cooldown_minutes": int(cooldown_minutes),
                "added_at": utcnow_iso(),
                "last_triggered": None,
                "is_active": 1,
            },
            pk="url",
            replace=True,
        )

    def get_price_alert_rule(self, url: str) -> dict | None:
        """Return a single alert rule by URL, or None."""
        import json

        rows = list(
            self.db["alert_rules"].rows_where("url = ?", [url])
        )
        if not rows:
            return None
        row = rows[0]
        return {
            "url": row["url"],
            "title": row["title"],
            "target_price_eur": row["target_price_eur"],
            "condition": row["condition"],
            "channels": json.loads(row["channels"]),
            "cooldown_minutes": row["cooldown_minutes"],
            "added_at": row["added_at"],
            "last_triggered": row["last_triggered"],
            "is_active": bool(row["is_active"]),
        }

    def list_price_alert_rules(self, active_only: bool = False) -> list[dict]:
        """List all alert rules, optionally only active ones."""
        import json

        if active_only:
            rows = list(
                self.db["alert_rules"].rows_where("is_active = 1")
            )
        else:
            rows = list(
                self.db["alert_rules"].rows_where("1")
            )
        return [
            {
                "url": row["url"],
                "title": row["title"],
                "target_price_eur": row["target_price_eur"],
                "condition": row["condition"],
                "channels": json.loads(row["channels"]),
                "cooldown_minutes": row["cooldown_minutes"],
                "added_at": row["added_at"],
                "last_triggered": row["last_triggered"],
                "is_active": bool(row["is_active"]),
            }
            for row in rows
        ]

    def remove_price_alert_rule(self, url: str) -> bool:
        """Remove an alert rule by URL. Returns True if a row was deleted."""
        rows = list(
            self.db["alert_rules"].rows_where("url = ?", [url])
        )
        if not rows:
            return False
        self.db.table("alert_rules").delete(url)
        return True

    def set_rule_active(self, url: str, active: bool) -> bool:
        """Activate or deactivate an alert rule. Returns True if a row existed."""
        rows = list(
            self.db["alert_rules"].rows_where("url = ?", [url])
        )
        if not rows:
            return False
        self.db.table("alert_rules").update(
            url, {"is_active": 1 if active else 0}
        )
        return True

    def set_rule_last_triggered(self, url: str, timestamp: str) -> None:
        """Record when a rule last fired (for cooldown enforcement)."""
        self.db.execute(
            "UPDATE alert_rules SET last_triggered = ? WHERE url = ?",
            (timestamp, url),
        )

    def get_latest_effective_price(self, url: str) -> float | None:
        """Return the latest effective price for *url*, or None if never seen."""
        row = self.db.execute(
            """
            SELECT effective_price_eur, price_eur FROM price_history
            WHERE url = ?
            ORDER BY timestamp DESC
            LIMIT 1
        """,
            (url,),
        ).fetchone()
        if row is None:
            return None
        return row["effective_price_eur"] or row["price_eur"]

    # ------------------------------------------------------------------
    # Scheduled jobs (system monitor / watchdog)
    # ------------------------------------------------------------------

    def save_scheduled_job(
        self,
        job_id: str,
        prompt: str,
        condition: str = "any",
        category: str = "any",
        mode: str = "once",
        trigger: str = "asap",
        trigger_value: str | None = None,
        every_unit: str = "minutes",
        repeats: int | None = None,
        max_runs: int = 1,
        enabled: bool = True,
        next_run_at: str | None = None,
        priority: str = "normal",
    ) -> None:
        """Upsert a scheduled job."""
        from src.utils.time import utcnow_iso

        self.db.table("scheduled_jobs").insert(
            {
                "id": job_id,
                "prompt": prompt,
                "condition": condition,
                "category": category,
                "mode": mode,
                "trigger": trigger,
                "trigger_value": trigger_value,
                "every_unit": every_unit,
                "repeats": repeats,
                "runs_done": 0,
                "max_runs": max_runs,
                "enabled": 1 if enabled else 0,
                "next_run_at": next_run_at,
                "created_at": utcnow_iso(),
                "last_run_at": None,
                "last_status": None,
                "priority": priority,
            },
            pk="id",
            replace=True,
        )

    def get_scheduled_job(self, job_id: str) -> dict | None:
        """Return a single scheduled job by id, or None."""
        rows = list(
            self.db["scheduled_jobs"].rows_where("id = ?", [job_id])
        )
        if not rows:
            return None
        return _row_to_scheduled_job(rows[0])

    def list_scheduled_jobs(self, enabled_only: bool = False) -> list[dict]:
        """List all scheduled jobs, optionally only enabled ones."""
        if enabled_only:
            rows = list(
                self.db["scheduled_jobs"].rows_where("enabled = 1")
            )
        else:
            rows = list(
                self.db["scheduled_jobs"].rows_where("1")
            )
        return [_row_to_scheduled_job(row) for row in rows]

    def due_scheduled_jobs(self, now: str | None = None) -> list[dict]:
        """Return enabled jobs whose next_run_at is due (<= *now*).

        When *now* is None the current UTC time is used.
        """
        from src.utils.time import utcnow_iso

        if now is None:
            now = utcnow_iso()
        rows = list(
            self.db["scheduled_jobs"].rows_where(
                "enabled = 1 AND next_run_at IS NOT NULL AND next_run_at <= ?",
                [now],
                order_by="next_run_at",
            )
        )
        return [_row_to_scheduled_job(row) for row in rows]

    def mark_job_scheduled(
        self,
        job_id: str,
        next_run_at: str | None,
        runs_done: int,
        last_status: str | None,
        last_run_at: str | None,
    ) -> bool:
        """Update scheduling fields after a job was picked up / completed.

        Passing ``None`` for ``next_run_at`` stores SQL ``NULL`` (e.g. to
        disable a ``once`` job by clearing ``next_run_at``). Returns True if
        a row existed.
        """
        rows = list(
            self.db["scheduled_jobs"].rows_where("id = ?", [job_id])
        )
        if not rows:
            return False
        self.db.table("scheduled_jobs").update(
            job_id,
            {
                "next_run_at": next_run_at,
                "runs_done": runs_done,
                "last_status": last_status,
                "last_run_at": last_run_at,
            },
        )
        return True

    def remove_scheduled_job(self, job_id: str) -> bool:
        """Remove a scheduled job by id. Returns True if a row was deleted."""
        rows = list(
            self.db["scheduled_jobs"].rows_where("id = ?", [job_id])
        )
        if not rows:
            return False
        self.db.table("scheduled_jobs").delete(job_id)
        return True

    def enable_scheduled_job(self, job_id: str) -> bool:
        """Enable a scheduled job. Returns True if a row existed."""
        return self._set_scheduled_job_enabled(job_id, True)

    def disable_scheduled_job(self, job_id: str) -> bool:
        """Disable a scheduled job. Returns True if a row existed."""
        return self._set_scheduled_job_enabled(job_id, False)

    def _set_scheduled_job_enabled(self, job_id: str, enabled: bool) -> bool:
        rows = list(
            self.db["scheduled_jobs"].rows_where("id = ?", [job_id])
        )
        if not rows:
            return False
        self.db.table("scheduled_jobs").update(
            job_id, {"enabled": 1 if enabled else 0}
        )
        return True


def _row_to_scheduled_job(row) -> dict:
    """Map a scheduled_jobs row to a dict."""
    data = dict(row)
    return {
        "id": data["id"],
        "prompt": data["prompt"],
        "condition": data.get("condition") or "any",
        "category": data.get("category") or "any",
        "mode": data.get("mode") or "once",
        "trigger": data.get("trigger") or "asap",
        "trigger_value": data.get("trigger_value"),
        "every_unit": data.get("every_unit") or "minutes",
        "repeats": data.get("repeats"),
        "runs_done": data.get("runs_done") if data.get("runs_done") is not None else 0,
        "max_runs": data.get("max_runs") if data.get("max_runs") is not None else 1,
        "enabled": bool(data.get("enabled")),
        "next_run_at": data.get("next_run_at"),
        "created_at": data.get("created_at"),
        "last_run_at": data.get("last_run_at"),
        "last_status": data.get("last_status"),
    }

