# Reverse engineering: AI Dealer (Auto Deal Researcher)

Analyst: Cindy (running on DracieVajko) · Date: 2026-11-22 · Target is the user's own code.

## 1. How the target was identified

The voice note named `D:\Downloads\PC Commands\AI Dealer`. That path does not exist on this
machine (`D:` has no such tree, and there is no `Downloads\PC Commands` — the real folder uses an
underscore). Searching the actual downloads tree for `*deal*` returned exactly one project:

```
C:\Users\DracieVajko\Downloads\PC_Commands\AI\PersonalAIDealSearcher
```

It is the project the recording describes: Python, deal search, "AI Deal…" in the name, and the
only thing in `AI/` that is not a plugin or a prompt library. Internally it calls itself
**Auto Deal Researcher** (package `auto-deal-searcher`), and its README points at
`github.com/DracieVajko/auto-deal-researcher`.

| Fact | Value |
|---|---|
| Path | `C:\Users\DracieVajko\Downloads\PC_Commands\AI\PersonalAIDealSearcher` |
| Package name / version | `auto-deal-searcher` 0.1.0 |
| Language / declared runtime | Python ≥ 3.11 (`pyproject.toml`), no compiled parts |
| Source size | 23,829 lines of Python in `src/`, 138 modules after excluding tests and caches |
| Whole folder | 761 MB, of which 738 MB is `browser_profile/` (a Chrome profile) |
| Git | **absent** — the copy has no `.git`, so there is no history to diff against |
| UI | CLI (Typer) + a small Flask-style web dashboard, no GUI toolkit |

**Where it lives now (2026-12-12).** The working copy moved to `D:\AI\Projekty\DealHunter` and is
under git (`github.com/DracieVajko/auto-deal-researcher`), so the "no history" row above is
historical. It has moved on since this analysis: it gained an in-app updater (`src/updater.py`,
`src/cli/commands/update.py`), and it still carries the `seen_urls.update(seen)` bug in
`_execute_round` and the old `searcher/listing_filter.py` name — see `engine/FORK.md`, rows 1 and 8b.
`engine/` here is a fork of that tree, pinned at 2026-11-22; compare per-file only through
`FORK.md`, not by assuming the two trees match.

## 2. What it actually does

One sentence: it turns a plain-language shopping request into a ranked, priced, reasoned
comparison of real listings scraped from Slovak, Czech, German and Dutch shops.

The runtime path for a single search:

```
prompt
  → filter extraction (LLM + deterministic multi-language keywords)
  → site selection (catalogue × category × country × profile readiness)
  → Playwright browser (CDP attach to Brave/Chrome, or persistent context)
  → per-site adapter or declarative site profile  → Deal objects
  → price normalisation (CZK/USD/GBP → EUR, shipping, coupons, bundles)
  → storage upsert into SQLite + price sightings
  → scoring / relevance / form-factor filtering (LLM, heuristic fallback)
  → reports: JSON + Markdown + CSV (+ XLSX when openpyxl is present)
```

Three entry points cover it: `ask` (prompt-only), `run` (prompt or prompt file with flags), and
`search` (flags-first). All three converge on `src/cli/search_service.run_pipeline`, which is why
the bridge only has to call one function.

## 3. Module map

| Area | Modules | Role |
|---|---|---|
| CLI | `src/cli/app.py` (1,349 L), `commands/{history,schedule,watch,monitor}.py`, `wizard.py` | Typer app, 24 commands, `run_search()` as the reusable API |
| Search orchestration | `cli/search_service.py` | Builds context, runs pipeline, prunes, saves, alerts |
| Scraping | `searcher/playwright_searcher.py` (983 L), `adapters/*`, `site_profiles.py`, `site_registry.py` | Browser driving, 6 code adapters, 19 declarative YAML profiles |
| Filtering | `searcher/filters.py` (607 L), `filter_extractor.py`, `filter_engine.py` | Filter model, LLM extraction, SK/CZ/DE/PL keyword maps, runtime URL/UI filters |
| Pricing | `searcher/pricing.py` (540 L), `currency.py` | Effective price, price kind, trust score, FX to EUR |
| Storage | `storage/manager.py` (920 L), `schema.py` (488 L) | SQLite with 7 tables and 7 migrations, stdlib `sqlite3` behind a sqlite-utils-shaped shim |
| Intelligence | `intelligence/{deal_scorer,price_tracker,change_detector,specs_researcher}.py` | 0–100 scoring, drops/lows/fake promos, run-to-run diffs, spec research |
| LLM | `llm/{client,health,local_coordinator,model_monitor,protocols}.py` | Local-first chain (LM Studio / Ollama / llama.cpp) then Mistral / Gemini / OpenRouter |
| Agents | `agents/{coordinator}.py` + `research/`, `expertise/`, `price/`, `synthesis/` | The optional 7-agent "Diamond Search" |
| Output | `output/processor.py` (1,951 L), `output/domains/` | Analysis, verdicts, top picks, JSON/MD/CSV/XLSX, per-domain rendering |
| Browser | `browser/{manager,browsers,fingerprint}.py` | CDP attach, persistent context, fingerprint rotation, "blocked page" detection |
| Ops | `diagnostics/`, `scheduler/`, `notifications/`, `dashboard/`, `history/`, `research/` | Selector health, task scheduler, 5 notification channels, web dashboard, trends, DuckDuckGo source lookup |

