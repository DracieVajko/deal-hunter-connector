# Fork notes — what differs from upstream

`engine/` is a copy of the user's **auto-deal-researcher** project, taken on 2026-11-22 and since
changed in place. This file is the record: every difference, why it exists, and whether it has been
offered upstream. Keep it current whenever the copy is refreshed or edited.

Status values: **upstream-pending** (not yet ported), **connector-only** (deliberate divergence),
**upstream-merged** (already in the upstream repository).

| # | Change | File(s) | Why | Status |
|---|---|---|---|---|
| 1 | Removed `seen_urls.update(seen)` at the end of `_execute_round` | `src/searcher/playwright_searcher.py` | It mutated the caller's dedupe set, so `search()` skipped every URL the round had just found and every search returned zero deals. Dedupe across rounds belongs to the caller. | upstream-pending |
| 2 | `Deal` moved to `src/domain/deal.py`; `adapters/base.py` re-exports it; non-scraping modules import from the new home | `src/domain/deal.py`, `src/searcher/adapters/base.py`, storage, output, history, intelligence, `llm/mock_client.py`, `cli/search_service.py`, `scheduler/service.py`, `cli/commands/watch.py` | The domain entity forced storage/output/history to import the scraping layer (and Playwright) just to name a listing. `import src.storage.manager` no longer loads Playwright. | connector-only |
| 3 | `Deal.comparable_price()` added | `src/domain/deal.py` | The effective price was re-derived in at least three places with different semantics. One accessor, with `pricing.comparable_price` still the authority. | connector-only |
| 4 | `_AdapterRegistry` removed; `ADAPTER_REGISTRY` is a plain `dict`; `register_adapter()` refuses non-`BaseAdapter` values; entry points load lazily | `src/searcher/adapters/__init__.py` | Iteration, `len()`, `in` and `__getitem__` disagreed about what the registry contained, and entry-point discovery ran at import time. | upstream-pending |
| 5 | `tests/conftest.py` tolerates an already-registered `--headed` | `tests/conftest.py` | `pytest-playwright` defines `--headed`; registering it twice raised `argparse.ArgumentError`, so the whole suite could not run on a machine with that plugin. | upstream-pending |
| 6 | Dead config keys removed (`llm.local_endpoint`, `llm.model_name`) | `config.yaml` | They are not in the pydantic model: assigning them raises, and on load they are ignored. | upstream-pending |
| 7 | Incident narration trimmed from comments | `src/searcher/playwright_searcher.py` | Comments described past bugs instead of current behaviour; the history lives in this file and the changelog. | connector-only |
| 8a | `parse_filters_from_text` renamed to `parse_explicit_filters`; the test-only `resolve_filters` alias deleted | `src/searcher/filters.py`, tests | Three near-identical names resolved a prompt into filters with different behaviour and rank; `resolve_request` is now the single entry and the deterministic layer says so in its name. | upstream-pending |
| 8b | `searcher/listing_filter.py` renamed to `searcher/form_factor.py` | `src/searcher/form_factor.py`, imports in `llm/client.py`, `output/processor.py`, `playwright_searcher.py`, tests | The module only holds laptop/mini-PC form-factor heuristics; the old name promised general listing filtering. | upstream-pending |
| 9 | `judge_results` returns `JudgeVerdict`, price classification takes `PricePayload` | `src/llm/payloads.py`, `src/llm/client.py`, `src/searcher/playwright_searcher.py` | Both boundary payloads were bare dicts whose keys callers had to remember; mypy now checks them, and the model's numeric fields are coerced before use. | connector-only |
| 10 | `SearchRequest` collapses the 21-keyword search call; `_resolve_runtime_filters` takes the request; `_search_async` lost its vestigial `max_pages`/`headless` slots | `src/searcher/request.py`, `src/cli/app.py` | The same parameter list was re-declared in four functions and rebuilt by hand in the bridge; one frozen dataclass now carries it and `from_kwargs()` ignores surplus keys. | connector-only |
| 11 | `StorageManager.get_deal` alias deleted | `src/storage/manager.py`, tests | Nothing outside the tests called it; `get_deal_by_url` is the documented name. | upstream-pending |
| 12 | `prune_missing(sites=...)` scoped to the shops a run actually searched; `search_service` passes them | `src/storage/manager.py`, `src/cli/search_service.py` | Pruning was global, so a bazos-only run deleted 80+ alza/nkon rows in one call. Verified: a bazos-only search now removes only stale bazos rows (alza 27, nkon 15, bazos_cz 6 untouched). | upstream-pending |
| 13 | Cookie sessions moved to `state/sessions` via `DEAL_HUNTER_SESSIONS`; `save_cookies`, `remove_session`, `known_sites` added | `src/searcher/sessions.py`, bridge | Sessions are user state; keeping them inside the vendored tree meant a refreshed engine lost every login. The bridge points the env var at the database's folder. | connector-only |
| 14 | `detect_new_lows` now means "latest price strictly below every earlier one" | `src/storage/manager.py`, `tests/test_new_lows.py` | The old query compared each row against the URL minimum and asked whether anything earlier was at or below it, so every listing's baseline counted as a new low: 23 of 25 reported "lows" had a price that never moved. Window query + two-sighting requirement; 5 regression tests. | upstream-pending |
| 15 | Scheduler test's hardcoded "not due" date made relative | `tests/test_scheduler_service.py` | `next_run_at="2026-12-01…"` was a time bomb: once the calendar passed it the job became due and the test failed on a machine with a later clock. | upstream-pending |
| 16 | `WatchlistManager.record_check()` added | `src/history/watchlist.py`, bridge, tests | A watch could only ever hold the target it was created with: no way to write a check result back. The bridge's new `watchlist check` action reads the live price with the engine's own page reader and records it. | connector-only |
| 17 | Price-tracking behaviour corrected from the connector side | (bridge, not engine) | The engine records a sighting only when `save_deal` receives a run id, which its pipeline never passes. Until this is fixed upstream, `bridge/deal_hunter_bridge.py` records the sighting and withholds single-observation "new lows". | upstream-pending |
| 18 | `tests/test_layering.py` reads its sources relative to the test file | `tests/test_layering.py` | Both tests opened `src/...` relative to the working directory, so the suite failed whenever it was started from the connector root (`pytest engine`) even though the code was correct. | upstream-pending |

## Refreshing the copy

1. Copy the upstream tree over `engine/`, excluding `browser_profile/`, `data/`, `reports/`, `.git`.
2. Re-apply rows 1, 4, 5, 6, 7 above (or delete the rows once they are upstream-merged).
3. Keep `src/domain/` and the re-exports (rows 2–3), which upstream does not have.
4. Run `python -m pytest tests -m "not live"` in `engine/` and `python tools/check_bridge.py` from the
   connector root; both must pass before the copy is used again.
