"""The one place where the bridge changes engine behaviour in memory.

The engine's source is never edited, but three behaviours are the bridge's
business rather than the engine's: which listings survive judging when no model
answers, whether a model is called at all, and which config a search loads. This
module owns those three, in one table, installed once per process and removed
again by :func:`uninstall`.

Rules that keep this honest:

* every patched symbol is listed in :data:`PATCHED_SYMBOLS` with the reason it is
  patched, and ``tests/check_bridge.py`` asserts the list matches reality;
* :func:`install` is idempotent — a second call reconfigures the running state
  instead of stacking a second wrapper (the older code wrapped ``_chat`` twice);
* :func:`uninstall` restores the originals, so a long-lived process (MCP, HTTP)
  can finish a call with the engine exactly as it found it.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
from typing import TYPE_CHECKING
from dataclasses import dataclass, field
from typing import Any, Callable

if TYPE_CHECKING:  # the attributes this module rewrites, declared for the type checker
    from src.cli import app as _app_module
    from src.searcher import playwright_searcher as _searcher_module  # noqa: F401

logger = logging.getLogger(__name__)

#: (module, class or None for a module attribute, attribute, why)
PATCHED_SYMBOLS: tuple[tuple[str, str | None, str, str], ...] = (
    (
        "src.llm.client",
        "LLMClient",
        "_chat",
        "deterministic mode answers every model call with an empty string",
    ),
    (
        "src.llm.client",
        "LLMClient",
        "judge_results",
        "keeps scraped listings when no model answered (price fallback)",
    ),
    (
        "src.llm.client",
        "LLMClient",
        "rank_results",
        "orders by price instead of relevance on the fallback path",
    ),
    (
        "src.searcher.playwright_searcher",
        "PlaywrightSearcher",
        "_enrich_price_quotes",
        "observation point: the last place that sees every scraped listing",
    ),
    (
        "src.searcher.playwright_searcher",
        None,
        "excluded_by_form_factor",
        "bypassed only when the fallback is armed and no model answered",
    ),
    (
        "src.cli.app",
        None,
        "_load_config",
        "applies the plugin's config overlay to the engine's own loader",
    ),
)


@dataclass
class PatchState:
    """What the patch layer decided and observed for one call."""

    ranking_mode: str = "auto"
    deterministic: bool = False
    armed: bool = False
    reason: str = ""
    model_answered: bool = False
    model_calls: int = 0
    blocked_calls: int = 0
    scraped_total: int = 0
    kept: int = 0
    scraped: list[dict] = field(default_factory=list)
    sample_limit: int = 40

    def remember(self, deals) -> None:
        """Record the listings a search is about to judge."""
        deals = list(deals or [])
        self.scraped_total = max(self.scraped_total, len(deals))
        if len(self.scraped) < self.sample_limit:
            room = self.sample_limit - len(self.scraped)
            self.scraped.extend(_deal_row(deal) for deal in deals[:room])

    def as_dict(self) -> dict:
        if self.deterministic:
            label = "deterministic"
        elif self.ranking_mode == "off":
            label = "off"
        elif self.armed:
            label = "fallback"
        elif self.scraped_total and not self.kept:
            label = "model_rejected_all"
        else:
            label = "model"
        return {
            "mode": label,
            "setting": self.ranking_mode,
            "deterministic": self.deterministic,
            "fallback_armed": self.armed,
            "model_answered": self.model_answered,
            "model_calls": self.model_calls,
            "blocked_model_calls": self.blocked_calls,
            "scraped": self.scraped_total,
            "kept": self.kept,
            "reason": self.reason,
            "note": {
                "deterministic": (
                    "No model was called. Keyword filters and price order produced this "
                    "list; the caller judges it."
                ),
                "fallback": (
                    "No model answered. These are the listings that were scraped, "
                    "sorted by price and NOT judged: raw market noise, kept because "
                    "an empty report would be less useful than an honest unfiltered one."
                ),
                "model_rejected_all": (
                    "The model or the deterministic prefilter rejected every listing; "
                    "this zero is a verdict, not a failure."
                ),
                "model": "Ranked by the model.",
                "off": "Fallback disabled: the engine's own gate decides.",
            }.get(label, ""),
        }


def _deal_row(deal) -> dict:
    return {
        "url": getattr(deal, "url", ""),
        "title": getattr(deal, "title", ""),
        "price_eur": getattr(deal, "price_eur", 0.0),
        "condition": getattr(deal, "condition", ""),
        "site_name": getattr(deal, "site_name", ""),
    }


def _probe_model(config) -> bool:
    """True when at least one provider answers. Short timeouts on purpose."""
    try:
        from src.llm.health import run_checks

        statuses = asyncio.run(
            run_checks(config, local=True, cloud=True, local_timeout=3.0, request_timeout=5.0)
        )
        return any(getattr(status, "status", "") == "ok" for status in statuses)
    except Exception as exc:  # noqa: BLE001 - a broken probe means "no model"
        logger.warning("Model probe failed, assuming no model: %s", exc)
        return False


class RuntimePatches:
    """Installed wrappers plus the state they consult."""

    def __init__(self) -> None:
        self.state = PatchState()
        self._originals: dict[tuple[str, str, str], Any] = {}
        self._installed = False
        self._config: Any = None
        self._overlay: Callable[[Any], Any] | None = None

    # -- install / uninstall -------------------------------------------
    def install(
        self,
        config,
        *,
        deterministic: bool = False,
        ranking_mode: str = "auto",
        sample_limit: int = 40,
        overlay_applier: Callable[[Any], Any] | None = None,
    ) -> PatchState:
        """Install the wrappers once, then only adjust their flags."""
        self._config = config
        self._overlay = overlay_applier
        self.state.sample_limit = sample_limit
        self.state.deterministic = deterministic
        self.state.ranking_mode = ranking_mode if ranking_mode in ("auto", "always", "off") else "auto"

        if self.state.deterministic:
            # No model at all: the engine's own deterministic gates decide, so
            # the price fallback stays off.
            self.state.armed = False
            self.state.reason = "deterministic mode: no model used"
        elif self.state.ranking_mode == "off":
            self.state.armed = False
            self.state.reason = "engine gates only (fallback disabled)"
        elif self.state.ranking_mode == "always":
            self.state.armed = True
            self.state.reason = "fallback forced on"
        else:
            answered = _probe_model(config)
            self.state.armed = not answered
            self.state.model_answered = answered
            self.state.reason = "model available" if answered else "no model answered"

        if not self._installed:
            self._wrap_all()
            self._installed = True
        return self.state

    def _wrap_all(self) -> None:
        searcher_module: Any = importlib.import_module("src.searcher.playwright_searcher")
        client_cls = importlib.import_module("src.llm.client").LLMClient
        searcher_cls = searcher_module.PlaywrightSearcher
        app_module: Any = importlib.import_module("src.cli.app")

        self._originals[("src.searcher.playwright_searcher", "PlaywrightSearcher", "_enrich_price_quotes")] = (
            searcher_cls._enrich_price_quotes
        )
        self._originals[("src.searcher.playwright_searcher", "", "excluded_by_form_factor")] = (
            searcher_module.excluded_by_form_factor
        )
        self._originals[("src.llm.client", "LLMClient", "_chat")] = client_cls._chat
        self._originals[("src.llm.client", "LLMClient", "judge_results")] = client_cls.judge_results
        self._originals[("src.llm.client", "LLMClient", "rank_results")] = client_cls.rank_results
        self._originals[("src.cli.app", "", "_load_config")] = app_module._load_config

        state = self.state
        original_enrich = searcher_cls._enrich_price_quotes
        original_form_factor = searcher_module.excluded_by_form_factor
        original_chat = client_cls._chat
        original_judge = client_cls.judge_results
        original_rank = client_cls.rank_results
        original_load_config = app_module._load_config

        async def enrich(self_, deals):
            state.remember(deals)
            return await original_enrich(self_, deals)

        def form_factor(prompt, title):
            if state.armed:
                return False
            return original_form_factor(prompt, title)

        async def chat(self_, *args, **kwargs):
            # One wrapper for both modes: deterministic blocks the call,
            # everything else records whether a model really answered.
            if state.deterministic:
                state.blocked_calls += 1
                return ""
            state.model_calls += 1
            response = await original_chat(self_, *args, **kwargs)
            if isinstance(response, str) and response.strip():
                state.model_answered = True
            return response

        async def judge_results(self_, prompt, deals):
            deals = list(deals or [])
            state.remember(deals)
            result = await original_judge(self_, prompt, deals)
            keep = list((result or {}).get("keep") or [])
            state.kept = len(keep)
            if keep or not deals or not state.armed:
                return result
            for deal in deals:
                metadata = getattr(deal, "metadata", None)
                if isinstance(metadata, dict):
                    metadata["unranked"] = True
                    metadata["unranked_reason"] = state.reason
            state.kept = len(deals)
            logger.warning(
                "[fallback] keeping %d scraped listing(s) unjudged (%s)",
                len(deals),
                state.reason,
            )
            return {"keep": [deal.url for deal in deals]}

        async def rank_results(self_, prompt, deals, top_n):
            if not state.armed:
                return await original_rank(self_, prompt, deals, top_n)

            def price(deal) -> float:
                return float(
                    getattr(deal, "effective_price_eur", 0)
                    or getattr(deal, "price_eur", 0)
                    or 0
                )

            ordered = sorted(deals, key=lambda deal: (price(deal) <= 0, price(deal)))
            return ordered[: max(1, top_n)]

        def load_config(*args, **kwargs):
            config = original_load_config(*args, **kwargs)
            # The applier mutates the config in place (and reports what it
            # changed); it is not a transform, so its return value is ignored.
            if self._overlay is not None:
                self._overlay(config)
            return config

        searcher_cls._enrich_price_quotes = enrich
        searcher_module.excluded_by_form_factor = form_factor
        client_cls._chat = chat
        client_cls.judge_results = judge_results
        client_cls.rank_results = rank_results
        app_module._load_config = load_config

    def uninstall(self) -> bool:
        """Restore every patched symbol. Returns True when something was undone."""
        if not self._installed:
            return False
        searcher_module = importlib.import_module("src.searcher.playwright_searcher")
        client_cls = importlib.import_module("src.llm.client").LLMClient
        app_module = importlib.import_module("src.cli.app")

        targets = {
            ("src.searcher.playwright_searcher", "PlaywrightSearcher", "_enrich_price_quotes"): (
                searcher_module.PlaywrightSearcher,
                "_enrich_price_quotes",
            ),
            ("src.searcher.playwright_searcher", "", "excluded_by_form_factor"): (
                searcher_module,
                "excluded_by_form_factor",
            ),
            ("src.llm.client", "LLMClient", "_chat"): (client_cls, "_chat"),
            ("src.llm.client", "LLMClient", "judge_results"): (client_cls, "judge_results"),
            ("src.llm.client", "LLMClient", "rank_results"): (client_cls, "rank_results"),
            ("src.cli.app", "", "_load_config"): (app_module, "_load_config"),
        }
        for key, (owner, attribute) in targets.items():
            original = self._originals.get(key)
            if original is not None:
                setattr(owner, attribute, original)
        self._originals.clear()
        self._installed = False
        return True

    @property
    def installed(self) -> bool:
        return self._installed

    def patched_symbols(self) -> list[dict]:
        return [
            {"module": module, "class": klass or "", "attribute": attribute, "why": why}
            for module, klass, attribute, why in PATCHED_SYMBOLS
        ]


_ACTIVE: RuntimePatches | None = None


def install(
    config,
    *,
    deterministic: bool = False,
    ranking_mode: str = "auto",
    sample_limit: int = 40,
    overlay_applier: Callable[[Any], Any] | None = None,
) -> PatchState:
    """Install the bridge's memory-only overrides; safe to call repeatedly."""
    global _ACTIVE
    if _ACTIVE is None:
        _ACTIVE = RuntimePatches()
    return _ACTIVE.install(
        config,
        deterministic=deterministic,
        ranking_mode=ranking_mode,
        sample_limit=sample_limit,
        overlay_applier=overlay_applier,
    )


def uninstall() -> bool:
    """Remove the overrides again; the process goes back to stock engine behaviour."""
    global _ACTIVE
    if _ACTIVE is None:
        return False
    undone = _ACTIVE.uninstall()
    _ACTIVE = None
    return undone


def active() -> RuntimePatches | None:
    return _ACTIVE


__all__ = [
    "PATCHED_SYMBOLS",
    "PatchState",
    "RuntimePatches",
    "active",
    "install",
    "uninstall",
]
