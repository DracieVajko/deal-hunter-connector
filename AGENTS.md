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
  memory through three documented hooks (config overlay, ranking/fallback wrappers, cache+backup
  policy). Anything else belongs upstream.
- `plugin/` — Cindy plugin source (manifest, brain, worker, settings, bundled skill, tests).
- `variants/` — stdio MCP server, HTTP + OpenAPI server, and an agent skill.
- `tools/check_bridge.py` — behavioural test for the bridge.

Run these before and after any change:

```bash
node plugin/tests/smoke.mjs                  # 53 checks: brain, settings, error mapping
python tools/check_types.py                  # mypy over bridge/variants/tools + engine/src
python plugin/tests/check_manifest.py        # 154 checks, manifest <-> brain <-> bridge
node --check plugin/main.js && node --check plugin/node/worker.cjs && node --check plugin/settings.js
python -m compileall -q bridge variants tools plugin/tests
python tools/check_fork_parity.py            # drift against ../engine/engine
```

All four pass right now. If a change breaks one, the change is wrong: they encode wiring and
contracts, not style.

## Mirror rule: one engine, two trees

The connector and the standalone engine (`../engine/`) ship separately and each keeps its
own files, but `engine/` here is a copy of that tree and `engine/FORK.md` records every
difference. The rule is symmetric:

- Make a change to shared engine code (`src/`, `tests/`, `requirements.txt`, …) in **both**
trees in the same session, or record it in `FORK.md` with a status.
- Never fix a bug in one tree and leave the other silently broken, and never restructure one
tree to suit the other.
- `python tools/check_fork_parity.py` lists every file that differs or exists on one side
only. Anything it reports as undocumented drift must be mirrored or written into `FORK.md`.

A live search is opt-in because it needs a browser and a model:

```bash
python tools/check_bridge.py --with-search
```

The package artifact is built, not signed:

```bash
python tools/build_package.py                # plugin/deal-hunter-<version>.cindy
```

## Supporting the original program

The original folder (`../PersonalAIDealSearcher`) is the user's working copy and the source of
truth for the engine. This repository holds a copy. When the two drift:

- a bug fixed upstream should be re-copied here, not re-implemented;
- an agent-facing need should be solved in `bridge/`, never by editing `engine/src`.

`engine/browser_profile/` was deliberately not copied: saved logins are machine-bound.

## Honesty rules for this repository

- Do not claim a search works until one has produced a ranked report on this machine.
  Today that has not happened — no model backend was reachable — and `README.md` says so.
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
