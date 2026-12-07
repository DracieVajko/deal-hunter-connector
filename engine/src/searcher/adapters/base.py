from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import ClassVar, Literal

from playwright.async_api import ElementHandle, Page

from src.config.models import Category, Condition
from src.searcher.currency import parse_number, parse_price_detail
from src.searcher.filters import SearchFilters
from src.searcher.pricing import PriceQuote
from src.searcher.site_profiles import SiteProfile


class SiteBlockedError(RuntimeError):
    """Raised when a site serves an anti-bot / challenge page instead of results."""


# Markers that indicate an interstitial rather than real search results.
BLOCK_MARKERS = (
    ("just a moment", "cloudflare challenge"),
    ("testchallengepage", "cloudflare challenge"),
    ("attention required", "cloudflare challenge"),
    ("enable javascript and cookies to continue", "cloudflare challenge"),
    ("checking your browser", "bot challenge"),
    ("are you a robot", "captcha"),
    ("something went wrong on our end", "ebay bot block"),
    ("pardon our interruption", "bot block"),
    ("unusual traffic", "rate limited"),
    ("_____tmd_____", "aliExpress anti-bot challenge"),
    ("x5secdata", "aliExpress anti-bot challenge"),
)


# Deal is a domain entity, not a scraping artefact: it lives in src.domain so
# storage/output/history can use it without importing this module (and with it
# Playwright). Re-exported here because adapters are its historical home.
from src.domain.deal import Deal  # noqa: E402


class BaseAdapter(ABC):
    """Abstract adapter for a single marketplace/site."""

    name: str = ""           # e.g., "alza"
    base_url: str = ""       # e.g., "https://www.alza.sk"
    requires_login: bool = False
    # Currency the shop lists prices in. Overridden per site when the same
    # adapter serves several markets (Alza SK vs. Alza CZ).
    currency: str = "EUR"
    supported_conditions: ClassVar[list[str]] = ["new", "used", "refurbished", "open_box"]
    supported_categories: ClassVar[list[str]] = ["electronics", "appliances", "auto", "general", "home", "hobby"]

    # Warranty / seller trust metadata. These are the deciding factors when
    # choosing between a cheap classifieds listing and a slightly dearer
    # retailer open-box item with a real warranty.
    seller_type: str = "retailer"  # retailer | marketplace | classifieds | auction
    has_warranty: bool = False     # true when the seller is a retailer/official
    warranty_note: str = ""        # human-readable caveat for the user

    # Selectors for doctor diagnostics
    results_selector: str = ""      # Main results container selector
    item_selector: str = ""         # Individual item selector

    def __init__(
        self,
        base_url: str | None = None,
        currency: str | None = None,
        enrich_limit: int | None = None,
    ):
        """Allow a site entry to override the adapter's default country domain.

        The currency can be overridden too, because one adapter can serve
        several markets (Alza SK quotes in EUR, Alza CZ in CZK).
        """
        self.base_url = (base_url or type(self).base_url).rstrip("/")
        self.currency = (currency or type(self).currency or "EUR").upper()
        # Detail pages fetched per search; defaults to one full page of results.
        self.enrich_limit = enrich_limit or 20

    @abstractmethod
    async def search(
        self,
        page: Page,
        query: str,
        max_results: int = 20,
        filters: SearchFilters | None = None,
        category: str = "any",
        profile: SiteProfile | None = None,
    ) -> list[Deal]:
        """Execute search on the site, return list of Deal objects."""
        ...

    def default_search_url(self, query: str) -> str:
        """Adapter-specific URL used when no profile supplies one."""
        return ""

    async def _goto_search(
        self,
        page: Page,
        query: str,
        filters: SearchFilters | None = None,
        category: str = "any",
        profile: SiteProfile | None = None,
        *,
        wait_until: Literal["commit", "domcontentloaded", "load", "networkidle"] = "domcontentloaded",
        timeout: int = 30000,  # noqa: ASYNC109 - Playwright wants milliseconds
    ) -> str | None:
        """Navigate to a profile URL when available, otherwise the adapter URL."""
        url: str | None = None
        if profile is not None:
            from src.searcher.filter_engine import FilterEngine

            url = FilterEngine.build_search_url(profile, query, category, filters)
        if not url:
            url = self.default_search_url(query)
        if not url:
            return None
        await page.goto(url, wait_until=wait_until, timeout=timeout)
        return url

    async def _apply_filters(
        self,
        page: Page,
        filters: SearchFilters | None = None,
        profile: SiteProfile | None = None,
    ) -> list[str]:
        """Apply profile UI filters; no profile means no-op."""
        if profile is None or filters is None:
            return []
        from src.searcher.filter_engine import FilterEngine

        return await FilterEngine.apply_ui(page, profile, filters)

    @abstractmethod
    async def extract_deal(self, page: Page, element: ElementHandle) -> Deal | None:
        """Extract Deal from a single result element on search results page."""
        ...

    def matches_condition(self, condition: Condition | str) -> bool:
        if condition == Condition.ANY:
            return True
        return condition in self.supported_conditions

    def matches_category(self, category: Category | str) -> bool:
        if category == Category.ANY:
            return True
        return category in self.supported_categories

    async def detect_block(self, page: Page) -> str | None:
        """Return a human-readable reason if the page is an anti-bot interstitial.

        Adapters call this right after navigation so a hard block fails fast
        instead of waiting out the full selector timeout.
        """
        try:
            url = (page.url or "").lower()
            title = ((await page.title()) or "").lower()
        except Exception:  # noqa: BLE001 - page may already be closed
            return None

        for marker, reason in BLOCK_MARKERS:
            if marker in title or marker in url:
                return reason
        return None

    def parse_price_with_currency(self, text: str) -> tuple[float, float, str] | None:
        """Parse *text* into ``(price_eur, original_amount, currency)``.

        The adapter's own currency is used when the price text carries no
        symbol, which is the normal case on Czech portals.
        """
        detail = parse_price_detail(text, self.currency)
        if detail is None:
            return None
        original, eur, currency = detail
        return eur, original, currency

    @staticmethod
    def parse_price_eur(text: str) -> float | None:
        """Parse the first price out of adapter text via the shared parser."""
        return parse_number(text)

