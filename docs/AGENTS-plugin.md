# AGENTS.md — Deal Hunter (Cindy plugin)

Maintainer notes live here, outside `plugin/`, so they never ship inside the package the
marketplace installs.

## What kind of plugin this is

One of the few that **must** run native code: the engine is Python with Playwright. (Its own
CLI also carries a model chain, which this connector never uses.) So the plugin declares a Node
worker (`node/worker.cjs`) whose only job is to spawn `bridge/deal_hunter_bridge.py` and relay
one JSON line. The browser sandbox never talks to the engine directly.

```
main.js --cindy.node.request--> worker.cjs --spawn--> python -> engine
```

Consequences you cannot design away:

- The worker runs with the local account's full permissions and starts child processes.
  Cindy discloses that as a high-risk capability, and the plugin must not pretend otherwise.
- `python` must exist. There is no bundling story for a Python interpreter: the settings page
  takes an explicit path, and `PYTHON_NOT_FOUND` says what to do.
- The engine's dependencies are not shipped either. `PYTHON_IMPORT_ERROR` names the missing
  module instead of guessing.

## Run the tests first, before and after any change

```
node --check main.js && node --check node/worker.cjs && node --check settings.js
node tests/smoke.mjs                  # main.js evaluated with stubbed cindy/fetch
python tests/check_manifest.py        # manifest <-> brain <-> bridge, from plugin/ or the repo root
python ../tools/check_types.py        # mypy: connector pools + engine/src
python ../tools/check_bridge.py       # behavioural checks, no browser needed
python ../tools/build_package.py      # the .cindy artifact
```

`smoke.mjs` is the only test that executes `main.js`: it runs it in a `vm` context with a fake
`cindy`, a fake `/kv` and a scripted worker, then asserts the tool envelope, the override mapping,
the search time budget, error-code hints and every `deals_configure` path (unknown key, bad enum,
list normalisation, reset). It caught two real defects: unvalidated `detail_enrichment` values,
and empty strings being stripped before `deals_configure` could read them as "remove this key".
It also pins the one negative that matters now: a `deals_configure` call naming a model key is
refused, so nobody can reintroduce a model setting through the back door.

They encode: every manifest tool exists in the brain, every brain call exists in the bridge, every
bridge tool is reachable from the manifest, plugin-local tools are excluded from the MCP/HTTP
variants on purpose, the bridge's overlay keys equal `OVERRIDE_KEYS` in main.js and every one of
them is exposed by `deals_configure`, every recommendation names the tools it expects, every error
hint belongs to a code something raises, and the bundled skill's frontmatter is byte-identical to
`skill.items[0]`.

## Hard invariants

1. **stdout carries protocol only.** `main.js` uses `cindy.node.request`; the worker prints
   JSON-RPC lines; the bridge prints exactly one JSON object. Engine chatter goes to stderr,
   and the worker forwards it as rate-limited `progress` notifications — which is also what
   keeps a long search from looking dead to the host's silence window.
2. **One tool, one bridge verb.** The plugin names tools `deals_<verb>`; the MCP variant and
   the worker derive the bridge verb by stripping the prefix. That rule is the reason a new
   tool is a three-line change and a rename cannot silently break a caller.
3. **The manifest is a contract, not config.** Tool names, parameter schemas and the skill
   frontmatter are validated by `check_manifest.py` and by Cindy's packer. Do not add a
   placeholder icon; this plugin has none.
4. **Nothing is written outside the engine folder.** `deals_search` writes reports under
   `state/reports/` and a database copy under `state/backup/`; `deals_watchlist add` writes
   `state/watchlist.json`. The settings page and `deals_configure` only write `/kv` keys they
   own, and both re-read the document first because `/kv` is a whole-document PUT.
5. **config.yaml is never rewritten.** Plugin settings are applied in memory (`apply_overlay`), and
   for a search through a wrapper around the engine's own `_load_config`. `check_bridge.py` asserts
   that an override run leaves the file byte-identical. This is the only monkeypatch in the bridge
   and it must stay that way: it exists because `run_search` reloads config itself.
6. **No credentials.** The engine reads its own `.env`; the worker never receives a secret and
   the plugin declares no vault key. If that ever changes, it goes through `node.secretBindings`
   and the docs must say so in the same commit.
7. **A zero must be explainable, never silent.** The engine's own gates can empty a run: the
   form-factor guard and the deterministic prefilter run before any report. `runtime_patches`
   wraps them plus `_enrich_price_quotes` (observation) and `rank_results` (price order), and it
   always runs deterministic: `LLMClient._chat` is intercepted, so no provider is ever contacted.
   Every listing the run saw still comes back in `candidates` with the reason it was dropped, so
   an empty `deals` list is an answer with links. Also keep `fresh` default-true: the engine
   caches empty scrapes for an hour.
8. **Time budgets are deliberate.** `BUDGET.search` uses a 120 s silence window and a ceiling
   the user sets (1–15 min, default 15). The host caps a Node call at 15 minutes, so do not
   "fix" a slow search by raising it past that — narrow the search instead.
9. **Docs describe what the code does.** `README.md` and this file are checked for the
   requirements step; the "not verified" list is not decoration. If a search is verified on
   this machine, update `README.md`, `docs/REVERSE-ENGINEERING.md` §9 and `AGENTS.md` together.

## Deterministic is the only path

`runtime_patches` wraps `LLMClient._chat` so every model call returns an empty string, which every
caller already handles: keyword query extraction, judge keeps unreadable batches, price ranking,
heuristic report. The bridge installs that unconditionally — there is no `llm_mode` switch any more,
and the plugin, the MCP server and the HTTP variant all call the same bridge. Judging the listings
is the calling agent's job, and it already has a model.

It is also the fastest path: measured at 17–21 s for one shop with zero model calls, versus minutes
when providers are configured but unreachable. Do not "optimise" it by short-circuiting the
pipeline; the point is that the engine runs its own deterministic path.

The user-facing consequence, which the docs and the skill must keep saying: there is no endpoint, no
key and no model setting to add. A package only gets the scraper.

Two defects this mode surfaced, both fixed: `coerceSetting` floored every numeric setting (so a 7.5 %
alert threshold became 7 %), and the worker crashed with `EPIPE` when the host closed stdout mid-run.

## The one engine change

`engine/src/searcher/playwright_searcher.py` no longer calls `seen_urls.update(seen)` at the end of
`_execute_round`. That line mutated the caller's dedupe set, so `search()` skipped every listing the
round had just found and every search returned zero deals — the reason the first five live runs here
produced empty reports even before the model was involved. **This must be ported to the upstream
repository**; do not "fix" it in the bridge instead, or the copy and upstream drift.

## Known gaps

- No `.cindy` package is committed: `ghost_forge_pack` was not available in the session that
  built this. Packing and installing must happen in a Cindy session with plugin authoring on.
- No panel and no chat card, therefore no `agent.schedule` / `badge` either: Cindy only lets a
  plugin open a prefilled automation form when all three exist. Automations still work (an
  automation is an agent task that calls the tools); see `docs/AUTOMATIONS.md`.
- The package in `plugin/` is built by `tools/build_package.py`, unsigned. `ghost_forge_pack` is
  still the real path for an installed/published plugin.
- A model-ranked search does not exist here and must not: judging is the calling agent's job.
  Searches have been verified end to end with real listings under this same no-model
  interception (see `README.md`), but not re-measured since the `llm_mode` switch was removed.
