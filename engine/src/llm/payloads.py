"""Typed shapes for the two dict payloads that cross the LLM boundary.

``judge_results`` returned a bare dict whose one key callers had to remember, and
the price classification passed a fourteen-key dict around as ``dict``. Both are
now TypedDicts: same runtime objects, but the keys are checked by mypy and
discoverable in one place.
"""

from __future__ import annotations

from typing import NotRequired, TypedDict


class JudgeVerdict(TypedDict):
    """What the judge decided for one batch: the URLs that survive."""

    keep: list[str]


class PricePayload(TypedDict, total=False):
    """A model's read of one listing's price story.

    Every field is optional: the model fills what it can, the deterministic
    scanner wins where it matched, and gaps stay unset.
    """

    price_kind: NotRequired[str]
    price_from: NotRequired[bool]
    price_max_eur: NotRequired[float]
    regular_price_eur: NotRequired[float]
    listed_price: NotRequired[float]
    effective_price: NotRequired[float]
    shipping_cost: NotRequired[float]
    shipping_free: NotRequired[bool]
    bundle_items: NotRequired[int]
    coupon_discount: NotRequired[float]
    member_only: NotRequired[bool]
    original_price: NotRequired[float]
    currency: NotRequired[str]
    confidence: NotRequired[float]
    warnings: NotRequired[list[str]]
    evidence: NotRequired[list[str]]
    trust: NotRequired[float]
    note: NotRequired[str]


__all__ = ["JudgeVerdict", "PricePayload"]
