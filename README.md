# Deal Hunter connector

One engine, three agent surfaces: a Cindy plugin, a stdio MCP server for Codex and Claude
Code, and a skill that calls the same bridge from a shell.

The engine is your own **Auto Deal Researcher** project, vendored unchanged under
`engine/`. Everything agent-facing lives outside it, so re-copying the engine never loses
this work.

```
deal-hunter-connector/
  state/                      live database, backups, watchlist, reports (git-ignored)
  engine/                     the Auto Deal Researcher project, copied 2026-11-22
  bridge/
    deal_hunter_bridge.py     the only seam: tool in, one JSON object out
  plugin/                     Cindy plugin source (manifest, brain, worker, settings, skill)
  variants/mcp/               stdio MCP server for Claude, Claude Code, Codex, Cursor…
  variants/http/              HTTP + OpenAPI for ChatGPT Actions, n8n, any OpenAPI host
  variants/claude-skill/      the same tools as an agent skill (no server)
  tools/check_bridge.py       84 behavioural checks for the bridge, no browser needed
  tools/build_package.py      builds the unsigned .cindy package from plugin/
  docs/
    REVERSE-ENGINEERING.md    what the engine is, mapped from the code
    INSTALL.md                requirements, setup, first search
    SETTINGS.md               every setting, what it overrides, data safety
    AUTOMATIONS.md            scheduled tasks: what Cindy can do, and how
    AUTOMATION-PROMPTS.md     ready-to-paste prompts
    HOSTS.md                  ChatGPT / Claude / Codex / Cursor / n8n setup
    AGENTS-plugin.md          maintainer notes and hard rules
```

## Quick start

```bash
pip install -r engine/requirements.txt        # once, in this repo
python plugin/tests/smoke.mjs                 # 53 checks: the plugin brain itself
python tools/check_bridge.py                  # 86 checks (97 with --with-search)
python plugin/tests/check_manifest.py         # 160 checks: manifest <-> brain <-> bridge
python bridge/deal_hunter_bridge.py status
python tools/build_package.py                 # unsigned .cindy, imports in Cindy's plugin page
```

Then either install the plugin (see `docs/INSTALL.md`) or register the MCP server:

```bash
python variants/mcp/deal_hunter_mcp.py --list
```

## The bridge

One file, 12 verbs, one JSON object per run on stdout. Engine noise goes to stderr, so a
caller can always parse stdout in one `json.loads`. Failures are structured with a stable
code (`ENGINE_NOT_FOUND`, `PYTHON_IMPORT_ERROR`, `MISSING_PROMPT`, `DEAL_NOT_FOUND`, …).

| Tool | What it answers |
|---|---|
| `status` | engine path, enabled shops, stored counts, browsers — no network |
| `health` | are the model backends and the browser usable right now |
| `sites` | the marketplace catalogue with enabled state and profile readiness |
| `search` | one live search, ranked, plus the written report paths |
| `history` | deals and runs already stored, with filters |
| `deal` | one stored deal with price history and trend |
| `alerts` | price drops, new lows, fake promos, alert rules, target proximity |
| `watchlist` | list / add / remove / trend watched listings |
| `reports` | list stored reports, or read one |
| `cache` | inspect or clear the scraped-page cache |
| `prices` | price-history size, and seed a baseline from stored deals |
| `login` | which shops need a sign-in, and open a visible browser to do it once |
| `configure` | plugin-side settings (engine-local; not exposed over MCP/HTTP) |
| `cache` | inspect or clear the scraped-page cache |

```bash
python bridge/deal_hunter_bridge.py history --since-days 7 --limit 5 --sort price_asc
python bridge/deal_hunter_bridge.py search --json '{"prompt": "Mini PC 32 GB RAM", "max_sites": 2}'
python bridge/deal_hunter_bridge.py --engine-dir /other/checkout status
```

`--engine-dir` or `DEAL_HUNTER_ENGINE` point the bridge at a different engine checkout;
`DEAL_HUNTER_CONFIG` changes the config file, and `DEAL_HUNTER_LOG=WARNING|INFO|DEBUG`
changes verbosity.

Settings live in the plugin (`/kv`) and are applied **in memory** on top of
`engine/config.yaml`, which the plugin never rewrites: search defaults, model endpoint, browser,
which shops take part, log level, time ceiling. `deals_configure` lets the agent change them, and
`deals_status` reports exactly what took effect. Full table: `docs/SETTINGS.md`.

Every search copies the deal database to `state/backup/` first — the engine prunes deals it
did not see, and a run that finds nothing once cost 18 rows before that guard existed.

Price history had never been written: the engine records a sighting only when its save call receives
a run id, and its pipeline never passed one, so every price alert was structurally zero. The bridge
now records a sighting for every listing a search returns, `deals_prices` can seed a baseline from
the stored database, and `deals_alerts` withholds "new lows" that have only one observation instead
of reporting them as market events. The database here carries 274 baseline sightings.

When **no model answers**, a search does not end at zero: the bridge keeps the scraped listings,
sorted by price and marked unjudged (`ranking.mode: fallback`), because an honest unfiltered list
beats an empty report. Set `ranking_fallback: off` for the engine's original behaviour. Every search
also clears the engine's page cache first (`fresh`), since the engine caches empty scrapes for an
hour and would otherwise replay them without opening a browser.

