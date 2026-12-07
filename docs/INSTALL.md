# Install

Three parts: engine dependencies, a model (optional but strongly advised), and one of the
three agent surfaces.

## 1. Engine dependencies

The engine is Python. Use 3.11–3.13 if you can — the project declares that range, and the
machine used for this port runs 3.14, where the read paths work but the browser-heavy paths
are outside the project's stated support.

```bash
cd engine
python -m pip install -r requirements.txt
python -m playwright install chromium     # only if Chrome/Brave is not installed
cd ..
```

Verify without opening a browser:

```bash
python bridge/deal_hunter_bridge.py status
```

You want `"ok": true` and a deal count that matches `state/deals.db` (live data lives in
`state/`, outside the vendored engine, so `engine/` stays replaceable).

## 2. A model

The engine prefers a local model and falls back to cloud keys.

**Local** — start LM Studio with the server on `127.0.0.1:1234` (or Ollama on `11434`), load
a model, then edit `engine/config.yaml` (or set `llm_endpoint` in the plugin settings, which
overrides the file without touching it):

```yaml
llm:
  local:
    - type: lmstudio
      endpoint: http://127.0.0.1:1234
      model: auto
```

The copy shipped here points at `http://127.0.0.1:1234` — local, which is what the plugin should
use. It previously pointed at `http://100.88.219.120:1234`, Randall's LM Studio over Tailscale; that
works only while Randall is awake **and** listening on the tailnet interface, and when it does not
answer every judging step pays a connection timeout instead of failing in milliseconds.

**Cloud** — put a key in `engine/.env` (`MISTRAL_API_KEY`, `GEMINI_API_KEY` or
`OPENROUTER_API_KEY`). `config.yaml` references it by name, never by value.

Check what answered:

```bash
python bridge/deal_hunter_bridge.py health
```

Without any healthy provider, searches still collect listings; they just cannot rank them.

## 3a. Cindy plugin
Two ways, depending on whether Cindy's plugin-authoring tools are available in your session.

**With Forge** (the official path): ask Cindy to pack and install

```
ghost_forge_pack({ dir: '<...>/deal-hunter-connector/plugin' })
ghost_forge_install({ dir: '<...>/deal-hunter-connector/plugin' })
```

Add an icon when asked — none is set, and a placeholder must not be shipped.

**Without Forge** (what this repository ships): build the unsigned package and import it by hand.

```bash
python tools/build_package.py     # writes plugin/deal-hunter-0.1.0.cindy
```

The archive mirrors a Forge package exactly — `ghost.json` at the root, 7 files — but it is not
signed or schema-validated by Cindy's packer. Import it from Cindy's plugin page (*Plugins → Import*,
or drag the file in). If the importer refuses an unsigned local package, use the Forge path above;
the source is identical.

Known id: `deal-hunter`, command: `deals`, version `0.1.0`, `minCindyVersion 0.1.143`
(the host that was inspected).

After install, open the plugin's settings and:

- **Engine folder** — leave empty for the copy inside the plugin, or point it at your own
  checkout (must contain `src/cli/app.py`).
- **Python interpreter** — full path if `python` is not on PATH.
- **Engine config** — usually `config.yaml`.
- **Search time limit** — 1–15 minutes, default 15.

Then press **Check engine** (expect "Engine reachable") and **Check models and browser**.
Every other setting is documented in `docs/SETTINGS.md`; scheduled tasks in `docs/AUTOMATIONS.md`.

## 3b. MCP server (Codex, Claude Code)

```bash
python variants/mcp/deal_hunter_mcp.py --list
```

Register `variants/mcp/deal_hunter_mcp.py` as a stdio server. Copy-paste blocks for each host:
`docs/HOSTS.md`.

## 3d. HTTP + OpenAPI (ChatGPT Actions, n8n, Make)

```bash
set DEAL_HUNTER_TOKEN=some-long-secret
python variants/http/deal_hunter_http.py --port 8791
# then expose it over HTTPS: tailscale funnel 8791
```

Import `http://127.0.0.1:8791/openapi.json` (or the funnel URL) wherever the host accepts an
OpenAPI spec. Details and the timeout advice: `docs/HOSTS.md`.

## 3c. Skill (Claude Code, Codex)

Copy `variants/claude-skill/` into your skills directory. It documents the same 11 tools
and the bridge CLI, so it works with or without the MCP server.

## First search

```bash
python bridge/deal_hunter_bridge.py search --json '{"prompt": "Mini PC 32 GB RAM pod 500 eur", "max_sites": 2}'
```

Expect a minute or more. Ask for fewer shops on the first run: the whole point of `max_sites`
is to keep the first try short.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `{"code": "PYTHON_IMPORT_ERROR"}` | engine packages missing | `pip install -r engine/requirements.txt` |
| `{"code": "PYTHON_NOT_FOUND"}` | no `python` on PATH | set the interpreter path in settings |
| `{"code": "ENGINE_NOT_FOUND"}` | engine folder moved | point `--engine-dir` / settings at it |
| `health` shows `timeout` for lmstudio | server not running, or the endpoint is a tailnet IP that is down | start LM Studio, or fix `llm.local[0].endpoint` |
| A search runs for many minutes with no site logs | model calls stalling on connection timeouts | run `health` first; set `max_sites`; raise the time limit if it is genuinely slow |
| Empty result, `filtered_out_count` > 0 | the engine judged everything the wrong product type | more concrete prompt |
| `deals_alerts` always empty | `price_history` has no rows yet | it fills as searches record sightings |
| A search ends with 0 deals in under a minute | the engine's gates rejected everything, or the fallback is off | look at `ranking.mode` in the result: `fallback` = unjudged listings kept, `model_rejected_all` = a verdict, `off` = fallback disabled |
| A search takes many minutes | detail enrichment over many listings, or a dead model endpoint | set `detail_enrichment: off`, lower `max_sites`, check `llm_endpoint` |
| Old deals disappeared after a search | the engine prunes what a run did not see | restore from `state/backup/`; the bridge copies the database before every search |
| `UnicodeEncodeError` from the engine CLI | cp1252 console | use the bridge (it forces UTF-8) or set `PYTHONIOENCODING=utf-8` |

## Uninstall

Nothing is registered with the OS. Delete this folder, and the plugin from Cindy if you
installed it. The engine's browser profile (`engine/browser_profile/`) and database stay
inside the folder, so nothing is left behind elsewhere.
