# Settings reference

Everything the plugin can be told, where it lives, and what it actually does. Two stores,
deliberately:

| Store | What goes there | Written by |
|---|---|---|
| Cindy `/kv` (this plugin's keys) | paths, search defaults, browser choice, shop selection, log level | the settings page, or the agent through `deals_configure` |
| `engine/config.yaml` | the engine's own defaults: full shop list, budgets, and the model chain its own CLI may use | you, in an editor. **The plugin never writes it and never calls a model.** |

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
| `country` | `search.user_country` | `SK`, `CZ`, `DE`, `EU`. Decides which shops are local and how shipping is folded into the price. |
| `winners` | `search.winners_count` | How many top picks a report highlights. Not a cut-off — every listing that passes the filters is still in the report. |
| `max_sites` | `search.max_sites` | Cap on shops opened per search. `0`/empty means no cap. The single best knob for a slow first run. |
| `pages_per_site` | `search.pages_per_site` | Result pages read per shop. 1 is fastest; 3 is the engine default. |
| `max_rounds` | `search.max_rounds` | Refinement rounds. **1 is the sane default**: each extra round re-scrapes and cannot add model judgement, because none is called. |
| `domain` | `output.domain` | Force a product domain (`computer`, `phone`, `bike`, `car`, `furniture`, `generic`). Empty auto-detects. |
| `condition_default` | `search.default_filters.condition` | Default condition when a request does not state one. |
| `detail_enrichment` | `ADS_BAZOS_DETAILS` | `on` reads every listing's detail page (richer specs, much slower); `off` keeps title and card price only. |
| `shops_enable` | `search.websites[].enabled` | Shop ids to switch on for plugin calls. |
| `shops_disable` | `search.websites[].enabled` | Shop ids to switch off for plugin calls. |

## No model

There is no model setting, and nothing here reads `engine/config.yaml`'s `llm` block. A search runs
the engine's deterministic path: the query and filters come from keyword extraction, the judge sees
no model answer, ranking is by price, and the report uses heuristic scoring. The chat that called
the tool judges the listings itself; that is the point of the plugin.

That path is also the fastest and the safest: nothing is invented, nothing leaves the machine, and
no step waits for a connection that will not come. A bazos search that took minutes while every
configured provider timed out finished in **21 seconds** on this machine with model calls
intercepted, and returned 20 real listings. (That measurement was made while the old `llm_mode`
switch still existed; the shipped path is the same interception, now with no switch.)

The engine's own CLI still honours its model chain. If you run `python -m src.cli` from `engine/`
directly, that is its business, not the plugin's.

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

The engine has deterministic gates before the report: a form-factor guard that drops listings it
reads as the wrong product type, plus budget, accessory and component rules. If everything is
rejected, the search legitimately ends at zero. There is no model gate to blame.

`deals_search` still returns `candidates`: every listing the run saw, with the reason each one was
dropped. So even an empty `deals` list is an answer with links to open. `ranking.mode` reports
`deterministic`, and the note says no model was called.

## Diagnostics the page offers

- **Check engine** → `deals_status`: paths, effective search defaults, browser, database counts,
  and which overrides are in effect.
- **Check browser** → `deals_health`: whether the engine answers, which browsers are installed, and
  whether one is selected. No model is probed.
- **Load shops** → `deals_sites` + the enabled list, rendered as checkboxes.

## Agent-side control

The agent can change the same keys with `deals_configure`:

```
deals_configure { "country": "CZ", "max_rounds": 1, "shops_disable": ["nay"] }
deals_configure { "reset": true, "browser_id": "", "max_sites": "" }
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