## Scheduled tasks

Cindy automations are ordinary agent tasks with a prompt and a cron, and they can call these tools.
No new permission is needed for the plugin to be usable that way: `docs/AUTOMATIONS.md` explains
what was verified, and `docs/AUTOMATION-PROMPTS.md` has prompts ready to paste. Five
`recommendations` in the manifest also make Cindy offer these tasks on its home screen.

## What the bridge overrides

The engine's source is never edited. Three behaviours are the bridge's business and are applied in
memory, in one place (`bridge/runtime_patches.py`), installed once per process and removed again
when the call ends:

| Patched symbol | Why |
|---|---|
| `LLMClient._chat` | `llm_mode: none` answers every model call with an empty string |
| `LLMClient.judge_results` | keeps scraped listings when no model answered |
| `LLMClient.rank_results` | orders by price instead of relevance on the fallback path |
| `PlaywrightSearcher._enrich_price_quotes` | observation point: sees every scraped listing |
| `excluded_by_form_factor` | bypassed only when the fallback is armed and no model answered |
| `src.cli.app._load_config` | applies the plugin's config overlay to the engine's own loader |

`PATCHED_SYMBOLS` in that module is the auditable list, `install()` is idempotent (a second call
reconfigures flags instead of stacking wrappers), and `uninstall()` restores the originals, so an
MCP/HTTP worker does not carry one call's mode into the next. `tools/check_bridge.py` asserts the
table size, the reason on every row and that `_chat` is the engine's own again after uninstall.

## Who does what (Python vs model)

Searching is deterministic Python and does not need a model at all:

| Step | Done by | Notes |
|---|---|---|
| Turn a request into a query | Python (keyword extraction) or the model | `llm_mode: none` keeps both query and filters keyword-based |
| Open shops, parse cards, prices, shipping, currency | Python + Playwright + regex | the part that must not hallucinate |
| Reject impossible listings (budget, accessory, wrong form factor) | Python rules | deterministic prefilter, runs before any model |
| Judge the shortlist | model, if one answers | the only step that is model work; `none` skips it |
| Order the shortlist | Python (cheapest first) in deterministic mode | model ranking is the alternative |
| Write the report | Python | Markdown/JSON/CSV/XLSX, same layout either way |

So `llm_mode: none` is a first-class mode, not a degraded one: the listings, prices and links are the
same, only the model's opinion is missing. That is the default to give an automation.

## Playwright here: what was actually observed

It works. On this machine, in this copy:

- `chromium.launch_persistent_context` with **Brave**, headless, own profile: page ready in **2.9 s**.
- bazos search page: HTTP 200, 40 result cards, 20 parsed deals, detail page 0.7 s.
- Two live searches produced 19 and 20 real deals with reports and a database backup.
- `connect_over_cdp` to `127.0.0.1:9222` fails fast (`ERR_CONNECTION_REFUSED`) and the engine falls
  back to its own profile — that fallback is expected, not an error.

What does *not* work is the model at `127.0.0.1:1234` (nothing listens) — unrelated to Playwright.
Limits that are real: it runs on this computer only, login-gated shops (eBay, Facebook) need one
visible sign-in, and a site can change its DOM and break its adapter.

An agent can help around the edges — its own browser tool to open a listing the engine returned and
confirm the price, or a desktop agent to start LM Studio — but the scraping itself must stay in the
engine, because that is the part with deterministic parsing.

## Why a bridge instead of a plugin-only rewrite

The engine is 24k lines of Python with Playwright, SQLite and a model chain. Rewriting it
inside a plugin sandbox would be a second product with a second set of bugs. The bridge
calls the engine's own public functions (`run_search`, `StorageManager`, `PriceTracker`,
`WatchlistManager`) and leaves the logic where it is. If the engine improves, the plugin
improves.

## Status

Verified: every read-only tool against the real database (210 deals, 25 runs), the watchlist
round-trip, overrides taking effect without touching `config.yaml`, the database backup, the cache
tool, the MCP handshake and tool calls, the HTTP/OpenAPI surface with and without a token, the Node
worker end to end, an unsigned `.cindy` package build, and the 84 + 153 check suites.

Verified end to end with a live search: browser launch, bazos scraping, all four report formats
(JSON, Markdown, CSV, XLSX) written under `state/reports/`, and the database backup created.

Verified with real results, no model answering: "Mini PC RAM" → **19 deals** (winner, 12 relevant,
7 filtered), "iPhone 13 128GB" → **20 deals**, winner *Apple Iphone 13 128GB* at 199 EUR, each with
a Markdown/JSON/CSV/XLSX report, a database backup and `ranking.mode: fallback`. Both fallback
settings were exercised (`auto` → fallback, `off` → the engine's own gate), as were the plugin
brain (53 checks), the bridge (97 with a live search), the manifest wiring (160), MCP stdio and the HTTP/OpenAPI
surface with and without a token.

An engine bug had to be fixed for that: `_execute_round` mutated the caller's dedupe set, so every
search silently discarded its own results and returned zero. One line, in
`engine/src/searcher/playwright_searcher.py` — **port it upstream**. Details in
`docs/REVERSE-ENGINEERING.md` §7.3.

Still unverified: ranking *by a model* (none answers here), price-drop alerts on real history
(`price_history` is empty), and login-gated shops.
