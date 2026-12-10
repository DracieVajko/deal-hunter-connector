"""Result processor: JSON + Markdown reports with per-deal analysis.

The plain report used to answer only "what was found". This processor adds
the information a buyer actually needs: whether the listing is the right
product type, a score with a visible breakdown, pros and cons, known specs,
alternatives, and what to verify before paying.
"""

from __future__ import annotations

import csv
import json
import logging
import re
import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

from src.config.models import Condition, OutputConfig
from src.output.cross_site import cross_site_groups, product_key
from src.output.dedup import collapse_duplicates
from src.output.domains import DomainProfile, detect, get
from src.output.domains.ai import proposal_to_profile, propose_domain
from src.output.domains.cache import AI_DRAFT_DIR, load_drafts, save_draft
from src.output.requirements import (
    apply_requirement_guard,
    extract_requirements,
    has_hard_defect,
)
from src.research.web_search import WebSource, comparison_query, search_web
from src.domain.deal import Deal
from src.searcher.form_factor import is_laptop_title, wants_mini_pc_form_factor
from src.searcher.pricing import PriceKind, comparable_price
from src.searcher.site_selection import SitePlan
from src.text.normalize import fold
from src.utils.time import utcnow_stamp

logger = logging.getLogger(__name__)

CONDITION_LABELS = {
    "new": "New",
    "used": "Used",
    "refurbished": "Refurbished",
    "open_box": "Open box",
    "unknown": "Unknown",
}

SELLER_LABELS = {
    "retailer": "Retailer",
    "marketplace": "Marketplace",
    "classifieds": "Private seller (classifieds)",
    "auction": "Auction",
}

VERDICT_LABELS = {
    "buy": "✅ Good buy",
    "watch": "⚠️ Watch",
    "skip": "⛔ Skip",
}

ANALYSIS_CHUNK = 8


@dataclass
class DealAnalysis:
    """One listing plus the reasoning needed to compare it with the others."""

    deal: Deal
    score: float = 0.0
    llm_score: float | None = None
    verdict: str = "watch"
    pros: list[str] = field(default_factory=list)
    cons: list[str] = field(default_factory=list)
    alternatives: list[dict] = field(default_factory=list)
    specs: dict[str, str] = field(default_factory=dict)
    notes: str = ""
    is_laptop: bool = False
    wrong_form_factor: bool = False
    matches_requirements: bool = True
    score_breakdown: dict[str, float] = field(default_factory=dict)
    seller_type: str = ""
    warranty: str = ""
    spec_coverage: dict[str, list[str]] = field(default_factory=dict)
    domain: str = "generic"
    # The exact profile that detected this domain, including an AI draft that
    # is not in DOMAIN_REGISTRY. Consumers resolve `profile or get(domain)`.
    profile: DomainProfile | None = None
    filter_reason: str = ""
    also_at: list[dict] = field(default_factory=list)


def _report_folder_name(slug: str | None) -> str:
    """Safe subfolder name for one search type."""
    raw = (slug or "").strip().lower()
    raw = re.sub(r"[^a-z0-9]+", "-", raw)
    raw = re.sub(r"-{2,}", "-", raw).strip("-")
    return raw or "default"


def _prune_old_runs(report_dir, keep_runs: int) -> None:
    """Keep only the newest keep_runs runs in report_dir."""
    try:
        stems: dict[str, list] = {}
        for path in report_dir.glob("results_*"):
            match = re.match(r"^(results_\d{8}_\d{6})", path.name)
            if not match:
                continue
            stems.setdefault(match.group(1), []).append(path)
        ordered = sorted(stems.keys(), reverse=True)
        for old_stem in ordered[keep_runs:]:
            for path in stems[old_stem]:
                try:
                    path.unlink()
                except OSError:
                    pass
    except OSError:
        pass


