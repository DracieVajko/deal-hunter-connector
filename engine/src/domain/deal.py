"""The listing a search found.

This used to live in ``src/searcher/adapters/base.py``, which meant storage,
output, history and the CLI all had to import the scraping layer to talk about
a deal. It now sits in a leaf module that imports only the config enums, so the
domain type can be used without Playwright.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from src.config.models import Category, Condition

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps pricing out of the import graph
    from src.searcher.pricing import PriceQuote


@dataclass
class Deal:
    """Represents a deal found on a marketplace."""

    url: str
    title: str
    price_eur: float = 0.0
    currency: str = "EUR"
    condition: str = "unknown"          # new | used | refurbished | open_box
    category: str = "general"           # electronics | appliances | auto | etc.
    site_name: str = ""
    metadata: dict = field(default_factory=dict)  # extra: shipping, seller, location, etc.
    original_price: float | None = None  # amount as listed, in original_currency
    original_currency: str = "EUR"
    price_quote: "PriceQuote | None" = None
    expert_score: float | None = None
    expert_analysis: str = ""

    def matches_condition(self, condition: Condition | str) -> bool:
        if condition == Condition.ANY or self.condition == condition:
            return True
        return False

    def matches_category(self, category: Category | str) -> bool:
        if category == Category.ANY or self.category == category:
            return True
        return False

    def comparable_price(self) -> float:
        """The price a buyer actually pays, when a quote exists.

        One accessor so callers stop re-deriving it from ``metadata``; the
        pricing module stays the authority on how the number is computed.
        """
        quote = self.price_quote
        if quote is not None:
            effective = getattr(quote, "effective_price_eur", None)
            if effective:
                return float(effective)
        stored: Any = getattr(self, "effective_price_eur", None)
        if isinstance(stored, (int, float)) and stored > 0:
            return float(stored)
        return float(self.price_eur or 0.0)