## 4. Data model (live database, `state/deals.db`)

| Table | Rows now | Key columns |
|---|---|---|
| `deals` | 210 | `url` (unique), `title`, `price_eur`, `condition`, `category`, `site_name`, `first_seen`, `last_seen`, `times_seen`, `effective_price_eur`, `price_kind`, `metadata` (JSON) |
| `runs` | 25 | `id`, `prompt`, `condition`, `category`, `started_at`, `total_deals`, `new_deals`, `status` |
| `alerts` | 0 | `run_id`, `rule_name`, `message`, `severity`, `sent` |
| `price_history` | 0 | one row per sighting: `url`, `price_eur`, `effective_price_eur`, `run_id`, `timestamp` |
| `item_specs` | 0 | researched specs/reviews per item name |
| `alert_rules` | 0 | per-URL target price, cooldown, `is_active` |
| `scheduled_jobs` | 0 | cron/interval jobs for the scheduler service |

Content is real but narrow: 163 bazos, 26 alza, 15 nkon.nl, 6 bazos.cz. `price_history` is empty,
which matters — every price-alert feature (drops, new lows, fake promos) reads that table, so on
this database those tools can only return empty lists until searches start recording sightings.

## 5. Extension points worth keeping

1. **Adapter registry** — `src/searcher/adapters/__init__.py` registers 6 code adapters and also
   loads third-party adapters from the `ads.adapters` entry-point group (a bad plugin is logged
   and skipped, never fatal). This is the clean seam for new shops.
2. **Declarative site profiles** — `src/searcher/site_profiles/*.yaml`, validated by Pydantic and
   sanitised, so a shop can be added without Python. 19 profiles exist (aliexpress, aukro,
   autobazar, heureka, idealo, jysk, mall, mimibazar, mobile.de, obi, solare…).
3. **Product domains** — `data/domains/*.yaml` (`mountain_bike.yaml` present) drive
   domain-specific extraction and report wording.
4. **Prompt folders** — `prompts/single/` (run once) and `prompts/watchdog/` (daily) let a user
   schedule searches as plain text files.
5. **Notification channels** — console, system, webhook, Discord, email, configured in YAML.
6. **LLM providers** — a chain, not a single client; local-first with per-provider health probes
   and a coordination layer that waits for a free local model slot.

## 6. What was verified by running it

| Check | Result |
|---|---|
| `python -m src.cli config-check` | `Config valid`, 7 enabled shops, local LM Studio, 3 winners |
| `python -m src.cli sites` | 7 configured shops; alza/bazos/nay/amazon_de/nkon_nl/ecoprodukt_sk report profile `ready` |
| `python -m src.cli browsers` | Brave and Chrome installed, CDP attach OK, Brave auto-selected |
| `python -m src.cli llm-check` | 0/4 providers healthy — LM Studio is configured at `100.88.219.120:1234` (a Tailscale address) and did not answer in 10 s; no cloud API keys are set |
| `StorageManager('./data/deals.db')` | 210 deals, 25 runs readable |
| Bridge `status` / `sites` / `history` / `alerts` / `deal` / `watchlist` / `reports` | all return `ok: true` against the copied engine |

## 7. Defects and constraints found (evidence, not guesses)

1. **`aiohttp` was missing** from the system Python, so *every* CLI command crashed at import
   (`src/notifications/channels/discord.py`). It is listed in `requirements.txt`, so this is an
   un-run `pip install`, not a code bug. Installed during this session to proceed.
