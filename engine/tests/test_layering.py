import pathlib

# The suite has to pass from the connector root and from engine/, which is how
# CI and the "run the engine tests" instructions invoke it. Paths are therefore
# anchored to this file, not to the working directory.
ENGINE = pathlib.Path(__file__).resolve().parents[1]


def _read(*parts: str) -> str:
    return ENGINE.joinpath(*parts).read_text(encoding="utf-8")


def test_config_does_not_import_searcher():
    src = _read("src", "config", "__init__.py")
    assert "src.searcher" not in src and "searcher.currency" not in src


def test_llm_client_does_not_import_deal():
    src = _read("src", "llm", "client.py")
    assert "from src.searcher.adapters.base import Deal" not in src
    assert "import Deal" not in src
