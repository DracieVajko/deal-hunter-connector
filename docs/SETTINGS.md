# Settings reference

Everything the plugin can be told, where it lives, and what it actually does. Two stores,
deliberately:

| Store | What goes there | Written by |
|---|---|---|
| Cindy `/kv` (this plugin's keys) | paths, search defaults, model endpoint, browser choice, shop selection, log level | the settings page, or the agent through `deals_configure` |
| `engine/config.yaml` | the engine's own defaults: full shop list, model chain, budgets | you, in an editor. **The plugin never writes it.** |

The plugin's values are applied **in memory** on top of `config.yaml` for each call. That is why
"override, never rewrite" is printed in the settings page and in `deals_status`: nothing the agent
does can corrupt your engine config, and clearing a setting falls straight back to the file.

## Paths and runtime

| Key | Default | What it does |
|---|---|---|
| `engine_dir` | empty → the `engine/` inside the plugin | Folder with `src/cli/app.py`. Point it at another checkout to share one database between the plugin and the engine's own CLI. |
| `python_exe` | empty → `python` (Windows) / `python3` | Interpreter that runs the engine. Set a full path when Python is not on PATH; the error code `PYTHON_NOT_FOUND` means this one. |
| `config_file` | empty → `config.yaml` | Config file relative to the engine folder. Read only. |
| `log_level` | `INFO` | `WARNING`, `INFO`, `DEBUG`. INFO is what makes a long search visibly alive (the worker turns log lines into progress). |
| `search_timeout_minutes` | `15` | Hard ceiling for one search. Cindy caps a Node call at 15 minutes, so this cannot usefully go higher. |

## Search defaults

| Key | Engine field | Notes |
|---|---|---|
| `country` | `search.user_country` | `SK`, `CZ`, `DE`, `EU`. Decides which shops are local and how shipping is judged. |
| `winners` | `search.winners_count` | How many top picks a report highlights. Not a cut-off — every judged deal is still listed. |
| `max_sites` | `search.max_sites` | Cap on shops opened per search. `0`/empty means no cap. The single best knob for a slow first run. |
| `pages_per_site` | `search.pages_per_site` | Result pages read per shop. 1 is fastest; 3 is the engine default. |
| `max_rounds` | `search.max_rounds` | Refinement rounds. **1 is strongly advised without a fast local model**: each round re-scrapes and re-asks. |
| `domain` | `output.domain` | Force a product domain (`computer`, `phone`, `bike`, `car`, `furniture`, `generic`). Empty auto-detects. |
| `condition_default` | `search.default_filters.condition` | Default condition when a request does not state one. |
| `detail_enrichment` | `ADS_BAZOS_DETAILS` | `on` reads every listing's detail page (richer specs, much slower); `off` keeps title and card price only. |
| `ranking_fallback` | bridge only | `auto` (default): when **no model answers**, keep the scraped listings sorted by price instead of returning zero. `off`: the engine's own gate decides. `always`: keep them even with a model. |
| `shops_enable` | `search.websites[].enabled` | Shop ids to switch on for plugin calls. |
| `shops_disable` | `search.websites[].enabled` | Shop ids to switch off for plugin calls. |

## Model

| Key | Engine field | Notes |
|---|---|---|
| `llm_mode` | used as `run_search(llm_mode=…)` | `auto` (local first, then cloud), `local`, `cloud`, or **`none`**. |

**`llm_mode: none` is the mode to use unattended.** Every model call is intercepted and returns an
empty string, which is an answer the engine already knows how to handle: the query comes from
deterministic keyword extraction, the judge keeps batches it cannot read, ranking falls back to
price, and the report uses heuristic scoring. Nothing is invented, nothing leaves the machine, and
no step waits for a connection that will not come — a bazos search that took minutes while every
provider timed out finished in **21 seconds** in this mode, with 20 real listings and the same
winner. Use it for automations, for ChatGPT Actions (where a 60-second webhook timeout is normal),
and whenever a wrong-but-confident sentence would be worse than a plain list.
| `llm_endpoint` | `llm.local[0].endpoint` | LM Studio `http://127.0.0.1:1234`, Ollama `http://127.0.0.1:11434`. A dead endpoint costs a connection timeout **per judging call**; with `127.0.0.1` it fails in milliseconds instead of minutes. |
| `llm_model` | `llm.local[0].model` | Model id. Empty keeps the engine's choice. |

Cloud keys are **not** plugin settings: they live in `engine/.env` (`MISTRAL_API_KEY`,
`GEMINI_API_KEY`, `OPENROUTER_API_KEY`) and the settings page only reports whether one is set.

## Browser

| Key | Engine field | Notes |
|---|---|---|
| `browser_id` | `browser.browser_id` | `chrome`, `brave`, `msedge`, `opera`, `vivaldi`, `chromium`, `firefox`. Empty auto-detects. |
| `browser_headless` | `browser.headless` | `default` (engine value), `headless`, `visible`. **Visible is how you sign in** to eBay / Facebook Marketplace once; the profile is kept under `engine/browser_profile/`. |
| `cdp_endpoint` | `browser.cdp_endpoint` | Attach to a browser you started with `--remote-debugging-port`. When nothing listens, the engine falls back to its own profile — that is expected, not an error. |

## Shops

The settings page loads the catalogue through `deals_sites` and shows a checkbox per configured
shop with its status (`working`, `blocked`, `needs_login`, `planned`). Unchecking writes the id to
`shops_disable`; checking writes it to `shops_enable`. The engine's `config.yaml` is untouched, so
its own CLI keeps its own behaviour.

## Defaults for unattended runs

These exist so an automation prompt does not have to repeat numbers every time. Each one is only a
fallback: an explicit argument in a tool call always wins.

| Key | Used by | Default |
|---|---|---|
| `alerts_days` | `deals_alerts` | 7 |
| `alerts_threshold_pct` | `deals_alerts` (fractional allowed, e.g. `7.5`) | 5 |
| `watchlist_alert_pct` | `deals_watchlist add` | 5 |
| `search_limit` | `deals_search` reply length (the report keeps everything) | 15 |

## Price tracking: why alerts were always zero

The engine only writes a `price_history` row when `save_deal` is given a run id, and its own search
pipeline never passes one. So searches found listings, stored them, and left the history empty —
every price alert was structurally zero, no matter what the market did.

The bridge now fixes that on both sides:

- **every search records a sighting** for each listing in its report (`price_sightings_recorded` in
  the result), so history grows by itself from now on;
- **`deals_prices { action: "backfill" }`** writes one baseline sighting per stored listing that has
  none, using the price already in the database. It invents nothing and is safe to repeat.

Two honest consequences:

- A drop needs **two** sightings of the same listing on different days. A single baseline can only
  prove "we know today's price", which is why `deals_alerts` withholds `new_lows` that have only one
  observation and reports them as `new_lows_withheld_no_history` instead of pretending they are
  market events.
- `deals_status` reports `price_history`, `price_tracking_ready` and a note, so an agent can say
  "no data" instead of "nothing changed".

## Freshness and the cache

`deals_search` clears the engine's scraped-page cache before it runs (`fresh`, default true). The
engine caches pages for an hour — **including runs that scraped nothing** — so without this a
"search now" can replay an empty result without opening a browser at all. `fresh: false` opts back
into the cache for repeated batch runs; `deals_cache` inspects and clears it by hand.

## When nothing survives

The engine has two gates before the report: a form-factor guard that drops listings judged the wrong
product type, and a model judge. If both reject everything, the search ends at zero — correct when a
model made the call, useless when no model is answering at all.

With `ranking_fallback: auto` (default) the bridge first probes the providers with 3–5 s timeouts.
If none answers it:

1. bypasses the form-factor guard for this run,
2. keeps every scraped listing past the judge, marking it `unranked` with the reason,
3. sorts by price instead of relevance.

The report then contains those listings, and `deals_status`-style honesty comes from the tool result:
`ranking.mode` is `fallback` and `ranking.note` says they are unjudged market noise. A run where a
model did answer keeps the engine's behaviour exactly, including `model_rejected_all`, which is a
verdict rather than a failure.

## Diagnostics the page offers

- **Check engine** → `deals_status`: paths, effective search defaults, model endpoints, browser,
  database counts, and which overrides are in effect.
- **Check models and browser** → `deals_health`: probes every provider with its own timeout and
  reports `ok` / `timeout` / `no-key`, plus which browsers are installed.
- **Load shops** → `deals_sites` + the enabled list, rendered as checkboxes.

## Agent-side control

The agent can change the same keys with `deals_configure`:

```
deals_configure { "country": "CZ", "max_rounds": 1, "shops_disable": ["nay"] }
deals_configure { "reset": true, "llm_endpoint": "", "max_sites": "" }
```

Unknown keys are refused with `UNKNOWN_SETTING` and the list of valid ones; a wrong value type is
refused with `BAD_SETTING`. Nothing is guessed, and `deals_status` shows what actually took effect.

## Data safety

- Every search copies `state/deals.db` to `state/backup/deals-<stamp>.db` first, keeping
  the newest five. The engine prunes deals it did not see, so a run that finds nothing can delete
  history — this happened once during development (210 → 192 rows) before the guard existed.
- `deals_cache { action: "clear" }` empties the scraped-page cache (`~/.cache/autodeal/search`).
  An empty result from an interrupted earlier run can be served from it.
- Reports are pruned by the engine itself (`output.keep_runs`, default 5 per search type).

## Signing in to shops

Two routes, both supported by `deals_login`:

| Route | How | What it uses |
|---|---|---|
| Engine profile (default) | `deals_login {action: "open", site: "ebay"}` opens a visible browser; sign in, wait, cookies are stored in `state/sessions/<site>.json` and reused by every later search | the engine's own profile under `engine/browser_profile/` |
| Your own browser (CDP) | start Chrome/Brave with `--remote-debugging-port=9222`, keep `cdp_endpoint: http://127.0.0.1:9222` in settings, then every search attaches to that browser | the profile you already use, with all your logins |

`deals_login {action: "status"}` reports which shops need a login, which already have cookies, and
whether a CDP browser is answering — `cdp_reachable: true` means "your logins are already usable".
`deals_login {action: "forget", site: "ebay"}` deletes a saved session.

## Checking a watched listing

`deals_watchlist {action: "check"}` re-reads the live price of every watched listing (or one `url`)
in the engine's own browser, writes the price into `state/watchlist.json`, records a price sighting
so the alert history grows, and reports three groups: everything checked, the listings that reached
their target (`below_target`), and the ones that are gone (`gone`, when the page 404s). The check is
the only thing besides `add` that writes to the watchlist.
