"""Smart searcher with adapter integration and multi-round LLM refinement."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from playwright.async_api import BrowserContext, Page

from src.config.models import AppConfig, Category, Condition, WebsiteConfig
from src.diagnostics.selector_health import SelectorHealthTracker
from src.llm.client import LLMClient
from src.searcher import sessions
from src.searcher.adapters import Deal, get_adapter
from src.searcher.adapters.base import SiteBlockedError
from src.searcher.anti_bot import detect_block, retry_with_backoff
from src.searcher.filter_engine import FilterEngine
from src.searcher.filters import SearchFilters
from src.llm.payloads import PricePayload
from src.searcher.form_factor import excluded_by_form_factor
from src.searcher.pagination import scrape_pages
from src.searcher.pricing import (
    BundleTerms,
    PriceKind,
    ShippingQuote,
    build_price_quote,
)
from src.searcher.query_language import language_for_country, localise_query
from src.searcher.search_cache import SearchCache
from src.searcher.sessions import apply_session
from src.searcher.site_profiles import SiteProfile, load_profiles
from src.searcher.site_registry import SITES, by_id
from src.searcher.site_selection import SiteCandidate, SitePlan, SiteSelector
from src.storage.manager import StorageManager
from src.utils.time import utcnow_stamp

# Diamond Search agents (optional import)
try:
    from src.agents import (
        CoordinatorAgent,
        DomainExpertAgent,
        LatestTechTrackerAgent,
        MarketIntelAgent,
        PriceHunterAgent,
        QueryExpansionAgent,
        RecommendationAgent,
        SiteSelectionAgent,
    )
    DIAMOND_SEARCH_AVAILABLE = True
except ImportError:
    DIAMOND_SEARCH_AVAILABLE = False

logger = logging.getLogger(__name__)


@dataclass
class SearchRound:
    round_num: int
    query: str
    results_found: int
    new_deals: list[Deal]


class PlaywrightSearcher:
    def __init__(
        self,
        config: AppConfig,
        llm: LLMClient,
        storage: StorageManager,
        browser_manager
    ):
        self.config = config
        # Apply configured currency rates so search paths that bypass the CLI
        # _load_config wrapper (monitor/watch/history) still honour config.
        from src.searcher.currency import set_rates
        set_rates(getattr(getattr(config, "search", None), "currency_rates", None))
        self.llm = llm
        self.storage = storage
        self.browser_manager = browser_manager
        self.browser: BrowserContext | None = None
        self.page: Page | None = None
        self.profiles = load_profiles()
        
        # Diamond Search setup
        self.diamond_search_enabled = (
            DIAMOND_SEARCH_AVAILABLE and 
            getattr(config.search, 'diamond_search', None) and 
            config.search.diamond_search.enabled
        )
        self.health = SelectorHealthTracker()
        self._diamond_coordinator: CoordinatorAgent | None = None
        self._site_selector = SiteSelector(llm=llm)
        self._site_selection_cache: dict[tuple, list[WebsiteConfig]] = {}
        self._site_selection_reason = ""
        self._skipped_sites: list[dict] = []
        self._last_selected_sites: list[WebsiteConfig] = []
        self._site_selection_requested = False
        self._query_language_cache: dict[tuple[str, str], str] = {}
        self._search_cache = SearchCache(
            ttl_seconds=getattr(config.search, "cache_ttl_seconds", 3600)
        )
        if self.diamond_search_enabled:
            self._init_diamond_agents()
    
    def _init_diamond_agents(self):
        """Initialize the 7-agent Diamond Search pipeline."""
        agents = [
            QueryExpansionAgent(self.llm),
            SiteSelectionAgent(),
            MarketIntelAgent(),
            DomainExpertAgent(),
            LatestTechTrackerAgent(),
            PriceHunterAgent(),
            RecommendationAgent(),
        ]
        # Filter out None agents
        agents = [a for a in agents if a is not None]
        diamond_config = self.config.search.diamond_search.model_dump() if hasattr(self.config.search.diamond_search, 'model_dump') else {}
        self._diamond_coordinator = CoordinatorAgent(agents, diamond_config)

    async def __aenter__(self):
        self.browser = await self.browser_manager.get_browser()
        return self

    async def __aexit__(self, *args):
        pass  # Browser manager handles cleanup

    def _profile_for(self, site: WebsiteConfig) -> SiteProfile | None:
        profiles = getattr(self, "profiles", {})
        profile = profiles.get(site.name)
        if profile is None:
            return None
        if profile.base_url.rstrip("/") != site.base_url.rstrip("/"):
            logger.warning(
                "Ignoring profile %s: base URL %s does not match config %s",
                profile.site_id,
                profile.base_url,
                site.base_url,
            )
            return None
        return profile

    @staticmethod
    def _site_matches(site: WebsiteConfig, condition: str, category: str) -> bool:
        categories = {getattr(item, "value", str(item)) for item in site.categories}
        conditions = {getattr(item, "value", str(item)) for item in site.conditions}
        if category != Category.ANY and Category.ANY not in categories and category not in categories:
            return False
        if condition != Condition.ANY and Condition.ANY not in conditions and condition not in conditions:
            return False
        return True

    def _site_status(self, site: WebsiteConfig) -> str:
        spec = by_id(site.name)
        return spec.status if spec is not None else "working"

    def _skip_reason(self, site: WebsiteConfig) -> str | None:
        status = self._site_status(site)
        if status == "blocked":
            return "blocked by the site (anti-bot or geo-block)"
        if status == "planned":
            profile = self._profile_for(site)
            try:
                get_adapter(site.adapter_class)
                has_adapter = True
            except ValueError:
                has_adapter = False
            if not has_adapter and (profile is None or not profile.is_runtime_ready):
                return "no validated profile or adapter yet"
        if status == "needs_login" and not sessions.has_session(site.name):
            return "needs a saved login session"
        return None

    def _resolve_requested_sites(self, names: list[str] | None) -> set[str]:
        """Map user-supplied ids/names to canonical site names."""
        if not names:
            return set()
        known: dict[str, str] = {}
        for spec in SITES:
            known[spec.id.lower()] = spec.id
            known[spec.name.lower()] = spec.id
        for site in self.config.search.websites:
            known[site.name.lower()] = site.name
        picked: set[str] = set()
        unknown: list[str] = []
        for raw in names:
            key = str(raw or "").strip().lower()
            if not key:
                continue
            canonical = known.get(key)
            if canonical is None:
                unknown.append(str(raw).strip())
            else:
                picked.add(canonical)
        if unknown:
            known_ids = ", ".join(sorted({spec.id for spec in SITES}))
            raise ValueError(  # noqa: TRY003
                f"Unknown site(s): {', '.join(unknown)}. Known ids: {known_ids}"
            )
        return picked

    def _filter_sites(
        self,
        user_condition: str,
        user_category: str,
        requested: set[str] | None = None,
    ) -> list[WebsiteConfig]:
        """Return only enabled, runnable sites matching condition + category.

        Registered adapters are selected by their declared capabilities.
        Sites without an adapter are accepted only when a validated profile
        exists, so a planned site cannot silently run an empty search.
        """
        requested = requested or set()
        sites = []
        for site in self.config.search.websites:
            if not site.enabled:
                if site.name in requested:
                    self._skipped_sites.append(
                        {
                            "name": site.name,
                            "reason": self._skip_reason(site) or "disabled in config",
                        }
                    )
                continue

            reason = self._skip_reason(site)
            if reason:
                # An explicit --sites request may still try a login-gated site;
                # blocked and profile-less planned sites are never opened.
                try_login_request = (
                    site.name in requested and self._site_status(site) == "needs_login"
                )
                if not try_login_request:
                    self._skipped_sites.append({"name": site.name, "reason": reason})
                    continue

            profile = self._profile_for(site)
            try:
                adapter_cls = get_adapter(site.adapter_class)
            except ValueError:
                if profile is None or not profile.is_runtime_ready:
                    reason = "no adapter or validated profile"
                elif not self._site_matches(site, user_condition, user_category):
                    reason = "does not carry this category/condition"
                else:
                    sites.append(site)
                    continue
                self._skipped_sites.append({"name": site.name, "reason": reason})
                continue
            else:
                adapter = adapter_cls(base_url=site.base_url)
                if not (
                    adapter.matches_condition(user_condition)
                    and adapter.matches_category(user_category)
                ):
                    self._skipped_sites.append(
                        {
                            "name": site.name,
                            "reason": "does not carry this category/condition",
                        }
                    )
                    continue
            sites.append(site)
        return sites

    def _site_market(self, site: WebsiteConfig) -> tuple[str, str]:
        """Country and currency of *site*, from the config or the registry."""
        country = (site.country or "").upper()
        currency = (site.currency or "").upper()
        if not country or not currency:
            spec = by_id(site.name)
            if spec is not None:
                country = country or spec.country
                currency = currency or spec.currency
        return country or "SK", currency or "EUR"

    async def _select_sites(
        self,
        user_condition: str,
        user_category: str,
        prompt: str = "",
        requested_sites: list[str] | None = None,
    ) -> list[WebsiteConfig]:
        """Pick the shops to visit for this search.

        The deterministic filter decides what is *possible*; an explicit
        ``--sites`` list or the LLM decides what is *worth* visiting. The
        result is cached per condition, category, prompt and requested list.
        """
        requested = self._resolve_requested_sites(requested_sites)
        self._site_selection_requested = bool(requested)
        cache_key = (user_condition, user_category, prompt, frozenset(requested))
        cached = self._site_selection_cache.get(cache_key)
        if cached is not None:
            self._last_selected_sites = cached
            return cached

        base = self._filter_sites(user_condition, user_category, requested=requested)
        configured = {site.name for site in self.config.search.websites}
        for name in sorted(requested - configured):
            spec = by_id(name)
            if spec is not None and spec.status == "blocked":
                reason = "blocked by the site (anti-bot or geo-block)"
            elif spec is not None and spec.status == "planned":
                reason = "no validated profile or adapter yet"
            elif spec is not None and spec.status == "needs_login":
                reason = "needs a saved login session"
            else:
                reason = "not in config.yaml"
            self._skipped_sites.append({"name": name, "reason": reason})

        if not base:
            if requested:
                self._site_selection_reason = (
                    "Requested by the user: " + ", ".join(sorted(requested))
                )
            self._site_selection_cache[cache_key] = []
            self._last_selected_sites = []
            return []

        candidates = []
        for site in base:
            country, currency = self._site_market(site)
            spec = by_id(site.name)
            candidates.append(
                SiteCandidate(
                    id=site.name,
                    name=site.name,
                    country=country,
                    currency=currency,
                    categories=tuple(
                        getattr(c, "value", str(c)) for c in site.categories
                    ),
                    conditions=tuple(
                        getattr(c, "value", str(c)) for c in site.conditions
                    ),
                    adapter_class=site.adapter_class,
                    notes=spec.notes if spec is not None else "",
                    specialties=spec.specialties if spec is not None else (),
                )
            )

        if requested:
            by_name = {site.name: site for site in base}
            selected = [by_name[name] for name in sorted(requested) if name in by_name]
            reasoning = "Requested by the user: " + ", ".join(sorted(requested))
        else:
            user_country = getattr(self.config.search, "user_country", "SK") or "SK"
            max_sites = getattr(self.config.search, "max_sites", 0) or 0
            picked, reasoning = await self._site_selector.select(
                candidates,
                prompt=prompt,
                user_country=user_country,
                max_sites=max_sites,
            )
            by_name = {site.name: site for site in base}
            selected = [by_name[c.id] for c in picked if c.id in by_name]

        self._site_selection_reason = reasoning
        self._last_selected_sites = selected
        logger.info(
            "Site selection: %s of %d candidate(s) -> %s (%s)",
            len(selected),
            len(base),
            ", ".join(s.name for s in selected) or "none",
            reasoning,
        )
        self._site_selection_cache[cache_key] = selected
        return selected

    @property
    def site_plan(self) -> SitePlan:
        """Selected shops, the reason and every skipped shop with its reason."""
        return SitePlan(
            selected=[site.name for site in self._last_selected_sites],
            reasoning=self._site_selection_reason,
            skipped=list(self._skipped_sites),
            requested=self._site_selection_requested,
        )

    async def search(
        self,
        prompt: str,
        condition: str = Condition.ANY,
        category: str = Category.ANY,
        filters: SearchFilters | None = None,
        on_sites: Callable[[list[str]], None] | None = None,
        sites: list[str] | None = None,
    ) -> list[Deal]:
        """Main search entry point — multi-round with LLM query refinement."""
        all_deals: list[Deal] = []
        seen_urls: set[str] = set()
        rounds: list[SearchRound] = []
        self._skipped_sites = []
        self._last_selected_sites = []

        max_rounds = getattr(self.config.search, "max_rounds", 3)
        retry_on_empty = getattr(self.config.search, "retry_on_empty", True)

        # Query ladder. The model's own phrasing first, then deterministic
        # keyword queries of decreasing specificity. Without this, one bad
        # model phrasing ("mini PC or barebone new/used with Thunderbolt/
        # OCuLink, DDR5 RAM 32GB/64GB, AMD Ryzen") makes every site return
        # zero even though "mini pc ryzen" finds the right products.
        attempts: list[str] = []
        for raw_candidate in (
            await self.llm.generate_search_query_async(prompt),
            self.llm.keyword_query(prompt, max_words=5),
            self.llm.keyword_query(prompt, max_words=2),
        ):
            candidate = (raw_candidate or "").strip()
            if candidate and candidate not in attempts:
                attempts.append(candidate)

        round_num = 0
        while attempts and round_num < max_rounds:
            query = attempts.pop(0)
            round_num += 1
            round_deals = await self._execute_round(
                query,
                condition,
                category,
                seen_urls,
                filters,
                on_sites=on_sites if round_num == 1 else None,
                selection_prompt=prompt,
                requested_sites=sites,
            )
            rounds.append(SearchRound(round_num, query, len(round_deals), round_deals))
            for deal in round_deals:
                if deal.url not in seen_urls:
                    seen_urls.add(deal.url)
                    all_deals.append(deal)
            if not retry_on_empty and not round_deals:
                break

        # Refine for additional, different items once we have something.
        while all_deals and round_num < max_rounds:
            round_num += 1
            query = await self.llm.refine_query(prompt, all_deals, round_num)
            round_deals = await self._execute_round(
                query,
                condition,
                category,
                seen_urls,
                filters,
                selection_prompt=prompt,
                requested_sites=sites,
            )
            rounds.append(SearchRound(round_num, query, len(round_deals), round_deals))
            if not round_deals:
                break
            for deal in round_deals:
                if deal.url not in seen_urls:
                    seen_urls.add(deal.url)
                    all_deals.append(deal)

        # Judge once at the end: fewer LLM calls than per-round judging.
        if all_deals:
            # Ambiguous cards get one batched LLM pass before filters and
            # ranking, so an account-gated price or a hidden shipping cost is
            # known when the effective price is computed.
            await self._enrich_price_quotes(all_deals)

            if filters is not None and not filters.is_empty():
                before_filter = len(all_deals)
                all_deals = FilterEngine.post_filter(all_deals, filters)
                if len(all_deals) != before_filter:
                    logger.info(
                        "Post-filter removed %d deal(s) that ignored the requested filters",
                        before_filter - len(all_deals),
                    )

            # Deterministic form-factor gate before the LLM sees the list.
            # A keyword match on "mini pc" also returns laptops (ZenBook etc.),
            # and the judge kept them often enough to pollute the report.
            before = len(all_deals)
            all_deals = [
                deal
                for deal in all_deals
                if not excluded_by_form_factor(prompt, deal.title)
            ]
            if len(all_deals) != before:
                logger.info(
                    "Dropped %d laptop/notebook listing(s) for a mini-PC request",
                    before - len(all_deals),
                )

            judged = await self.llm.judge_results(prompt, all_deals)
            all_deals = [d for d in all_deals if d.url in judged["keep"]]

        # Rank the whole list. winners_count is the number of highlighted
        # picks, not a cut-off: the report shows every judged deal with a
        # score, so a used classifieds listing is not hidden behind three
        # retailer results.
        final_ranked = await self.llm.rank_results(
            prompt, all_deals, max(len(all_deals), 1)
        )
        return cast(list[Deal], final_ranked)

    async def _enrich_price_quotes(self, deals: list[Deal]) -> None:
        """Let the LLM classify cards the deterministic scanner was unsure about.

        Only quotes built by the regex layer with ``confidence < 0.7`` are
        sent, at most ten per call. A missing or failing model is not an error:
        the deterministic quote stays in place.
        """
        if not deals or self.llm is None:
            return
        classify = getattr(self.llm, "classify_price_quotes", None)
        if classify is None:
            return

        ambiguous: list[tuple[Deal, str]] = []
        for deal in deals:
            quote = deal.price_quote
            if quote is None or quote.source != "regex" or quote.confidence >= 0.7:
                continue
            text = str((deal.metadata or {}).get("card_text") or "")
            if not text:
                continue
            ambiguous.append((deal, text))

        for start in range(0, len(ambiguous), 10):
            batch = ambiguous[start : start + 10]
            items = [
                {
                    "id": f"L{index}",
                    "text": text,
                    "listed_price_eur": deal.price_eur,
                    "currency": deal.original_currency or "EUR",
                }
                for index, (deal, text) in enumerate(batch)
            ]
            try:
                results = await classify(items)
            except Exception as exc:  # noqa: BLE001 - optional enrichment
                logger.info("Price classification pass skipped: %s", exc)
                continue
            if not isinstance(results, dict):
                continue
            for index, (deal, _text) in enumerate(batch):
                payload = results.get(f"L{index}")
                if isinstance(payload, dict):
                    self._apply_price_classification(deal, cast(PricePayload, payload))

    @staticmethod
    def _apply_price_classification(deal: Deal, payload: PricePayload) -> None:
        """Merge a validated LLM classification into an existing quote.

        Deterministic fields win when they matched; the model only fills gaps.
        Trust is recomputed from the merged flags and is never taken from the
        model.
        """
        quote = deal.price_quote
        if quote is None:
            return

        kind = quote.kind
        if kind in (PriceKind.REGULAR, PriceKind.UNKNOWN):
            try:
                llm_kind = PriceKind(str(payload.get("kind", "unknown")))
            except ValueError:
                llm_kind = PriceKind.UNKNOWN
            if llm_kind not in (PriceKind.REGULAR, PriceKind.UNKNOWN):
                kind = llm_kind

        shipping = quote.shipping
        if shipping.is_free is None and shipping.cost_eur is None:
            is_free = payload.get("shipping_is_free")
            cost = payload.get("shipping_cost_eur")
            low = payload.get("shipping_min_eur")
            high = payload.get("shipping_max_eur")
            # The model's numbers arrive unvalidated; coerce before use.
            cost_value = float(cost) if isinstance(cost, (int, float)) else None
            low_value = float(low) if isinstance(low, (int, float)) else None
            high_value = float(high) if isinstance(high, (int, float)) else None
            if is_free is True:
                shipping = ShippingQuote(cost_eur=0.0, is_free=True)
            elif cost_value is not None:
                shipping = ShippingQuote(
                    cost_eur=cost_value, min_eur=low_value, max_eur=high_value, is_free=False
                )
            elif low_value is not None:
                shipping = ShippingQuote(
                    cost_eur=low_value, min_eur=low_value, max_eur=high_value, is_free=False
                )

        bundle = quote.bundle
        llm_quantity = payload.get("bundle_min_quantity") or 1
        if isinstance(llm_quantity, int) and llm_quantity > bundle.min_quantity:
            bundle = BundleTerms(
                min_quantity=llm_quantity,
                total_price_eur=quote.listed_price_eur,
            )

        price_from = quote.price_from or payload.get("price_from") is True
        price_max = quote.price_max_eur
        if price_max is None and payload.get("price_max_eur") is not None:
            price_max = float(payload["price_max_eur"])
        regular_price = quote.regular_price_eur
        if regular_price is None and payload.get("regular_price_eur") is not None:
            regular_price = float(payload["regular_price_eur"])

        warnings = tuple(
            dict.fromkeys([*quote.warnings, *(payload.get("warnings") or [])])
        )
        evidence = tuple(
            dict.fromkeys([*quote.evidence, *(payload.get("evidence") or [])])
        )
        contributed = (
            kind != quote.kind
            or shipping != quote.shipping
            or bundle != quote.bundle
            or price_from != quote.price_from
            or price_max != quote.price_max_eur
            or regular_price != quote.regular_price_eur
        )
        confidence = max(quote.confidence, float(payload.get("confidence", 0.0)))

        deal.price_quote = build_price_quote(
            quote.listed_price_eur,
            kind=kind,
            shipping=shipping,
            bundle=bundle,
            price_from=price_from,
            price_max_eur=price_max,
            regular_price_eur=regular_price,
            evidence=evidence,
            source="llm" if contributed else "regex",
            confidence=confidence,
            warnings=warnings,
        )

    async def _execute_round(
        self,
        query: str,
        condition: str,
        category: str,
        seen_urls: set,
        filters: SearchFilters | None = None,
        on_sites: Callable[[list[str]], None] | None = None,
        selection_prompt: str = "",
        requested_sites: list[str] | None = None,
    ) -> list[Deal]:
        sites = await self._select_sites(
            condition,
            category,
            prompt=selection_prompt,
            requested_sites=requested_sites,
        )
        if on_sites and sites:
            on_sites([site.name for site in sites])
        if not sites:
            return []

        base = max(1, int(getattr(self.config.search, "concurrency", 3)))
        global_semaphore = asyncio.Semaphore(base)
        # Degraded sites (2-4 consecutive failures) may run in parallel, but
        # only half as many at a time as healthy ones.
        degraded_semaphore = asyncio.Semaphore(max(1, base // 2))

        async def run_site(site: WebsiteConfig, semaphore: asyncio.Semaphore) -> list[Deal]:
            async with semaphore:
                try:
                    return await self._search_one_site(site, query, category, filters)
                except Exception as exc:
                    logger.exception(f"[{site.name}] Search error")
                    self._skipped_sites.append(
                        {"name": site.name, "reason": f"search failed: {type(exc).__name__}: {exc}"}
                    )
                    return []

        # Adaptive concurrency: unhealthy sites run serially outside the pool so
        # a flaky site cannot starve healthy ones. Degraded sites share a
        # smaller pool; unknown and healthy sites keep the base parallelism.
        pool: list[tuple[WebsiteConfig, asyncio.Semaphore]] = []
        unhealthy_sites: list[WebsiteConfig] = []
        for site in sites:
            tier = self.health.concurrency_for(site.name, base)
            if tier <= 1:
                unhealthy_sites.append(site)
            elif tier < base:
                pool.append((site, degraded_semaphore))
            else:
                pool.append((site, global_semaphore))

        # Preserve input-site ordering of results for callers that rely on it.
        result_by_site: dict[str, list[Deal]] = {}
        if pool:
            pool_results = await asyncio.gather(*(run_site(s, sem) for s, sem in pool))
            for (site, _), deals in zip(pool, pool_results, strict=True):
                result_by_site[site.name] = deals
        for site in unhealthy_sites:
            # Unhealthy sites run outside the shared pool so they cannot starve
            # healthy ones; they are already serialized by the loop above.
            try:
                result_by_site[site.name] = await self._search_one_site(site, query, category, filters)
            except Exception as exc:
                logger.exception(f"[{site.name}] Search error")
                self._skipped_sites.append(
                    {"name": site.name, "reason": f"search failed: {type(exc).__name__}: {exc}"}
                )
                result_by_site[site.name] = []
        results = [result_by_site[s.name] for s in sites]
        all_deals: list[Deal] = []
        seen: set[str] = set(seen_urls)
        for deals in results:
            for deal in deals:
                if deal.url not in seen:
                    seen.add(deal.url)
                    all_deals.append(deal)
        # Deduplication across rounds belongs to the caller, which owns
        # ``seen_urls`` for the whole search; this method only reports what this
        # round found.
        return all_deals

    async def _search_one_site(
        self,
        site: WebsiteConfig,
        query: str,
        category: str,
        filters: SearchFilters | None,
    ) -> list[Deal]:
        page = None
        started = time.perf_counter()
        self.health.record_search_start(site.name, site.adapter_class)
        try:
            # Per-site stable fingerprint session; fresh page per site, closed after
            page = await self.browser_manager.get_page(session_id=f"search-{site.name}")
            page.set_default_timeout(30000)
            page.set_default_navigation_timeout(30000)
            await apply_session(page.context, site.name)

            # Apply stealth anti-detection settings to the context
            try:
                await page.context.add_init_script("""
                    Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                    Object.defineProperty(navigator, 'languages', {get: () => ['sk-SK', 'sk', 'en']});
                    Object.defineProperty(navigator, 'platform', {get: () => 'Win32'});
                """)
                await page.context.set_extra_http_headers({
                    "Accept-Language": "sk-SK,sk;q=0.9,en;q=0.8",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
                })
            except Exception as exc:  # noqa: BLE001 - stealth is best-effort
                logger.debug("[%s] Stealth setup skipped: %s", site.name, exc)

            profile = self._profile_for(site)
            adapter_profile = (
                profile if profile is not None and profile.is_runtime_ready else None
            )
            country, currency = self._site_market(site)
            site_query = await localise_query(
                self.llm,
                query,
                language_for_country(country),
                self._query_language_cache,
            )
            try:
                adapter_cls = get_adapter(site.adapter_class)
                adapter = adapter_cls(
                    base_url=site.base_url,
                    currency=currency,
                    enrich_limit=getattr(self.config.search, "enrich_limit", 20),
                )
            except ValueError:
                if profile is None or not profile.is_runtime_ready:
                    return []
                from src.searcher.adapters.profile_adapter import ProfileAdapter

                adapter = ProfileAdapter(
                    base_url=site.base_url,
                    profile=profile,
                    currency=currency,
                    enrich_limit=getattr(self.config.search, "enrich_limit", 20),
                )

            # Check cache before searching
            filters_dict: dict[str, Any] = {}
            if filters is not None:
                try:
                    filters_dict = filters.as_dict()
                except Exception as exc:  # noqa: BLE001 - cache key is optional
                    logger.debug("[%s] filters.as_dict failed: %s", site.name, exc)
                    filters_dict = {}
            cached = self._search_cache.get(site.name, site_query, filters_dict)
            deals: list[Deal] = []
            if cached is not None:
                logger.info(f"[{site.name}] Cache hit for {site_query!r}")
                for deal_dict in cached:
                    deal = Deal(**deal_dict) if isinstance(deal_dict, dict) else deal_dict
                    deal.site_name = site.name
                    deals.append(deal)
                latency = (time.perf_counter() - started) * 1000
                self.health.record_search_result(
                    site.name, bool(deals), len(deals), latency
                )
                await asyncio.sleep(1)
                return deals

            # Search page 1
            deals = await adapter.search(
                page,
                site_query,
                max_results=20,
                filters=filters,
                category=category,
                profile=adapter_profile,
            )

            # Anti-bot check after first page load
            block_reason = await detect_block(page)
            if block_reason:
                recovered = await retry_with_backoff(page, lambda: None, max_attempts=2)
                if not recovered:
                    logger.warning(f"[{site.name}] Blocked: {block_reason}")
                    reason = block_reason
                    if sessions.has_session(site.name):
                        reason += (
                            " (saved session may be expired; run: "
                            f"python scripts/login.py --site {site.name})"
                        )
                    self._skipped_sites.append({"name": site.name, "reason": reason})
                    self.health.record_search_result(
                        site.name, False, 0, (time.perf_counter() - started) * 1000, blocked=True
                    )
                    return []

            # Pagination: scrape additional pages up to the limit
            max_pages = int(getattr(self.config.search, "pages_per_site", 3))
            if max_pages > 1:
                async def search_action(p: Page) -> list[Deal]:
                    return await adapter.search(
                        p,
                        site_query,
                        max_results=20,
                        filters=filters,
                        category=category,
                        profile=adapter_profile,
                    )

                additional = await scrape_pages(page, search_action, max_pages=max_pages)
                # Page 1 results already in `deals`; skip duplicates from additional
                seen_urls = {d.url for d in deals}
                for d in additional:
                    if d.url not in seen_urls:
                        deals.append(d)
                        seen_urls.add(d.url)

            # Store results in cache
            cache_deals = [
                {
                    "url": d.url,
                    "title": d.title,
                    "price_eur": d.price_eur,
                    "currency": d.currency,
                    "condition": d.condition,
                    "category": d.category,
                    "site_name": d.site_name,
                }
                for d in deals
            ]
            self._search_cache.set(site.name, site_query, cache_deals, filters_dict)

            latency = (time.perf_counter() - started) * 1000
            self.health.record_search_result(
                site.name, bool(deals), len(deals), latency
            )
            for deal in deals:
                deal.site_name = site.name
            await asyncio.sleep(1)
        except SiteBlockedError as e:
            # Anti-bot interstitial: expected for some sites, not a bug.
            logger.warning(f"[{site.name}] Blocked: {e}")
            reason = str(e)
            if sessions.has_session(site.name):
                reason += (
                    " (saved session may be expired; run: "
                    f"python scripts/login.py --site {site.name})"
                )
            self._skipped_sites.append({"name": site.name, "reason": reason})
            self.health.record_search_result(
                site.name, False, 0, (time.perf_counter() - started) * 1000, blocked=True
            )
            return []
        except Exception as exc:
            logger.exception(f"[{site.name}] Search error")
            self._skipped_sites.append({"name": site.name, "reason": f"search failed: {type(exc).__name__}: {exc}"})
            self.health.record_search_result(
                site.name, False, 0, (time.perf_counter() - started) * 1000
            )
            return []
        else:
            return deals
        finally:
            if page:
                await page.close()

    @staticmethod
    def _diamond_research(payload: dict | None) -> dict:
        """Read the research layer from RecommendationAgent's nested payload."""
        if not isinstance(payload, dict):
            return {}
        candidates = payload.get("all_candidates")
        if not isinstance(candidates, dict):
            return {}
        research = candidates.get("research")
        return research if isinstance(research, dict) else {}

    async def search_with_diamond(
        self,
        prompt: str,
        condition: str = Condition.ANY,
        category: str = Category.ANY,
        filters: SearchFilters | None = None,
    ) -> list[Deal]:
        """
        Execute search using the Diamond Search 7-agent pipeline.
        
        This runs the full agent pipeline:
        1. Research Layer (parallel): Query Expansion, Site Selection, Market Intel
        2. Expertise Layer (parallel): Domain Expert, Latest Tech Tracker
        3. Price Layer (sequential): Price Hunter
        4. Synthesis: Recommendation Agent
        """
        if not self.diamond_search_enabled or not self._diamond_coordinator:
            logger.warning("Diamond Search not available, falling back to standard search")
            return await self.search(prompt, condition, category, filters)
        
        logger.info("Starting Diamond Search pipeline...")
        
        # Execute the diamond search pipeline
        input_data = {
            "prompt": prompt,
            "condition": condition,
            "category": category,
        }

        result = await self._diamond_coordinator.run(input_data)

        if not result.success:
            logger.error(f"Diamond Search failed: {result.error}")
            return await self.search(prompt, condition, category, filters)

        # The coordinator returns the final recommendation
        # We need to also run the actual searches to get real deals
        # The agent pipeline provides intelligence, but we still need to fetch deals
        
        # For now, run standard search with the enhanced queries from the pipeline.
        # The recommendation agent's output can guide which results to prioritize.

        # Re-run the pipeline now that real deals exist, so the expertise,
        # price and synthesis agents actually receive something to score.
        run_id = f"diamond_{utcnow_stamp()}"
        research = self._diamond_research(result.payload)
        queries = (research.get("query_expansion") or {}).get("expanded_queries") or []
        search_query = queries[0] if queries else prompt
        logger.info(f"[{run_id}] research layer -> searching for {search_query!r}")

        deals = await self.search(search_query, condition, category, filters)

        scored, final = await self._diamond_coordinator.score_deals(
            prompt, research, deals, run_id
        )

        evaluated_deals = scored
        best = final.get("final_recommendation") if isinstance(final, dict) else None

        if evaluated_deals:
            # Merge expert scores with deals
            expert_by_url = {d.get("url"): d for d in evaluated_deals if d.get("url")}
            for deal in deals:
                if deal.url in expert_by_url:
                    deal.expert_score = expert_by_url[deal.url].get("expert_score", 0)
                    deal.expert_analysis = expert_by_url[deal.url].get("expert_analysis", "")

        best_title = "n/a"
        if isinstance(best, dict):
            best_title = (best.get("best_deal") or {}).get("title", "n/a")
        logger.info(
            f"Diamond Search completed [run_id={run_id}]: {len(deals)} deals, "
            f"best={best_title}"
        )
        return deals
