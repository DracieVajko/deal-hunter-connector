import importlib.metadata as md

import pytest

import src.searcher.adapters as adapters_module
from src.searcher.adapters import get_adapter, load_entry_point_adapters
from src.searcher.adapters.base import BaseAdapter


def _make_adapter():
    class AcmeAdapter(BaseAdapter):
        name = "acme"
        base_url = "https://acme.example"
        item_selector = ".item"
        results_selector = ".results"

        async def search(self, page, query, max_results=20, filters=None, category="any", profile=None):
            return []

        async def extract_deal(self, page, element):
            return None

    return AcmeAdapter


@pytest.fixture(autouse=True)
def isolated_registry(monkeypatch):
    """Give each test its own registry copy so entries cannot leak across tests."""
    monkeypatch.setattr(
        adapters_module, "ADAPTER_REGISTRY", dict(adapters_module.ADAPTER_REGISTRY)
    )
    monkeypatch.setattr(adapters_module, "_ENTRY_POINTS_LOADED", True)
    yield adapters_module.ADAPTER_REGISTRY


def test_load_entry_point_adapters_registers_external(monkeypatch):
    AcmeAdapter = _make_adapter()

    class FakeEP:
        name = "acme"

        def load(self):
            return AcmeAdapter

    monkeypatch.setattr(
        md, "entry_points", lambda group=None: [FakeEP()] if group == "ads.adapters" else []
    )
    load_entry_point_adapters()
    registry = adapters_module.ADAPTER_REGISTRY
    assert registry["acme"] is AcmeAdapter
    # The contract is honest: every value is a BaseAdapter subclass.
    assert all(issubclass(value, BaseAdapter) for value in registry.values())


def test_entry_point_that_is_not_an_adapter_is_refused(monkeypatch, caplog):
    class NotAnAdapter:
        pass

    class FakeEP:
        name = "not-an-adapter"

        def load(self):
            return NotAnAdapter

    monkeypatch.setattr(
        md, "entry_points", lambda group=None: [FakeEP()] if group == "ads.adapters" else []
    )
    load_entry_point_adapters()
    assert "not-an-adapter" not in adapters_module.ADAPTER_REGISTRY
    assert "not a BaseAdapter subclass" in caplog.text


def test_registry_is_a_plain_mapping():
    assert type(adapters_module.ADAPTER_REGISTRY) is dict
    assert get_adapter("bazos").__name__ == "BazosAdapter"


def test_entry_points_load_lazily(monkeypatch):
    """Importing the package must not run entry-point discovery."""
    monkeypatch.setattr(adapters_module, "_ENTRY_POINTS_LOADED", False)
    calls = []
    monkeypatch.setattr(
        adapters_module, "load_entry_point_adapters", lambda: calls.append("loaded")
    )
    adapters_module._ensure_entry_points()
    assert calls == ["loaded"]
