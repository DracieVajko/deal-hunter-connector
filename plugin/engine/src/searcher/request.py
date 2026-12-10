"""One object for one search request.

`run_search` took twenty-one keyword arguments, `run_async` re-declared them and
`_resolve_runtime_filters` took ten of them again. They are now carried by a
single frozen dataclass: the CLI command and the bridge build it, and the
resolution chain reads fields off it instead of threading a parameter list.

The keyword signature of ``run_search`` is kept because the bridge and the tests
call it that way; it immediately folds into a ``SearchRequest``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields

from src.config.models import Condition


@dataclass(frozen=True)
class SearchRequest:
    """Everything that shapes one search, in one place."""

    prompt: str
    condition: str = Condition.ANY
    category: str | None = None
    winners: int | None = None
    output_format: str | None = None
    min_price: str | None = None
    max_price: str | None = None
    brand: str | None = None
    location: str | None = None
    shipping: str | None = None
    seller_type: str | None = None
    sort: str | None = None
    extra_filters: list[str] | None = None
    country: str | None = None
    max_sites: int | None = None
    sites: list[str] | None = field(default=None)
    llm_mode: str | None = None
    debug: bool = False
    domain: str | None = None

    @classmethod
    def from_kwargs(cls, prompt: str, **kwargs) -> "SearchRequest":
        """Build a request from keyword arguments, ignoring unknown names.

        Callers (CLI options, the bridge) pass a dict whose keys may grow; an
        unknown key is a caller's surplus, not this object's problem.
        """
        known = {item.name for item in fields(cls)} - {"prompt"}
        accepted = {key: value for key, value in kwargs.items() if key in known}
        return cls(prompt=prompt, **accepted)

    def filter_fields(self) -> dict:
        """The subset the filter resolver needs (everything that shapes filters)."""
        return {
            "min_price": self.min_price,
            "max_price": self.max_price,
            "condition": self.condition,
            "brand": self.brand,
            "location": self.location,
            "shipping": self.shipping,
            "seller_type": self.seller_type,
            "sort": self.sort,
            "extra_filters": self.extra_filters,
        }


__all__ = ["SearchRequest"]
