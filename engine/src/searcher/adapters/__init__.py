"""Site adapters registry."""

import importlib.metadata as _md
import logging

from .alza import AlzaAdapter
from .amazon import AmazonAdapter
from .backmarket import BackMarketAdapter
from .base import BaseAdapter, Deal, SiteBlockedError
from .bazos import BazosAdapter
from .ebay import EbayAdapter
from .facebook import FacebookAdapter
from .profile_adapter import ProfileAdapter

logger = logging.getLogger(__name__)

_ENTRY_POINTS_LOADED = False


def register_adapter(name: str, adapter: type) -> bool:
    """Register one adapter class under *name*.

    The registry's contract is "a mapping of name to BaseAdapter subclass", so
    anything else is refused here rather than silently stored and skipped later
    by iteration. Third-party entry points go through this same door.
    """
    if not (isinstance(adapter, type) and issubclass(adapter, BaseAdapter)):
        logger.warning(
            "Refusing to register adapter %r: %r is not a BaseAdapter subclass",
            name,
            adapter,
        )
        return False
    ADAPTER_REGISTRY[name] = adapter
    return True


ADAPTER_REGISTRY: dict[str, type[BaseAdapter]] = dict(
    {
        "alza": AlzaAdapter,
        "amazon": AmazonAdapter,
        "bazos": BazosAdapter,
        "backmarket": BackMarketAdapter,
        "facebook": FacebookAdapter,
        "ebay": EbayAdapter,
    }
)


def get_adapter(name: str) -> type[BaseAdapter]:
    """Get adapter class by name, loading third-party adapters on first use."""
    _ensure_entry_points()
    if name not in ADAPTER_REGISTRY:
        msg = f"No adapter for site: {name}. Available: {list(ADAPTER_REGISTRY.keys())}"
        raise ValueError(msg)
    return ADAPTER_REGISTRY[name]


def load_entry_point_adapters() -> None:
    """Load third-party adapters from the ``ads.adapters`` entry point group.

    Called lazily on the first ``get_adapter`` lookup instead of at import time,
    so importing this package no longer pulls in every adapter (and Playwright)
    for code that only needs the Deal dataclass. One bad plugin is logged and
    skipped, and non-adapter entries are refused by ``register_adapter``.
    """
    global _ENTRY_POINTS_LOADED
    _ENTRY_POINTS_LOADED = True
    for ep in _md.entry_points(group="ads.adapters"):
        try:
            adapter = ep.load()
        except Exception as exc:  # noqa: BLE001 - one bad plugin must not break core
            logger.warning("Failed to load adapter plugin %s: %s", ep.name, exc)
            continue
        register_adapter(ep.name, adapter)


def _ensure_entry_points() -> None:
    if not _ENTRY_POINTS_LOADED:
        load_entry_point_adapters()


__all__ = [
    "ADAPTER_REGISTRY",
    "AlzaAdapter",
    "AmazonAdapter",
    "BackMarketAdapter",
    "BaseAdapter",
    "BazosAdapter",
    "Deal",
    "EbayAdapter",
    "FacebookAdapter",
    "ProfileAdapter",
    "SiteBlockedError",
    "get_adapter",
    "load_entry_point_adapters",
]
