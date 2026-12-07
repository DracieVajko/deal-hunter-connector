"""Domain entities shared by every layer.

Nothing here may import from ``src.searcher``, ``src.llm`` or ``src.storage``:
this module sits at the bottom of the dependency graph so storage, output,
history and the CLI can talk about a listing without loading Playwright.
"""

from .deal import Deal

__all__ = ["Deal"]