2. **`--help` crashes on a cp1252 console** (`UnicodeEncodeError` on `…`/`ľ` from rich). Not a
   logic bug: `PYTHONIOENCODING=utf-8` fixes it. The bridge forces UTF-8 on its own streams.
3. **A one-line bug made every search return zero deals.** `PlaywrightSearcher._execute_round`
   ended with `seen_urls.update(seen)`, mutating the caller's dedupe set. `search()` then ran its
   own dedupe against a set that already held every URL the round had just found, so all listings
   were skipped and `all_deals` stayed empty — the model gate and the report were never reached.
   The engine's own logs showed nothing: the round logged "Scraped 20 deals from 1 page(s)" and the
   search returned `[]`. Fixed in `engine/src/searcher/playwright_searcher.py` by removing the
   mutation (dedupe belongs to the caller). Verified after the fix: the same prompt returned 19
   deals and a full report with a winner, 12 relevant and 7 filtered listings.
   **Port this to the upstream repository** — every user of this engine loses every search until
   they do.
4. **Declared Python is 3.11–3.13; the machine runs 3.14.10.** Everything exercised above works,
   but that combination is outside the project's stated support and should be treated as
   unverified for the browser-heavy paths.
5. **No LLM reaches this machine.** `100.88.219.120:1234` is Randall's LM Studio over Tailscale and
   did not answer; `127.0.0.1:1234` and Ollama's `11434` refuse; no cloud key is set. The engine still
   degrades gracefully — it logs `All LLM providers failed, falling back to prompt as search query`
   and keeps going — but the *ranking* step is a model gate, not a fallback: `judge_results` keeps
   only listings a model (or its deterministic prefilter) accepts, and with nothing accepted the run
   ends with 0 ranked deals even though pages were scraped. Five live runs were made against the
   copied engine; the fastest finished in 55 s with `ADS_BAZOS_DETAILS=0`, all of them ended at 0
   ranked deals. That is why the plugin ships a health tool, a hard ceiling and a database backup
   instead of a promise.
6. **A run that finds nothing prunes history.** `run_pipeline` calls `prune_missing` unconditionally,
   so the 0-deal runs above removed 18 rows (210 → 192) before the bridge added a backup guard.
7. **`browser_profile/` (738 MB) was not copied.** Saved logins (e.g. Facebook Marketplace) are
   machine- and profile-bound; the copy starts clean, so login-gated shops need a fresh sign-in.
8. **No `.git`** in the copy, so there is no baseline to diff the vendored copy against. The
   original folder remains the upstream of record.

## 8. Decisions taken for the agent port

* **Do not modify the engine.** The bridge imports the engine's own public functions
  (`run_search`, `StorageManager`, `PriceTracker`, `WatchlistManager`, `site_registry`,
  `site_profiles`) and keeps all agent-facing shape in `bridge/deal_hunter_bridge.py`.
* **One JSON contract for every surface.** The Cindy plugin's Node worker, the stdio MCP server
  and a Claude Code / Codex skill all call the same bridge, so behaviour cannot drift between
  hosts.
* **Scope = collector.** Searching, history, stored deals, price alerts, watchlist and reports.
  Left out on purpose: the task scheduler, the web dashboard, the continuous `monitor` loop, the
  `watch` browser re-check and Diamond Search's 7-agent pipeline — they need a daemon or a long
  browser session and do not fit a request/response tool.
* **Vendored copy** (`engine/`) so the plugin is self-contained; `--engine-dir` and
  `DEAL_HUNTER_ENGINE` still point it at the original tree if you prefer one source of truth.

## 9. Not verified

* Ranking **by a model**. That is no longer a goal of the connector: the bridge never calls a
  model, the calling agent judges, and the engine's own CLI keeps that job to itself. The pipeline
  was verified end to end before the switch was removed: "Mini PC RAM" returned 19 deals and a full
  report. A deterministic search has not been re-measured since.
* Price-alert behaviour on non-empty `price_history` (the table has no rows in this database), and
  therefore whether `deals_alerts` reports anything real.
* Login-gated shops (eBay, Facebook) and any anti-bot handling in a fresh profile.
* The dashboard, scheduler and Diamond Search — out of scope for this port and untouched.
* Packaging: `ghost_forge_pack` was not available in this session, so no `.cindy` exists yet and
  the plugin has never been installed by a host.
