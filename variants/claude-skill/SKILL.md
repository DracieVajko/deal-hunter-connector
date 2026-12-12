---
name: deal-hunter
description: Find, compare and track marketplace listings in Slovakia, Czechia, Germany and the Netherlands through the Deal Hunter engine: search, stored history, price drops, watchlist targets and reports.
metadata:
  short-description: Search marketplaces for real deals
---

# Deal Hunter

A real browser visits real shops (Alza, Bazos, Nay, Amazon.de, NKON, Ecoprodukt, eBay
and more), pulls live listings, normalises prices to EUR including shipping, and hands each
one back with its link. Nothing here is a catalogue of fake products: a result is a listing
that existed when the search ran, with a URL you can open.

The engine has no model and needs none. **You are the judge**: read the listings a search
returns, drop what is not the product the user asked for, and rank what remains by value.
Never tell the user to start a model or add a key; there is nothing to start.

## Which tool, in what order

1. **`deals_status`** — engine path, enabled shops, stored deals, browsers. Instant, no
   network. Call it first when anything looks wrong, and when the user asks what you can see.
2. **`deals_health`** — whether the engine answers and a browser is installed. Also instant,
   and the honest answer to "why is searching slow or silent".
3. **`deals_history`** — deals already stored from earlier searches. It is free and
   instant, so try it before running a new search, especially for "what did we find" or
   "anything cheap right now".
4. **`deals_sites`** — the catalogue with enabled state and profile readiness. Use it to
   answer "where can you look" and to pick ids for the `sites` argument.
5. **`deals_search`** — the real search. Slow: a browser and several pages per shop. The
   engine does not judge; it returns `deals` and `candidates` and you judge them yourself.
   One or two minutes is normal.
6. **`deals_reports`** — the written Markdown comparison from a search, when the user
   wants the whole report rather than the few deals in the reply.
7. **`deals_deal`** / **`deals_alerts`** / **`deals_watchlist`** — follow-up work on what
   is already stored: one listing's price story, price drops and new lows, targets.

## Running a search well

- **Judge the result, do not relay it.** `deals` is what survived the engine's deterministic
  filters; `candidates` is everything the run saw. Read the titles yourself: drop a laptop
  when the user asked for a mini PC, drop an accessory or a spare part, drop an implausibly
  cheap listing. Then rank the rest by value for the user's stated budget and needs.
- **Use the user's own words** in `prompt`, in their language. "Mini PC 32 GB RAM pod 500
  eur" extracts better filters than "mini personal computer with thirty-two gigabytes".
- **Leave filters out when the prompt already contains them.** Duplicating a price limit
  in both places is how you get an empty result.
- **Narrow before you widen.** If the user names a shop, pass `sites`. If a search comes
  back empty and `deals_status` showed several shops, retry with `max_sites` or a wider
  price range, not with a different prompt.
- **Report honestly what came back.** The engine's filters drop some listings for budget,
  accessories or the wrong form factor; `filtered_out_count` and each candidate's `reason`
  say how many and why. Do not present a two-item result as if it were a full market survey.
- **Always give the link.** Every listing you mention, kept or not, carries its url from
  `deals[].url` or `candidates[].url` in the same row, paragraph or bullet. `candidates`
  holds every listing the search saw with `status` and the reason it was dropped, and the
  same table is written to `candidates_md_path`. A price list without links is not an
  answer: the user cannot open, compare or buy anything from it. This holds when every
  listing was rejected, when the report is empty, and when you only quote one item.
- **Never invent prices, sellers or URLs.** Every field you quote must come from the tool
  result.

## When a search fails

| Symptom | What it means | What to do |
|---|---|---|
| `deals_health` says `browser_ready: false` | no browser the engine can drive | ask the user to install Chrome, Brave or Edge, or set a DevTools endpoint; do not search until one exists |
| `ENGINE_NOT_FOUND` | the engine folder moved | point the user at the plugin's settings page: engine folder |
| `PYTHON_NOT_FOUND` / `PYTHON_IMPORT_ERROR` | wrong interpreter, or `pip install -r engine/requirements.txt` never ran | say which one the error names; do not guess a path |
| `TIMEOUT` or a very long run | six shops on a slow connection | retry with `sites` or `max_sites` set, or raise the search time limit in settings |
| empty result with `filtered_out_count` > 0 | everything found was the wrong product type | retry with a narrower, more concrete prompt |

## Boundaries worth stating to the user

- Markets are SK, CZ, DE and NL. Elsewhere the engine has no adapters.
- Shops that need a login (eBay, Facebook Marketplace) need a one-time sign-in in the
  engine's own browser profile; a fresh install starts signed out.
- Price alerts and drops only know what earlier runs recorded. An empty `deals_alerts`
  usually means "no data yet", not "no price moves".
- `deals_watchlist add/remove` is the only lasting change this plugin makes. Ask before
  writing to it, and only with a URL the user actually gave you.

<!-- host-specific -->

## Running this outside Cindy

The workflow above is identical to the Cindy plugin's; only the way the tools are reached differs:

| Surface | How to call |
|---|---|
| MCP (Claude Code, Codex, Cursor, Gemini CLI) | register `variants/mcp/deal_hunter_mcp.py` as a stdio server; tools appear as `deals_*` |
| Shell / skill | `python bridge/deal_hunter_bridge.py <tool> --json '{"..."}'` |
| HTTP (ChatGPT Actions, n8n) | `python variants/http/deal_hunter_http.py`, then `POST /tools/<tool>` |

Outside Cindy there is no plugin settings store, so preferences are passed per call
(`{"max_sites": 2}`) or with `--overrides '{"max_rounds": 1}'`. There is no model argument
to pass: every surface runs the deterministic path.