class ResultProcessor:
    # Scoring rows every domain has, and the one row only computer enables.
    # A breakdown that omits Connectivity is normalised over 0.95 so a domain
    # without the row still reaches 100.
    BASE_WEIGHTS: ClassVar[dict[str, float]] = {
        "Requirement fit": 0.30,
        "Spec match": 0.25,
        "Price": 0.20,
        "Condition & warranty": 0.10,
        "Seller trust": 0.10,
    }
    CONNECTIVITY_WEIGHT: ClassVar[float] = 0.05
    # A price judgement needs a sample; three listings are not a market.
    MIN_PRICE_SAMPLE: ClassVar[int] = 4
    # The report computes the Price row; the model must not invent one.
    _PRICE_CLAIM_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"\b(?:above|below|over|under)\s+(?:the\s+)?(?:market|reasonable)\b"
        r"|\bmarket\s+value\b|\boverpriced\b|\bprice\s+far\s+exceeds\b",
        re.IGNORECASE,
    )

    def __init__(self, config, llm=None, brand_filter: str | None = None):
        self.config: OutputConfig = config.output
        self.full_config = config
        self.llm = llm
        self.brand_filter = brand_filter
        # --domain / output.domain from the CLI; None means auto-detect.
        # The CLI value overrides this one when it is given.
        self.domain_override = getattr(self.config, "domain", "") or None
        # Where AI drafts are cached; a test may point it at a temp dir.
        self.draft_dir = AI_DRAFT_DIR
        # Determine user's preferred output currency
        self.output_currency = (
            getattr(getattr(self.full_config, "search", None), "default_currency", "") or ""
        ).upper() or "EUR"

    def _format_price(self, deal) -> tuple[float, str]:
        """Convert the listed deal price to the user's output currency."""
        return self._format_amount(deal.price_eur)

    def _format_effective_price(self, deal) -> tuple[float, str]:
        """Convert the comparable price (shipping and bundle aware)."""
        return self._format_amount(comparable_price(deal))

    def _format_amount(self, amount_eur: float) -> tuple[float, str]:
        """Convert one EUR amount to the user's preferred output currency."""
        if amount_eur <= 0:
            return 0.0, self.output_currency
        if self.output_currency == "EUR":
            return amount_eur, "EUR"
        # Convert from EUR to target currency
        rates = getattr(getattr(self.full_config, "search", None), "currency_rates", {})
        rate = rates.get(self.output_currency, 1.0)
        if rate <= 0:
            rate = 1.0
        return amount_eur / rate, self.output_currency

    @staticmethod
    def _price_marker(deal: Deal) -> str:
        """Short human marker explaining why a price is not a plain price."""
        quote = getattr(deal, "price_quote", None)
        if quote is None:
            return ""
        parts: list[str] = []
        if quote.kind == PriceKind.ACCOUNT_GATED:
            parts.append("new user")
        elif quote.kind == PriceKind.COUPON:
            parts.append("coupon")
        elif quote.kind == PriceKind.PROMO:
            parts.append("promo")
        if quote.price_from:
            parts.append("from")
        if quote.bundle.min_quantity > 1:
            parts.append(f"bundle {quote.bundle.min_quantity} pcs")
        if quote.shipping.is_free is not True and quote.shipping.cost_eur is None:
            parts.append("shipping unknown")
        return ", ".join(parts)

    @staticmethod
    def _price_breakdown(deal: Deal) -> str:
        """Explain listed price, shipping, bundle and the effective total."""
        quote = getattr(deal, "price_quote", None)
        if quote is None:
            return f"Item {deal.price_eur:.2f} €"

        quantity = max(1, quote.bundle.min_quantity)
        if quantity > 1:
            text = (
                f"Total {quote.listed_price_eur:.2f} € / {quantity} = "
                f"{quote.listed_price_eur / quantity:.2f} € per unit"
            )
        else:
            text = f"Item {quote.listed_price_eur:.2f} €"

        if quote.shipping.is_free is True:
            text += " + free shipping"
        elif quote.shipping.cost_eur is not None:
            if quantity > 1:
                text += (
                    f" + shipping {quote.shipping.cost_eur:.2f} € "
                    f"({quote.shipping.cost_eur / quantity:.2f} €/unit)"
                )
            else:
                text += f" + shipping {quote.shipping.cost_eur:.2f} €"
        else:
            text += " + shipping unknown"

        text += f" = {quote.effective_price_eur:.2f} €"
        if quote.price_from and quote.price_max_eur is not None:
            text += (
                f" (from {quote.listed_price_eur:.2f} €, "
                f"variants up to {quote.price_max_eur:.2f} €)"
            )
        elif quote.price_from:
            text += f" (from {quote.listed_price_eur:.2f} €)"
        if quote.kind == PriceKind.ACCOUNT_GATED:
            text += " — new-user price"
            if quote.regular_price_eur is not None:
                text += f"; regular price {quote.regular_price_eur:.2f} €"
        if quote.warnings:
            text += " — " + "; ".join(quote.warnings)
        return text

    def _price_breakdown_dict(self, deal: Deal) -> dict:
        """Structured price breakdown for JSON/CSV consumers."""
        quote = getattr(deal, "price_quote", None)
        if quote is None:
            return {
                "listed_price_eur": deal.price_eur,
                "shipping_cost_eur": None,
                "shipping_is_free": None,
                "bundle_min_quantity": 1,
                "effective_price_eur": comparable_price(deal),
                "price_from": False,
                "price_max_eur": None,
            }
        return {
            "listed_price_eur": quote.listed_price_eur,
            "shipping_cost_eur": quote.shipping.cost_eur,
            "shipping_is_free": quote.shipping.is_free,
            "bundle_min_quantity": quote.bundle.min_quantity,
            "effective_price_eur": quote.effective_price_eur,
            "price_from": quote.price_from,
            "price_max_eur": quote.price_max_eur,
        }

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------
    async def save_results(
        self,
        deals: list[Deal],
        output_dir: str | None = None,
        prompt: str | None = None,
        site_plan: SitePlan | None = None,
        price_alerts: list[dict] | None = None,
    ) -> tuple[str, str]:
        """Write one JSON file and one Markdown file.

        The file name is ``results_<timestamp>_<slug>`` where the slug is a
        short AI-generated description of what was searched, so runs are
        identifiable at a glance instead of being a bare timestamp.
        """
        timestamp = utcnow_stamp()
        slug = await self._describe_search_async(prompt)
        stem = f"results_{timestamp}_{slug}" if slug else f"results_{timestamp}"

        base_dir = Path(output_dir or self.config.directory)
        base_dir.mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240 - tiny CLI, not a server
        # One folder per search type so reports stay grouped and old runs can
        # be pruned independently.
        slug_dir_name = _report_folder_name(slug) if slug else "default"
        report_dir = base_dir / slug_dir_name
        report_dir.mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240 - tiny CLI, not a server
        out_dir = report_dir

        # The same item posted twice must not double-count in the median or
        # take two places in the report.
        deals, duplicates_collapsed = collapse_duplicates(deals)

        # Hard brand filter: keep only deals whose title mentions one of the
        # requested brands (comma-separated). Applied before LLM analysis.
        brand_filter = self.brand_filter
        if brand_filter:
            brands = [b.strip().lower() for b in str(brand_filter).split(",") if b.strip()]
            if brands:
                brand_kept = [
                    d for d in deals if any(b in (d.title or "").lower() for b in brands)
                ]
                if brand_kept:
                    deals = brand_kept

        analyses = await self._analyze_deals(deals, prompt)
        relevant = [a for a in analyses if not a.wrong_form_factor]
        filtered = [a for a in analyses if a.wrong_form_factor]
        for analysis in filtered:
            analysis.filter_reason = "Form factor does not match the request"

        # Price-range sanity: drop extreme outliers so a 100 EUR bike is not
        # compared against a 1000 EUR one (Fabia vs Ferrari). Only when we
        # have enough deals to compute a meaningful median.
        if len(relevant) >= 5:
            prices = sorted(comparable_price(a.deal) for a in relevant if comparable_price(a.deal))
            if prices:
                median = prices[len(prices) // 2]
                lo, hi = median * 0.3, median * 3.0
                kept_analyses, dropped = [], []
                for a in relevant:
                    p = comparable_price(a.deal)
                    if p is None or (lo <= p <= hi):
                        kept_analyses.append(a)
                    else:
                        dropped.append(a)
                if dropped and len(kept_analyses) >= 3:
                    for analysis in dropped:
                        price = comparable_price(analysis.deal)
                        analysis.filter_reason = (
                            f"Price outlier: {price:.2f} EUR outside "
                            f"{lo:.2f}-{hi:.2f} EUR"
                        )
                    relevant = kept_analyses
                    filtered = filtered + dropped
        # Best overall deal first: the summary must agree with the scores
        # instead of keeping an arbitrary search order.
        relevant.sort(key=lambda analysis: analysis.score, reverse=True)

        top_n = getattr(getattr(self.full_config, "search", None), "winners_count", 3)

        # LLM-based winner selection: cheapest, best overall, best price/performance.
        # Falls back to score order when no LLM is available or the call fails.
        top_picks: set[str] = set()
        llm_picks = await self._llm_pick_winners(relevant, prompt) if getattr(self, "llm", None) else None
        if llm_picks:
            for url in llm_picks:
                if url:
                    top_picks.add(url)
                    if len(top_picks) >= top_n:
                        break
        if not top_picks:
            for analysis in relevant:
                if analysis.verdict == "skip":
                    continue
                top_picks.add(analysis.deal.url)
                if len(top_picks) >= top_n:
                    break

        json_path = out_dir / f"{stem}.json"
        payload = {
            "prompt": prompt or "",
            "generated_at": timestamp,
            "count": len(relevant),
            "duplicates_collapsed": duplicates_collapsed,
            "filtered_out_count": len(filtered),
            "site_plan": site_plan.as_dict() if site_plan is not None else None,
            "price_alerts": price_alerts or [],
            "deals": [
                self._deal_to_dict(
                    analysis,
                    rank=index,
                    is_top_pick=analysis.deal.url in top_picks,
                )
                for index, analysis in enumerate(relevant, 1)
            ],
            "filtered_out": [
                {
                    "title": a.deal.title,
                    "site_name": a.deal.site_name,
                    "price_eur": a.deal.price_eur,
                    "effective_price_eur": comparable_price(a.deal),
                    "price_kind": (
                        (a.deal.price_quote.kind.value if a.deal.price_quote else "unknown")
                    ),
                    "url": a.deal.url,
                    "reason": a.filter_reason or "Form factor does not match the request",
                }
                for a in filtered
            ],
        }
        with open(json_path, "w", encoding="utf-8") as handle:  # noqa: ASYNC230
            json.dump(payload, handle, indent=2, ensure_ascii=False)

        md_content = self._to_markdown(
            prompt, relevant, filtered, timestamp, top_picks, site_plan=site_plan,
            price_alerts=price_alerts,
        )
        md_path = out_dir / f"{stem}.md"
        with open(md_path, "w", encoding="utf-8") as handle:  # noqa: ASYNC230
            handle.write(md_content)

        # CSV export (stdlib, no extra deps)
        csv_path = out_dir / f"{stem}.csv"
        try:
            import csv
            with open(csv_path, "w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(["rank", "title", "price_eur", "effective_price_eur", "price_kind", "price_trust", "price_warnings", "condition", "site", "score", "verdict", "url", "top_pick"])
                for index, analysis in enumerate(relevant, 1):
                    deal = analysis.deal
                    quote = getattr(deal, "price_quote", None)
                    writer.writerow([
                        index, deal.title, deal.price_eur, comparable_price(deal),
                        quote.kind.value if quote is not None else "unknown",
                        quote.trust if quote is not None else 1.0,
                        " | ".join(quote.warnings) if quote is not None else "",
                        deal.condition, deal.site_name, round(analysis.score, 1),
                        analysis.verdict, deal.url,
                        "yes" if deal.url in top_picks else "no",
                    ])
        except (OSError, csv.Error) as exc:  # noqa: BLE001 - a broken export must not end the run
            logger.warning("CSV export failed: %s", exc)

        # Excel export (openpyxl, optional)
        try:
            import openpyxl
            from openpyxl.styles import Font
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Deals"
            headers = ["rank", "title", "price_eur", "effective_price_eur", "price_kind", "price_trust", "price_warnings", "condition", "site", "score", "verdict", "url", "top_pick"]
            ws.append(headers)
            for c in ws[1]:
                c.font = Font(bold=True)
            for index, analysis in enumerate(relevant, 1):
                deal = analysis.deal
                quote = getattr(deal, "price_quote", None)
                ws.append([
                    index, deal.title, deal.price_eur, comparable_price(deal),
                    quote.kind.value if quote is not None else "unknown",
                    quote.trust if quote is not None else 1.0,
                    " | ".join(quote.warnings) if quote is not None else "",
                    deal.condition, deal.site_name, round(analysis.score, 1),
                    analysis.verdict, deal.url,
                    "yes" if deal.url in top_picks else "no",
                ])
            # widen columns
            ws.column_dimensions["B"].width = 60
            ws.column_dimensions["L"].width = 60
            xlsx_path = out_dir / f"{stem}.xlsx"
            wb.save(xlsx_path)
        except (OSError, ValueError, KeyError) as exc:  # noqa: BLE001 - openpyxl raises broadly
            logger.warning("Excel export failed: %s", exc)

        if filtered:
            logger.info(
                "Filtered %d laptop/notebook listing(s) from the report",
                len(filtered),
            )
        _prune_old_runs(report_dir, max(1, int(getattr(self.config, "keep_runs", 5) or 5)))
        return str(json_path), str(md_path)

    # ------------------------------------------------------------------
    # Naming
    # ------------------------------------------------------------------
    async def _describe_search_async(self, prompt: str | None) -> str:
        """Short kebab-case slug describing the search, from the LLM if possible."""
        if not prompt:
            return ""

        raw = None
        if self.llm is not None:
            try:
                raw = await self.llm._filename_slug_async(prompt)
            except Exception as exc:  # noqa: BLE001 - naming must never break a run
                logger.debug("Slug generation failed: %s", exc)

        if not raw:
            try:
                from src.llm.client import LLMClient

                raw = LLMClient.keyword_query(prompt, max_words=4)
            except Exception as exc:  # noqa: BLE001 - slug fallback is best-effort
                logger.debug("Slug keyword extraction failed: %s", exc)
                raw = prompt

        return self._slugify(raw)

    @staticmethod
    def _slugify(text: str, max_words: int = 5, max_len: int = 48) -> str:
        """Reduce arbitrary text to a safe file-name slug."""
        if not text:
            return ""
        text = text.lower()
        text = re.sub(r"[^a-z0-9]+", "-", text)
        text = re.sub(r"-{2,}", "-", text).strip("-")
        words = [word for word in text.split("-") if word][:max_words]
        slug = "-".join(words)
        if len(slug) > max_len:
            slug = slug[:max_len].rstrip("-")
        return slug

    # ------------------------------------------------------------------
    # Analysis
    # ------------------------------------------------------------------
    async def _analyze_deals(
        self, deals: list[Deal], prompt: str | None
    ) -> list[DealAnalysis]:
        if not deals:
            return []

        analyses = [self._heuristic_analysis(deal, prompt) for deal in deals]

        await self._apply_domain_fallbacks(analyses, prompt)

        if self.llm is not None:
            for start in range(0, len(analyses), ANALYSIS_CHUNK):
                chunk = analyses[start : start + ANALYSIS_CHUNK]
                try:
                    enriched = await self._llm_analyze_batch(chunk, prompt)
                except Exception as exc:  # noqa: BLE001 - heuristics are the fallback
                    logger.warning("LLM deal analysis failed: %s", exc)
                    enriched = []

                # Preferred: match on the explicit listing id. Small models
                # copy "L3" reliably even when they reorder objects or get
                # the numeric index wrong.
                ids = [self._analysis_id(item.get("id")) for item in enriched]
                by_id = {
                    listing_id: item
                    for listing_id, item in zip(ids, enriched, strict=True)
                    if listing_id
                }
                expected = {f"L{index}" for index in range(len(chunk))}
                if len(set(ids)) == len(ids) and expected.issubset(by_id):
                    for index, analysis in enumerate(chunk):
                        self._merge_llm_analysis(
                            analysis, by_id[f"L{index}"], prompt
                        )
                elif len(enriched) == len(chunk):
                    # Positional merge: the prompt promises one object per
                    # listing, in the same order.
                    for analysis, item in zip(chunk, enriched, strict=True):
                        self._merge_llm_analysis(analysis, item, prompt)
                else:
                    for item in enriched:
                        entry_index = item.get("index")
                        if isinstance(entry_index, int) and 0 <= entry_index < len(chunk):
                            self._merge_llm_analysis(chunk[entry_index], item, prompt)

        self._add_cross_alternatives(analyses)
        return analyses

    async def _apply_domain_fallbacks(
        self, analyses: list[DealAnalysis], prompt: str | None
    ) -> None:
        """Second-chance detection for listings the registry left generic.

        Order is spec section 5.3: cached drafts before one live proposal.
        An explicit `--domain` override already won in `_heuristic_analysis`
        and is never replaced here.
        """
        unknown: list[tuple[DealAnalysis, str]] = []
        drafts = {} if self.domain_override else load_drafts(self.draft_dir)
        for analysis in analyses:
            if analysis.domain != "generic":
                continue
            folded = fold(
                f"{analysis.deal.title} "
                f"{json.dumps(analysis.deal.metadata, ensure_ascii=False)}"
            )
            profile = detect(folded, extra=drafts.values())
            if profile.name != "generic":
                analysis.domain = profile.name
                analysis.profile = profile
                analysis.specs = profile.extract(folded)
            else:
                unknown.append((analysis, folded))

        if not unknown or self.llm is None:
            return

        # V1: one live proposal per run, for the first unknown listing only.
        source, source_text = unknown[0]
        proposal = await propose_domain(self.llm, source_text, prompt)
        if proposal is None:
            return
        profile = proposal_to_profile(proposal)
        if profile.matches(source_text) == 0:
            # A draft that cannot even name the listing that produced it is
            # write-only: it would pollute the cache without ever matching.
            # Keep the listing generic and leave the cache clean.
            logger.warning(
                "AI domain proposal %s missed its own listing; discarded",
                proposal.domain,
            )
            return
        try:
            save_draft(proposal, source.deal.title, self.draft_dir)
        except OSError as exc:  # a cache miss must not break the run
            logger.warning("could not cache AI domain draft: %s", exc)
        for analysis, folded in unknown:
            # Apply the proposal only to listings that match its own keywords;
            # a sofa must not borrow a camera's vocabulary.
            if profile.matches(folded) > 0:
                analysis.domain = profile.name
                analysis.profile = profile
        if profile.matches(source_text) > 0:
            # proposal.specs describe the listing that was sent, not the others.
            for key, value in profile.normalize_specs(proposal.specs).items():
                source.specs.setdefault(key, value)

    async def _llm_analyze_batch(
        self, analyses: list[DealAnalysis], prompt: str | None
    ) -> list[dict]:
        """One LLM call for a small batch of listings.

        Batching keeps the cost predictable: a 20-result run needs three calls
        instead of twenty, and the model can compare listings to each other.
        """
        lines = []
        for index, analysis in enumerate(analyses):
            deal = analysis.deal
            seller = analysis.seller_type or "unknown"
            line = (
                f"[L{index}] {deal.title} | {deal.price_eur:.0f} EUR | "
                f"{deal.condition} | {deal.site_name} | seller: {seller} | "
                f"specs: {json.dumps(analysis.specs, ensure_ascii=False)}"
            )
            # The seller's own description is where frame size, fork type and
            # defects are stated. Keep it short so the prompt stays predictable.
            if deal.metadata.get("detail_failed") or deal.metadata.get("detail_skipped"):
                line += " | description: not fetched"
            else:
                description = " ".join(
                    str(deal.metadata.get("description") or "").split()
                )
                if description:
                    line += f" | description: {description[:600]}"
            profile = analysis.profile or get(analysis.domain)
            if profile.key_specs:
                line += " | track these specs: " + ", ".join(profile.key_specs)
            lines.append(line)

        pc_mode = any(analysis.domain == "computer" for analysis in analyses)
        system = (
            "You are a strict second-hand product buyer. Evaluate listings "
            "against the user's request. Use ONLY the information in the listing: "
            "never invent specifications, condition, warranty or defects. Return "
            "exactly one JSON object per listing, in the same order, wrapped in a "
            "JSON array. No prose, no markdown fences."
        )
        rules = [
            '- Copy the listing id (L0, L1, ...) exactly into "id".',
            "- Return one object for every listing, including ones you reject.",
            "- If the listing is not the product the user asked for (a part, an "
            "accessory, a different kind of item), verdict 'skip', score <= 25.",
            "- A used listing is not a defect by itself; judge condition and seller.",
            '- When the request says "A or B", either one satisfies it; never report '
            "the missing one as a defect.",
            "- If a specification is not stated, say 'not stated'. Never claim a "
            "specification is wrong when the listing does not mention it.",
            "- When a listing says its description was not fetched, do not claim "
            "a specification is not stated; say it could not be checked.",
            "- Do not say a price is above or below market; you do not know the "
            "market. The report computes the price score itself.",
            "- Use only the spec keys listed for that listing and omit a key "
            "the listing does not state; when no keys are listed, use short "
            "snake_case keys for facts stated in the listing. Never invent values.",
            "- price_eur is the asking price in EUR.",
            "- Alternatives: at most 2 real, commonly available alternatives worth "
            "considering instead of this listing.",
            "- score is 0-100 for fit to the request, value for money and risk.",
            "- Keep pros and cons to 2-4 short items each.",
        ]
        if pc_mode:
            rules += [
                "- Wrong product type (a laptop when a mini PC/barebone was "
                "requested, a part, an accessory, a monitor) => verdict 'skip', "
                "score <= 25.",
                "- A barebone normally ships without RAM and SSD; treat that as a "
                "cost to budget, not a disqualifier.",
                "- The search already verified the product category. Do not claim "
                "the listing is not a mini PC/barebone; judge the stated specs "
                "instead.",
            ]
        user = (
            f"User request: {prompt or 'find good deals'}\n\n"
            "Listings:\n" + "\n".join(lines) + "\n\n"
            "Schema per listing:\n"
            '{"id": "L0", "index": 0, "score": 0, "verdict": "buy|watch|skip", '
            '"matches_requirements": true, "pros": ["..."], "cons": ["..."], '
            '"specs": {"key": "value"}, '
            '"alternatives": [{"title": "...", "approx_price_eur": 0, "why": "..."}], '
            '"notes": "one sentence"}\n\n'
            "Rules:\n" + "\n".join(rules)
        )
        response = await self.llm._chat(
            system,
            user,
            max_tokens=3000,
            temperature=0.0,
        )
        return self._parse_analysis_json(response)

    @staticmethod
    def _parse_analysis_json(response: str) -> list[dict]:
        """Extract the JSON array from a model reply, tolerating fences/prose."""
        if not response:
            return []
        text = response.strip()
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
        start = text.find("[")
        end = text.rfind("]")
        if start == -1 or end <= start:
            return []
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            logger.debug("Deal analysis JSON parse failed: %s", exc)
            return []
        return [item for item in data if isinstance(item, dict)]

    @staticmethod
    def _analysis_id(value) -> str:
        """Normalize a model-supplied listing id such as ``l3`` to ``L3``."""
        match = re.search(r"L\s*(\d+)", str(value or ""), re.IGNORECASE)
        return f"L{match.group(1)}" if match else ""

    @staticmethod
    def _tidy_text(text: str) -> str:
        """Normalize common model typos in hardware names."""
        return re.sub(r"\bOC\.?\s*uLink\b", "OCuLink", text, flags=re.IGNORECASE)

    def _merge_llm_analysis(
        self, analysis: DealAnalysis, data: dict, prompt: str | None
    ) -> None:
        score = data.get("score")
        if isinstance(score, (int, float)):
            analysis.llm_score = max(0.0, min(100.0, float(score)))
            analysis.score = analysis.llm_score

        verdict = str(data.get("verdict", "")).lower().strip()
        if verdict in VERDICT_LABELS:
            analysis.verdict = verdict

        if data.get("matches_requirements") is False:
            analysis.matches_requirements = False
        if data.get("is_laptop") is True:
            analysis.is_laptop = True
            if wants_mini_pc_form_factor(prompt):
                analysis.wrong_form_factor = True

        for key, attr in (("pros", "pros"), ("cons", "cons")):
            values = data.get(key)
            if isinstance(values, list):
                cleaned = []
                for value in values:
                    text = self._tidy_text(str(value).strip())
                    if not text:
                        continue
                    low = text.casefold()
                    # "Used condition" is not a benefit; bare condition labels
                    # are already covered by the deterministic section.
                    if low in {
                        "new condition",
                        "used condition",
                        "refurbished condition",
                        "unknown",
                    }:
                        continue
                    if key == "pros" and any(
                        marker in low
                        for marker in ("no warranty", "not included", "not specified")
                    ):
                        continue
                    if key == "cons" and self._PRICE_CLAIM_RE.search(low):
                        continue
                    cleaned.append(text)
                if cleaned:
                    merged = self._append_unique(getattr(analysis, attr), cleaned)
                    setattr(analysis, attr, merged)

        # The deterministic layer reads the listing itself; if a required spec
        # is stated and satisfies the request, a model claim of "not stated"
        # is a wrong fact, not a judgement. Drop it — but only facts: a hard
        # defect stays a rejection for its own reason.
        requirements = extract_requirements(prompt or "")
        kept, rescued = apply_requirement_guard(
            analysis.cons, analysis.specs, requirements
        )
        if rescued:
            analysis.cons = kept
            if not has_hard_defect(kept):
                analysis.matches_requirements = True

        specs = data.get("specs")
        if isinstance(specs, dict):
            unknown = {
                "",
                "unknown",
                "n/a",
                "na",
                "none",
                "null",
                "not specified",
                "not stated",
            }
            filtered: dict[str, str] = {}
            for key, value in specs.items():
                if value is None:
                    continue
                text = self._tidy_text(str(value).strip())
                if text.casefold() in unknown:
                    continue
                filtered[str(key)] = text

            # Map through aliases, keep only the domain's vocabulary and never
            # a second price. A generic profile has no vocabulary to enforce.
            profile = analysis.profile or get(analysis.domain)
            for key, value in profile.normalize_specs(filtered).items():
                # The deterministic parser reads the listing itself; the model
                # may fill gaps but must not overwrite a verified value.
                analysis.specs.setdefault(key, value)

        alternatives = data.get("alternatives")
        if isinstance(alternatives, list):
            parsed = []
            for alt in alternatives[:3]:
                if not isinstance(alt, dict):
                    continue
                title = self._tidy_text(str(alt.get("title", "")).strip())
                if not title:
                    continue
                price = alt.get("approx_price_eur", alt.get("price_eur"))
                parsed.append(
                    {
                        "title": title,
                        "price_eur": price if isinstance(price, (int, float)) else None,
                        "why": self._tidy_text(
                            str(alt.get("why", alt.get("reason", ""))).strip()
                        ),
                        "source": "llm",
                    }
                )
            if parsed:
                analysis.alternatives = parsed

        notes = data.get("notes")
        if isinstance(notes, str) and notes.strip():
            analysis.notes = self._tidy_text(notes.strip())

        if analysis.wrong_form_factor:
            analysis.score = min(analysis.score, 20.0)
            analysis.matches_requirements = False
            analysis.verdict = "skip"

    @staticmethod
    def _append_unique(existing: list[str], new_items: list[str], limit: int = 6) -> list[str]:
        """Merge two short bullet lists without repeating the same fact."""

        def normalized(text: str) -> str:
            text = text.casefold()
            text = re.sub(r"(?<=\d)(?=[a-z])", " ", text)
            return re.sub(r"[^a-z0-9]+", " ", text).strip()

        def missing_component(text: str) -> str | None:
            low = normalized(text)
            if not any(
                token in low
                for token in (
                    "no ",
                    "not ",
                    "without",
                    "bez ",
                    "unknown",
                    "not stated",
                    "not specified",
                )
            ):
                return None
            if re.search(r"\b(cpu|processor|ryzen|intel core)\b", low):
                return "cpu"
            if re.search(r"\b(ram|memory|so dimm)\b", low):
                return "ram"
            if re.search(r"\b(ssd|storage|nvme|disk)\b", low):
                return "storage"
            if re.search(r"\b(gpu|graphics)\b", low):
                return "gpu"
            if re.search(r"\b(thunderbolt|oculink|usb4|connectivity|ports?)\b", low):
                return "connectivity"
            return None

        def similar(first: str, second: str) -> bool:
            first_tokens = set(first.split())
            second_tokens = set(second.split())
            if not first_tokens or not second_tokens:
                return False
            return len(first_tokens & second_tokens) / len(
                first_tokens | second_tokens
            ) >= 0.5

        kept = list(existing)
        seen = [normalized(item) for item in kept]
        covered = {missing_component(item) for item in kept}

        for item in new_items:
            candidate = normalized(item)
            if not candidate:
                continue
            if any(
                candidate in other or other in candidate or similar(candidate, other)
                for other in seen
            ):
                continue
            component = missing_component(item)
            if component is not None and component in covered:
                continue
            kept.append(item)
            seen.append(candidate)
            covered.add(component)
            if len(kept) >= limit:
                break
        return kept

    def _heuristic_analysis(self, deal: Deal, prompt: str | None) -> DealAnalysis:
        """Baseline analysis that works without any LLM."""
        seller_type, warranty = self._site_trust(deal)
        laptop = is_laptop_title(deal.title)
        text = fold(f"{deal.title} {json.dumps(deal.metadata, ensure_ascii=False)}")

        profile = detect(text, override=self.domain_override)
        if profile.name == "generic" and laptop:
            # A laptop title is a computer even when it names no PC keyword.
            profile = get("computer")
        specs = profile.extract(text)
        wrong_form = (
            laptop
            and profile.name == "computer"
            and wants_mini_pc_form_factor(prompt)
        )

        matches = self._matches_prompt(prompt, deal, profile.name, specs, wrong_form)
        messages, disqualify = profile.check(specs, prompt)
        if disqualify:
            matches = False
        pros, cons = self._heuristic_pros_cons(
            deal, prompt, specs, seller_type, wrong_form, laptop, profile.name
        )
        cons.extend(messages)

        score = 50.0
        if wrong_form:
            score -= 45
        if matches:
            score += 10
        if specs.get("cpu"):
            score += 5
        if "DDR5" in specs.get("ram", ""):
            score += 5
        if any(token in text for token in ("thunderbolt", "usb4", "oculink")):
            score += 6
        if deal.condition == Condition.NEW:
            score += 6
        elif deal.condition == Condition.OPEN_BOX:
            score += 4
        if seller_type == "classifieds":
            score -= 4

        verdict = "watch"
        if wrong_form or not matches:
            verdict = "skip"
        elif score >= 70:
            verdict = "buy"

        return DealAnalysis(
            deal=deal,
            score=max(0.0, min(100.0, score)),
            verdict=verdict,
            pros=pros,
            cons=cons,
            specs=specs,
            notes="",
            is_laptop=laptop,
            wrong_form_factor=wrong_form,
            matches_requirements=matches,
            seller_type=seller_type,
            warranty=warranty,
            domain=profile.name,
            profile=profile,
        )

    @staticmethod
    def _matches_prompt(
        prompt: str | None,
        deal: Deal,
        domain: str,
        specs: dict[str, str],
        wrong_form: bool,
    ) -> bool:
        if wrong_form:
            return False
        if not prompt:
            return True

        request = fold(prompt)
        if wants_mini_pc_form_factor(request):
            return True
        # Only apply the hardware-token gate to hardware requests. "ram" in
        # "odpruzeny ram" is a bike frame, not memory, and used to mark every
        # bicycle as not matching the request.
        if not ResultProcessor._wants_pc_details(domain, request):
            return True
        hardware_tokens = (
            "ryzen",
            "intel",
            "core i",
            "ddr",
            "ssd",
            "nvme",
            "gpu",
            "radeon",
            "thunderbolt",
            "usb4",
            "oculink",
            "ram",
        )
        listing = fold(f"{deal.title} {json.dumps(deal.metadata, ensure_ascii=False)}")
        return any(token in listing for token in hardware_tokens)

    # Words that mark a request as being about computing hardware. Used to keep
    # CPU/RAM/SSD advice out of bicycle, furniture and other non-PC reports.
    _PC_TERMS = (
        r"\b(pc|notebook|laptop|ultrabook|barebone|mini[ -]?pc|ssd|nvme|"
        r"cpu|gpu|processor|server|workstation|motherboard)\b"
    )

    @staticmethod
    def _wants_pc_details(domain: str, prompt: str | None = None) -> bool:
        """True when CPU/RAM/SSD advice is relevant to this deal."""
        if domain == "computer":
            return True
        return bool(re.search(ResultProcessor._PC_TERMS, fold(prompt or "")))

    def _heuristic_pros_cons(
        self,
        deal: Deal,
        prompt: str | None,
        specs: dict[str, str],
        seller_type: str,
        wrong_form: bool,
        laptop: bool,
        domain: str = "generic",
    ) -> tuple[list[str], list[str]]:
        text = fold(f"{deal.title} {json.dumps(deal.metadata, ensure_ascii=False)}")
        pros: list[str] = []
        cons: list[str] = []

        request = fold(prompt or "")
        unverified = bool(
            deal.metadata.get("detail_failed") or deal.metadata.get("detail_skipped")
        )
        if unverified:
            cons.append(
                "listing description could not be fetched — specs may be missing"
            )
        if wrong_form:
            cons.append("Laptop/notebook form factor — not a mini PC or barebone")
        elif laptop and any(
            word in request for word in ("laptop", "notebook", "ultrabook")
        ):
            pros.append("Laptop/notebook form factor matches the request")
        elif prompt and wants_mini_pc_form_factor(prompt):
            pros.append("Matches the requested mini PC / barebone form factor")

        if self._wants_pc_details(domain, prompt):
            cpu = specs.get("cpu")
            if cpu:
                pros.append(f"Stated CPU: {cpu}")
            elif not unverified:
                # We never read the description; we may not claim it hides
                # the CPU (spec section 14).
                cons.append("Listing does not state the CPU")

            ram = specs.get("ram")
            if ram:
                if ram.startswith("No RAM"):
                    cons.append("Barebone: RAM not included — budget for SO-DIMM modules")
                elif "DDR5" in ram:
                    pros.append(f"DDR5 memory ({ram})")
                else:
                    pros.append(f"Stated memory: {ram}")
            elif not unverified:
                cons.append("Listing does not state the memory size or type")

            storage = specs.get("storage")
            if storage:
                if storage.startswith("No storage"):
                    cons.append("Barebone: no SSD included — budget for an NVMe drive")
                else:
                    pros.append(f"Included storage: {storage}")

            connectivity = specs.get("connectivity")
            if connectivity:
                if any(token in connectivity.lower() for token in ("thunderbolt", "usb4", "oculink")):
                    pros.append(f"High-speed port: {connectivity}")
                else:
                    pros.append(f"Ports mentioned: {connectivity}")
            elif any(token in text for token in ("thunderbolt", "usb4", "oculink")):
                pros.append("Thunderbolt/USB4/OCuLink mentioned in the listing")

        if deal.condition == Condition.NEW:
            pros.append("New item — manufacturer warranty applies")
        elif deal.condition == Condition.OPEN_BOX:
            pros.append("Open-box item — usually discounted with full warranty")
        elif deal.condition == Condition.REFURBISHED:
            pros.append("Refurbished — seller warranty should be confirmed")
        elif deal.condition == Condition.USED:
            cons.append("Used item — inspect and test before paying")

        if seller_type == "classifieds":
            cons.append("Private seller — no statutory warranty, verify the seller")
        elif seller_type == "retailer":
            pros.append("Sold by a retailer — returns and warranty are straightforward")

        return pros, cons

    # ------------------------------------------------------------------
    # Cross-deal scoring and alternatives
    # ------------------------------------------------------------------
    def _populate_cross_site_links(self, analyses: list[DealAnalysis]) -> None:
        groups = cross_site_groups([analysis.deal for analysis in analyses])
        for analysis in analyses:
            analysis.also_at = []
            for other in groups.get(product_key(analysis.deal.title), []):
                if other.url == analysis.deal.url:
                    continue
                analysis.also_at.append(
                    {
                        "title": other.title,
                        "url": other.url,
                        "site_name": other.site_name,
                        "price_eur": comparable_price(other),
                    }
                )

    def _add_cross_alternatives(self, analyses: list[DealAnalysis]) -> None:
        self._populate_cross_site_links(analyses)

        relevant = [
            analysis
            for analysis in analyses
            if not analysis.wrong_form_factor and comparable_price(analysis.deal) > 0
        ]
        prices = [comparable_price(analysis.deal) for analysis in relevant]
        distinct = {round(comparable_price(analysis.deal), 2) for analysis in relevant}
        median = (
            statistics.median(prices)
            if len(distinct) >= self.MIN_PRICE_SAMPLE
            else 0.0
        )

        for analysis in analyses:
            analysis.score_breakdown = self._score_breakdown(
                analysis, median, analyses
            )
            profile = analysis.profile or get(analysis.domain)
            stated = [
                key
                for key in profile.key_specs
                if (analysis.specs.get(key) or "").strip()
            ]
            analysis.spec_coverage = {
                "stated": stated,
                "missing": [key for key in profile.key_specs if key not in stated],
            }
            if analysis.wrong_form_factor:
                analysis.score = min(analysis.score, 20.0)
            else:
                # The final score must be readable from the breakdown shown
                # in the report. The model's own score is kept separately.
                analysis.score = self._weighted_score(
                    analysis.score_breakdown,
                    analysis.profile or get(analysis.domain),
                )

            if analysis.wrong_form_factor or not analysis.matches_requirements:
                analysis.verdict = "skip"
            elif analysis.score >= 70:
                analysis.verdict = "buy"
            elif analysis.score >= 45:
                analysis.verdict = "watch"
            else:
                analysis.verdict = "skip"

        # Second pass: alternative reasons quote the final scores, so they
        # must be computed after every analysis has been scored.
        for analysis in analyses:
            existing = {
                alt.get("title", "").strip().lower() for alt in analysis.alternatives
            }
            candidates = sorted(
                (
                    other
                    for other in relevant
                    if other is not analysis
                    and other.matches_requirements
                    and comparable_price(other.deal) < comparable_price(analysis.deal)
                ),
                key=lambda item: item.score,
                reverse=True,
            )
            if not candidates:
                # No fully matching cheaper deal. Still offer the best
                # alternatives from this search instead of an empty section.
                candidates = sorted(
                    (
                        other
                        for other in relevant
                        if other is not analysis
                        and (
                            other.score > analysis.score
                            or comparable_price(other.deal)
                            < comparable_price(analysis.deal)
                        )
                    ),
                    key=lambda item: item.score,
                    reverse=True,
                )
            for other in candidates:
                if len(analysis.alternatives) >= 3:
                    break
                title_key = other.deal.title.strip().lower()
                if title_key in existing:
                    continue
                other_price = comparable_price(other.deal)
                analysis_price = comparable_price(analysis.deal)
                if other_price < analysis_price:
                    saving = analysis_price - other_price
                    why = (
                        f"Cheaper by {saving:.0f} EUR at {other.deal.site_name}; "
                        f"score {other.score:.0f}/100"
                    )
                else:
                    why = (
                        f"Higher-scoring option at {other.deal.site_name} "
                        f"({other_price:.0f} EUR); score {other.score:.0f}/100"
                    )
                if not other.matches_requirements:
                    why += " (also misses some requirements)"
                analysis.alternatives.append(
                    {
                        "title": other.deal.title,
                        "price_eur": other_price,
                        "why": why,
                        "source": "results",
                    }
                )
                existing.add(title_key)

    def _score_breakdown(
        self, analysis: DealAnalysis, median: float, analyses: list[DealAnalysis]
    ) -> dict[str, float]:
        deal = analysis.deal
        specs = analysis.specs
        profile = analysis.profile or get(analysis.domain)

        if analysis.wrong_form_factor:
            requirement_fit = 0.0
        elif analysis.matches_requirements:
            requirement_fit = 100.0
        else:
            requirement_fit = 15.0

        if profile.key_specs:
            stated = sum(
                1
                for key in profile.key_specs
                if (specs.get(key) or "").strip()
            )
            spec_match = float(round(100 * stated / len(profile.key_specs)))
        else:
            # An unknown product type has no vocabulary to grade against.
            spec_match = 50.0

        deal_price = comparable_price(deal)
        if median and deal_price > 0:
            ratio = deal_price / median
            if ratio <= 0.8:
                price_score = 95.0
            elif ratio <= 1.0:
                price_score = 75.0
            elif ratio <= 1.25:
                price_score = 55.0
            else:
                price_score = 25.0
        else:
            price_score = 50.0

        trust = 1.0
        if deal.price_quote is not None:
            trust = max(0.4, min(1.0, float(deal.price_quote.trust)))
        price_score *= trust

        condition_score = {
            "new": 90.0,
            "open_box": 85.0,
            "refurbished": 70.0,
            "used": 50.0,
        }.get(deal.condition, 40.0)

        seller_score = {
            "retailer": 90.0,
            "marketplace": 70.0,
            "classifieds": 40.0,
            "auction": 45.0,
        }.get(analysis.seller_type, 50.0)

        if analysis.wrong_form_factor:
            spec_match = 0.0
            price_score = min(price_score, 30.0)

        rows: dict[str, float] = {
            "Requirement fit": round(requirement_fit),
            "Spec match": round(spec_match),
            "Price": round(price_score),
            "Condition & warranty": round(condition_score),
            "Seller trust": round(seller_score),
        }
        if "Connectivity" in profile.optional_rows:
            text = fold(
                f"{deal.title} {json.dumps(deal.metadata, ensure_ascii=False)}"
            )
            if any(token in text for token in ("thunderbolt", "usb4", "oculink")):
                connectivity = 90.0
            elif "2.5g" in text or "2.5 g" in text:
                connectivity = 60.0
            elif any(token in text for token in ("hdmi", "displayport", "usb-c")):
                connectivity = 40.0
            else:
                connectivity = 20.0
            rows["Connectivity"] = round(connectivity)
        return rows

    def _weighted_score(
        self, breakdown: dict[str, float], profile: DomainProfile
    ) -> float:
        """Combine a breakdown into the final score over the rows it actually has."""
        weights = dict(self.BASE_WEIGHTS)
        if "Connectivity" in profile.optional_rows:
            weights["Connectivity"] = self.CONNECTIVITY_WEIGHT
        total = sum(weights.values())
        return round(
            sum(
                breakdown.get(label, 0.0) * weight for label, weight in weights.items()
            )
            / total,
            1,
        )

    @staticmethod
    def _site_trust(deal: Deal) -> tuple[str, str]:
        """Resolve seller type and warranty note for a listing's site."""
        from src.searcher.site_registry import by_id

        spec = by_id(deal.site_name)
        if spec is not None:
            return spec.seller_type, spec.warranty_note
        return "unknown", ""

    # ------------------------------------------------------------------
    # Serialisation
    # ------------------------------------------------------------------
    def _deal_to_dict(
        self, analysis: DealAnalysis, rank: int, is_top_pick: bool
    ) -> dict:
        deal = analysis.deal
        price_out, currency_out = self._format_price(deal)
        quote = getattr(deal, "price_quote", None)
        return {
            "rank": rank,
            "is_top_pick": is_top_pick,
            "url": deal.url,
            "title": deal.title,
            "price_eur": deal.price_eur,
            "price": price_out,
            "currency": currency_out,
            "effective_price_eur": comparable_price(deal),
            "price_kind": quote.kind.value if quote is not None else "unknown",
            "price_trust": quote.trust if quote is not None else 1.0,
            "price_warnings": list(quote.warnings) if quote is not None else [],
            "price_breakdown": self._price_breakdown_dict(deal),
            "price_marker": self._price_marker(deal),
            "original_price": deal.original_price,
            "original_currency": deal.original_currency,
            "condition": deal.condition,
            "condition_label": CONDITION_LABELS.get(deal.condition, deal.condition),
            "category": deal.category,
            "site_name": deal.site_name,
            "domain": analysis.domain,
            "seller_type": analysis.seller_type,
            "warranty": analysis.warranty,
            "metadata": deal.metadata,
            "is_laptop": analysis.is_laptop,
            "wrong_form_factor": analysis.wrong_form_factor,
            "matches_requirements": analysis.matches_requirements,
            "score": analysis.score,
            "llm_score": analysis.llm_score,
            "verdict": analysis.verdict,
            "notes": analysis.notes,
            "pros": analysis.pros,
            "cons": analysis.cons,
            "specs": analysis.specs,
            "spec_coverage": analysis.spec_coverage,
            "alternatives": analysis.alternatives,
            "also_at": analysis.also_at,
            "score_breakdown": analysis.score_breakdown,
        }

    # ------------------------------------------------------------------
    # Markdown
    # ------------------------------------------------------------------
    async def _llm_pick_winners(self, relevant, prompt):
        """Ask the LLM to pick winners: cheapest, best overall, best price/performance.

        Returns a list of deal URLs (up to 3) or None on failure.
        """
        if not self.llm or not relevant:
            return None
        # Build a compact summary
        lines = []
        for i, a in enumerate(relevant[:25], 1):
            d = a.deal
            lines.append(
                f"{i}. {d.title[:80]} | {comparable_price(d)} EUR | {d.condition} | "
                f"score {a.score:.0f} | {d.site_name} | {d.url}"
            )
        summary = "\n".join(lines)
        system = (
            "You are a shopping advisor. Given a list of deals, pick exactly 3 winners:\n"
            "1) cheapest: lowest price that is still usable\n"
            "2) best: highest overall value (quality, specs, condition)\n"
            "3) best_value: best price/performance ratio\n"
            "Return ONLY a JSON object: {\"cheapest\": <index>, \"best\": <index>, "
            "\"best_value\": <index>, \"reason\": \"short explanation\"}. "
            "Indices are 1-based from the list. Do not invent indices."
        )
        user = f"Request: {prompt or 'n/a'}\n\nDeals:\n{summary}"
        try:
            raw = await self.llm._chat(system, user, max_tokens=200)
            import json
            import re
            m = re.search(r"\{.*\}", raw, re.S)
            if not m:
                return None
            data = json.loads(m.group(0))
            urls = []
            for key in ("cheapest", "best", "best_value"):
                idx = data.get(key)
                if isinstance(idx, int) and 1 <= idx <= len(relevant[:25]):
                    urls.append(relevant[idx - 1].deal.url)
            # dedupe preserving order
            seen = set()
            out = []
            for u in urls:
                if u and u not in seen:
                    seen.add(u)
                    out.append(u)
            return out or None
        except Exception as exc:
            logger.debug("LLM winner selection failed: %s", exc)
            return None


    def _to_markdown(
        self,
        prompt: str | None,
        relevant: list[DealAnalysis],
        filtered: list[DealAnalysis],
        timestamp: str,
        top_picks: set[str],
        site_plan: SitePlan | None = None,
        price_alerts: list[dict] | None = None,
    ) -> str:
        lines: list[str] = [f"# Deal Search Results — {timestamp}", ""]
        if prompt:
            lines += [f"**Query:** {prompt}", ""]
        lines.append(
            f"**Relevant deals:** {len(relevant)} · "
            f"**Filtered out:** {len(filtered)}"
        )
        lines.append("")
        site_plan_lines = (
            self._site_plan_lines(site_plan) if site_plan is not None else []
        )

        if not relevant:
            lines.append("No deals matching the request were found.")
            lines += site_plan_lines
            if filtered:
                lines += ["", "## Filtered out", ""]
                lines += self._filtered_lines(filtered)
            return "\n".join(lines) + "\n"

        self._populate_cross_site_links(relevant)
        top = self._top_three(relevant, top_picks)
        lines += ["## Winner", ""]
        lines += self._deal_card(top[0][1], 1, top_picks, prompt, label=top[0][0])

        if len(top) > 1:
            lines += ["## Runner-ups", ""]
            for index, (label, analysis) in enumerate(top[1:], 2):
                lines += self._deal_card(
                    analysis, index, top_picks, prompt, label=label
                )

        lines += ["## All found", ""]
        lines += self._all_found_lines(relevant, top_picks)
        lines += self._price_history_lines(relevant)

        if len(top) >= 2:
            lines += self._comparison_lines([analysis for _, analysis in top])
            sources = self._collect_sources([analysis for _, analysis in top])
            if sources:
                winner = top[0][1]
                lines += [
                    f"**Why the winner won:** score {winner.score:.0f}/100, "
                    f"effective price {comparable_price(winner.deal):.2f} EUR, "
                    f"condition {winner.deal.condition or 'unknown'}, "
                    f"{len(sources)} external source(s).",
                    "",
                ]
                lines += self._sources_lines(sources)

        shown_urls = {analysis.deal.url for _, analysis in top}
        others = [
            analysis for analysis in relevant if analysis.deal.url not in shown_urls
        ]
        if others:
            lines += ["---", "", "## Other deals", ""]
            for index, analysis in enumerate(others, len(top) + 1):
                lines += self._deal_card(analysis, index, top_picks, prompt)
        else:
            lines += ["---", ""]

        if site_plan_lines:
            lines += site_plan_lines
        if price_alerts:
            lines += ["", "## Price alerts", ""]
            for alert in price_alerts:
                lines.append(
                    f"- **{alert.get('title', 'Alert')}:** {alert.get('message', '')}"
                )
            lines.append("")
        if filtered:
            lines += ["## Filtered out", ""]
            lines += self._filtered_lines(filtered)

        return "\n".join(lines) + "\n"

    @staticmethod
    def _top_three(
        relevant: list[DealAnalysis], top_picks: set[str]
    ) -> list[tuple[str, DealAnalysis]]:
        """Return the winner plus up to two runner-ups, without duplicates."""
        best = max(relevant, key=lambda analysis: analysis.score)
        cheapest = min(
            relevant, key=lambda analysis: comparable_price(analysis.deal) or float("inf")
        )
        price_performance = max(
            relevant,
            key=lambda analysis: analysis.score / (comparable_price(analysis.deal) or 1.0),
        )

        top: list[tuple[str, DealAnalysis]] = [("🏆 Best overall", best)]
        for label, candidate in (
            ("💰 Cheapest", cheapest),
            ("⚡ Best price/performance", price_performance),
        ):
            if candidate is not None and all(
                candidate is not existing for _, existing in top
            ):
                top.append((label, candidate))

        for analysis in relevant:
            if len(top) >= 3:
                break
            if all(analysis is not existing for _, existing in top):
                top.append(("Runner-up", analysis))
        return top[:3]

    def _all_found_lines(
        self, relevant: list[DealAnalysis], top_picks: set[str]
    ) -> list[str]:
        lines = [
            "| # | Pick | Product | Price | Condition | Site | Score | Verdict | Link |",
            "|---|------|---------|-------|-----------|------|-------|---------|------|",
        ]
        markers: set[str] = set()
        for index, analysis in enumerate(relevant, 1):
            deal = analysis.deal
            price_out, currency_out = self._format_effective_price(deal)
            marker = self._price_marker(deal)
            if marker:
                markers.add(marker)
            pick = "⭐" if deal.url in top_picks else ""
            verdict = VERDICT_LABELS.get(analysis.verdict, analysis.verdict)
            title = self._escape(deal.title)
            if deal.url:
                title = f"[{title}]({deal.url})"
            price_cell = f"{price_out:.2f} {currency_out}"
            if marker:
                price_cell += f" ({marker})"
            lines.append(
                f"| {index} | {pick} | {title} | "
                f"{price_cell} | "
                f"{CONDITION_LABELS.get(deal.condition, deal.condition)} | "
                f"{deal.site_name} | {analysis.score:.0f} | {verdict} | "
                f"[open]({deal.url}) |"
            )
        if markers:
            lines += [
                "",
                "**Price markers:** *new user* = account-gated price; "
                "*coupon* = code required; *from* = lowest variant; "
                "*bundle N pcs* = minimum quantity; "
                "*shipping unknown* = not stated, not treated as free.",
            ]
        lines.append("")
        return lines

    def _price_history_lines(self, relevant: list[DealAnalysis]) -> list[str]:
        try:
            from src.output.charts import price_history_svg
            from src.storage.manager import StorageManager

            storage = StorageManager(self.full_config.storage.db_path)
        except Exception as exc:  # noqa: BLE001 - charts are optional
            logger.debug("Price history storage init failed: %s", exc)
            return []

        charts: list[str] = []
        try:
            for analysis in relevant:
                hist = storage.get_price_history(analysis.deal.url, days=90)
                points = [
                    (
                        row["timestamp"][:10],
                        row.get("effective_price_eur") or row["price_eur"],
                    )
                    for row in (hist or [])
                    if row.get("effective_price_eur") or row.get("price_eur")
                ]
                if len(points) >= 2:
                    svg = price_history_svg(points, title=analysis.deal.title[:40])
                    if svg:
                        charts += [
                            f"### {analysis.deal.title[:60]}",
                            "",
                            svg,
                            "",
                        ]
        except Exception as exc:  # noqa: BLE001 - charts are optional
            logger.debug("Price history chart failed: %s", exc)
            return []
        return ["## Price history", "", *charts] if charts else []

    def _comparison_lines(self, analyses: list[DealAnalysis]) -> list[str]:
        lines = ["## Comparison", ""]
        lines.append(
            "| | "
            + " | ".join(self._escape(a.deal.title[:40]) for a in analyses)
            + " |"
        )
        lines.append("|---|" + "|".join(["---"] * len(analyses)) + "|")
        lines.append(
            "| Price | "
            + " | ".join(f"{comparable_price(a.deal):.2f}" for a in analyses)
            + " |"
        )
        lines.append(
            "| Score | " + " | ".join(f"{a.score:.0f}" for a in analyses) + " |"
        )
        lines.append(
            "| Condition | "
            + " | ".join(a.deal.condition for a in analyses)
            + " |"
        )
        lines.append(
            "| Site | " + " | ".join(a.deal.site_name for a in analyses) + " |"
        )
        spec_keys: list[str] = []
        for analysis in analyses:
            for key in analysis.specs:
                if key not in spec_keys:
                    spec_keys.append(key)
        for key in spec_keys[:6]:
            label = key.replace("_", " ").title()
            lines.append(
                f"| {label} | "
                + " | ".join(a.specs.get(key, "n/a") for a in analyses)
                + " |"
            )
        lines.append(
            "| Link | "
            + " | ".join(f"[open]({a.deal.url})" for a in analyses)
            + " |"
        )
        lines.append("")
        return lines

    def _collect_sources(
        self, analyses: list[DealAnalysis]
    ) -> list[tuple[str, WebSource]]:
        search_config = getattr(self.full_config, "search", None)
        if not getattr(search_config, "sources", True):
            return []
        limit = max(1, int(getattr(search_config, "source_count", 5)))
        collected: list[tuple[str, WebSource]] = []
        seen: set[str] = set()
        for analysis in analyses:
            try:
                found = search_web(
                    comparison_query(analysis.deal.title), max_results=limit
                )
            except Exception as exc:  # noqa: BLE001 - sources are optional
                logger.debug("Source search failed: %s", exc)
                continue
            for source in found:
                if source.url in seen:
                    continue
                seen.add(source.url)
                collected.append((analysis.deal.title, source))
                if len(collected) >= limit:
                    return collected
        return collected

    @staticmethod
    def _sources_lines(sources: list[tuple[str, WebSource]]) -> list[str]:
        lines = ["## Sources", ""]
        for index, (product, source) in enumerate(sources, 1):
            snippet = f" — {source.snippet[:160]}" if source.snippet else ""
            lines.append(
                f"{index}. [{ResultProcessor._escape(source.title)}]"
                f"({source.url}) — for *{ResultProcessor._escape(product[:60])}*"
                f"{snippet}"
            )
        lines.append("")
        return lines

    def _deal_card(
        self,
        analysis: DealAnalysis,
        index: int,
        top_picks: set[str],
        prompt: str | None = None,
        label: str = "",
    ) -> list[str]:
        deal = analysis.deal
        price_out, currency_out = self._format_effective_price(deal)
        lines = [f"### {index}. {deal.title}", ""]
        if label:
            lines.append(f"**Pick:** {label}")
            lines.append("")
        lines.append(
            f"- **Price:** {price_out:.2f} {currency_out} "
            f"— {self._price_breakdown(deal)}"
        )
        marker = self._price_marker(deal)
        if marker:
            lines.append(f"- **Price note:** {marker}")
        lines.append(
            f"- **Condition:** {CONDITION_LABELS.get(deal.condition, deal.condition)}"
        )
        lines.append(f"- **Site:** {deal.site_name}")
        profile = analysis.profile or get(analysis.domain)
        total = len(profile.key_specs)
        if total:
            stated = len(analysis.spec_coverage.get("stated", []))
            lines.append(
                f"- **Domain: {analysis.domain}** — {stated}/{total} specs stated"
            )
        else:
            lines.append(f"- **Domain: {analysis.domain}**")
        if analysis.seller_type:
            seller_label = SELLER_LABELS.get(analysis.seller_type, analysis.seller_type)
            lines.append(f"- **Seller:** {seller_label}")
        if analysis.warranty:
            lines.append(f"- **Warranty:** {analysis.warranty}")
        lines.append(f"- **Link:** [{deal.url}]({deal.url})")
        lines.append(
            f"- **Score:** {analysis.score:.0f}/100 · "
            f"**Verdict:** {VERDICT_LABELS.get(analysis.verdict, analysis.verdict)}"
            + (" · ⭐ Top pick" if deal.url in top_picks else "")
        )
        lines.append("")
        if analysis.notes:
            lines.append(f"**Assessment:** {analysis.notes}")
            lines.append("")

        if analysis.specs:
            lines.append("**Specs found in the listing:**")
            for label, value in analysis.specs.items():
                pretty_label = {
                    "cpu": "CPU",
                    "ram": "RAM",
                    "gpu": "GPU",
                    "wheel_size": "Wheel size",
                    "frame_size": "Frame size",
                    "suspension": "Suspension",
                    "brakes": "Brakes",
                    "drivetrain": "Drivetrain",
                }.get(label, label.replace("_", " ").title())
                lines.append(f"- {pretty_label}: {value}")
            lines.append("")

        if analysis.pros:
            lines.append("**✅ Pros**")
            lines += [f"- {pro}" for pro in analysis.pros]
            lines.append("")

        if analysis.cons:
            lines.append("**❌ Cons**")
            lines += [f"- {con}" for con in analysis.cons]
            lines.append("")

        if analysis.alternatives:
            lines.append("**🔄 Alternatives to consider**")
            for alt in analysis.alternatives:
                price = alt.get("price_eur")
                price_text = f"{price:.0f} €" if isinstance(price, (int, float)) else "price n/a"
                why = f" — {alt['why']}" if alt.get("why") else ""
                lines.append(f"- **{alt['title']}** ({price_text}){why}")
            lines.append("")

        if analysis.also_at:
            lines.append("**🔗 Also at**")
            for other in analysis.also_at:
                price = other.get("price_eur")
                price_text = (
                    f"{price:.2f} €" if isinstance(price, (int, float)) else "price n/a"
                )
                lines.append(
                    f"- [{other['site_name']}]({other['url']}) — {price_text}"
                )
            lines.append("")

        if analysis.score_breakdown:
            lines.append("**📊 Score breakdown**")
            lines.append("")
            lines.append("| Criterion | Score |")
            lines.append("|-----------|-------|")
            for label, score_value in analysis.score_breakdown.items():
                lines.append(f"| {label} | {score_value:.0f}/100 |")
            lines.append("")

        lines.append("**Before you buy**")
        for check in self._checklist(deal, analysis, prompt):
            lines.append(f"- {check}")
        lines += ["", "---", ""]
        return lines

    @staticmethod
    def _checklist(
        deal: Deal, analysis: DealAnalysis, prompt: str | None = None
    ) -> list[str]:
        pc = ResultProcessor._wants_pc_details(analysis.domain, prompt)
        if deal.condition in (Condition.NEW, Condition.OPEN_BOX):
            items = [
                "Confirm the warranty length and who honours it.",
                "Check the return window and who pays return shipping.",
            ]
            if pc:
                items.append(
                    "Verify the box contains the power adapter and mounting kit."
                )
            else:
                items.append("Verify the box contains all listed accessories and parts.")
        else:
            items = [
                (
                    "Test the device before paying (boot, ports, Wi-Fi, thermals)."
                    if pc
                    else "Inspect the item in person before paying — check for "
                    "damage, wear and missing parts."
                ),
                "Ask for the purchase receipt and any remaining warranty.",
                "Check the seller's history and prefer in-person pickup.",
            ]
            if pc:
                items.append("Confirm the exact RAM and SSD configuration in person.")
                if not analysis.specs.get("ram"):
                    items.append(
                        "Ask for a screenshot of the memory configuration."
                    )
        return items

    @staticmethod
    def _site_plan_lines(site_plan: SitePlan) -> list[str]:
        lines = ["## Shops searched", ""]
        if site_plan.selected:
            label = (
                "Selected (requested by the user)"
                if site_plan.requested
                else "Selected automatically"
            )
            lines.append(label + ": " + ", ".join(site_plan.selected) + ".")
        else:
            lines.append("No shop was selected.")
        if site_plan.reasoning:
            lines.append("")
            lines.append(f"Reason: {site_plan.reasoning}.")
        if site_plan.skipped:
            lines.append("")
            skipped = "; ".join(
                f"{item.get('name', '?')} ({item.get('reason', 'skipped')})"
                for item in site_plan.skipped
            )
            lines.append(f"Skipped: {skipped}.")
        lines.append("")
        return lines

    @staticmethod
    def _filtered_lines(filtered: list[DealAnalysis]) -> list[str]:
        lines = [
            "These listings were removed from the ranking:",
            "",
        ]
        lines.append("| Product | Price | Site | Reason | Link |")
        lines.append("|---------|-------|------|--------|------|")
        for analysis in filtered:
            deal = analysis.deal
            reason = analysis.filter_reason or "Form factor does not match the request"
            lines.append(
                f"| {ResultProcessor._escape(deal.title)} | "
                f"{comparable_price(deal):.0f} € | {deal.site_name} | "
                f"{ResultProcessor._escape(reason)} | [open]({deal.url}) |"
            )
        lines.append("")
        return lines

    @staticmethod
    def _escape(text: str) -> str:
        return (text or "").replace("|", "\\|")
