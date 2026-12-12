# AGENTS.md — Deal Hunter connector

Read `docs/AGENTS-plugin.md` before touching `plugin/`, and `docs/REVERSE-ENGINEERING.md`
before touching `bridge/`.

Layout:

- `state/` — the live database, backups, watchlist and reports (user data, git-ignored, outside the engine so the copy stays replaceable).
- `engine/` — the Auto Deal Researcher project, copied on 2026-11-22 and changed since: the
  differences are recorded in **`engine/FORK.md`** (with upstream status). Treat it as upstream:
  fix bugs here only when you also fix them upstream, and never restructure it to suit the plugin.
- `bridge/` — one file, the only seam. All agent-facing shape lives here. "Never modified" means
  **source**: the engine tree is not edited on the connector's behalf, but behaviour is adjusted in
  memory through three documented hooks (config overlay, deterministic-mode wrappers, cache+backup
  policy). Anything else belongs upstream.
- `plugin/` — Cindy plugin source (manifest, brain, worker, settings, bundled skill, tests).
- `variants/` — stdio MCP server, HTTP + OpenAPI server, and an agent skill.
- `tools/check_bridge.py` — behavioural test for the bridge.

Run these before and after any change:

```bash
node plugin/tests/smoke.mjs                  # brain, settings, error mapping
python tools/check_types.py                  # mypy over bridge/variants/tools + engine/src
python plugin/tests/check_manifest.py        # manifest <-> brain <-> bridge
node --check plugin/main.js && node --check plugin/node/worker.cjs && node --check plugin/settings.js
python -m compileall -q bridge variants tools plugin/tests
```

All four pass right now. If a change breaks one, the change is wrong: they encode wiring and
contracts, not style.

A live search is opt-in because it opens a real browser (no model is involved):

```bash
python tools/check_bridge.py --with-search
```

The package artifact is built, not signed. The bridge and the engine are copied into
`plugin/` first: a package is a zip of that folder alone, so anything the worker runs has to
be inside it, and both copies are committed so a checkout packages without extra steps.

```bash
python tools/sync_payload.py                 # plugin/bridge + plugin/engine
python tools/sync_payload.py --check         # fail if the copies are stale
python tools/build_package.py                # plugin/deal-hunter-<version>.cindy
```

## Supporting the original program

The standalone app at `D:\AI\Projekty\DealHunter` (package `auto-deal-searcher`, the
`auto-deal-researcher` repo) is the user's working copy and the source of truth for the engine. It
has no dependency on this connector and is developed on its own. `engine/` here is a **fork**, not a
snapshot: pinned at 2026-11-22 and since changed in place, with every difference listed in
`engine/FORK.md`. Upstream has moved on since (an in-app updater, other refactors), so do not assume
the two trees are interchangeable. When the two drift:

- a bug fixed upstream should be re-copied here, not re-implemented;
- an agent-facing need should be solved in `bridge/`, never by editing `engine/src`.

`engine/browser_profile/` was deliberately not copied: saved logins are machine-bound.

## Honesty rules for this repository

- Do not claim a search works until one has produced real listings on this machine. That has
  happened under the deterministic path, and `README.md` records what was measured and when.
- The connector never calls a model. Do not add one back to the bridge, the manifest or the
  settings page: the calling agent judges the listings, and a model setting here would only
  duplicate a decision that is not this plugin's to make.
- Do not describe the engine's capabilities from its README alone. `docs/REVERSE-ENGINEERING.md`
  separates what was verified by running it from what was read.
- Keep the "not verified" lists current. They are the reason the next person trusts the rest.

## Conventions that are not enforced by tests

**Comment language.** Code comments, docstrings and commit messages are English. User-facing
strings — sample prompts, CLI help examples, report wording — stay in the user's language. A
Slovak sample inside an English docstring is fine; a Slovak explanation of English code is not,
because the next reader may not share the language.

**Error handling policy.** Broad `except Exception` is allowed at exactly one kind of place: a
scraping edge where one broken shop must not abort a run (they carry `noqa: BLE001`). Everything
that returns a code to a caller uses the typed codes at the seam (`BridgeError` in the bridge,
`SEARCH_FAILED`/`MISSING_PROMPT`/… on the wire). Do not add a broad catch outside a scraping edge.
