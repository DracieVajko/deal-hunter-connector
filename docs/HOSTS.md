# Hosts: ChatGPT, Claude, Claude Code, Codex, and the rest

One engine, four transports. Pick the row that matches the app you are in.

| Transport | Works in | Auth | Notes |
|---|---|---|---|
| **Cindy plugin** (`plugin/`) | Cindy | none (local) | Bundled engine, settings page, recommendations. The full experience. |
| **stdio MCP** (`variants/mcp/deal_hunter_mcp.py`) | Claude Desktop, Claude Code, Codex, Cursor, Windsurf, Zed, Continue, Gemini CLI, Open WebUI, LibreChat | none (local process) | 12 tools, no server to babysit. |
| **HTTP + OpenAPI** (`variants/http/deal_hunter_http.py`) | ChatGPT (custom GPT Actions), n8n, Make, Zapier, any framework that takes an OpenAPI spec | bearer token | Needs a tunnel to be reachable from the internet. |
| **Skill** (`variants/claude-skill/`) | Claude Code, Codex, any agent with a skills folder | none | No server at all: the agent runs the bridge CLI. |

## The two honest constraints

1. **This runs native code.** Python + Playwright + the engine's own browser profile, on the
   computer where the plugin/engine lives. Nothing here is a cloud service, so "make it work on my
   phone" means "call the computer that has it".
2. **A search is slow.** 30 s to several minutes. ChatGPT Actions and most webhooks give up around
   30–60 s, so over HTTP cap it (`max_sites: 1`, `pages_per_site: 1`), or use `deals_history` /
   `deals_alerts` / `deals_reports`, which answer in milliseconds. There is no model argument to
   pass: every surface runs the deterministic path.

## Claude Desktop / Claude Code (MCP)

`claude_desktop_config.json` (Claude Desktop) or `.mcp.json` in a project (Claude Code):

```json
{
  "mcpServers": {
    "deal-hunter": {
      "command": "python",
      "args": ["C:/Users/DracieVajko/Downloads/PC_Commands/AI/plugins/deal-hunter-connector/variants/mcp/deal_hunter_mcp.py"]
    }
  }
}
```

On this machine the same server works for Claude Code's CLI:

```bash
claude mcp add deal-hunter -- python "C:/.../variants/mcp/deal_hunter_mcp.py"
```

The list of tools is read from `plugin/ghost.json`, so it is always the same 12 as the MCP/HTTP variants (Cindy adds `deals_configure`)
(`deals_configure` is Cindy-only: outside Cindy there is no plugin settings store — use
`--overrides` or `DEAL_HUNTER_OVERRIDES`).

## Codex (MCP)

`~/.codex/config.toml`:

```toml
[mcp_servers.deal-hunter]
command = "python"
args = ["C:/Users/DracieVajko/Downloads/PC_Commands/AI/plugins/deal-hunter-connector/variants/mcp/deal_hunter_mcp.py"]
```

Then `codex mcp list` should show it. Ask: *"use the deal-hunter tool deals_history to tell me what
was found last week"*.

## ChatGPT (custom GPT Actions)

ChatGPT cannot spawn a local process, so expose the HTTP variant through a tunnel you control
(Cloudflare Tunnel, ngrok, Tailscale Funnel — the free Tailscale Funnel is the least fuss on this
machine):

```bash
# terminal 1 — the server, token-protected, local only
set DEAL_HUNTER_TOKEN=some-long-secret
python variants/http/deal_hunter_http.py --port 8791

# terminal 2 — a public HTTPS URL that proxies to it
tailscale funnel 8791
```

In ChatGPT: *Create a GPT → Configure → Actions → Import from URL* →
`https://<your-host>/openapi.json`, authentication **API key → Bearer**, paste the token. Every tool
becomes an action; `deals_search` is the one that can time out, so say in the GPT instructions:
"when searching, always pass max_sites 1 and pages_per_site 1".

If your ChatGPT workspace has **connectors/MCP** enabled instead, point it at the same HTTP host
once an MCP-over-HTTP endpoint exists — today this variant speaks plain HTTP + OpenAPI, not MCP
streaming, and the docs say so on purpose.

## Gemini CLI / Gemini apps

Gemini CLI uses the same stdio MCP format as Claude Code:

```json
{
  "mcpServers": {
    "deal-hunter": { "command": "python", "args": ["<abs>/variants/mcp/deal_hunter_mcp.py"] }
  }
}
```

Gemini *web* apps behave like ChatGPT: HTTP + OpenAPI through a tunnel.

## Cursor, Windsurf, Zed, Continue, Open WebUI, LibreChat

All of them accept a stdio MCP server. The block is the same as Claude Desktop's; only the file
name changes (`~/.cursor/mcp.json`, `~/.codeium/windsurf/mcp_config.json`, Zed's `settings.json`
under `context_servers`, Continue's `config.json` under `mcpServers`).

## n8n / Make / Zapier / custom scripts

Use the HTTP variant. Every tool is `POST /tools/<name>` with a JSON body:

```bash
curl -X POST http://127.0.0.1:8791/tools/deals_history \
  -H "Authorization: Bearer $DEAL_HUNTER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"since_days": 7, "limit": 5}'
```

Per-call overrides without touching settings: header
`X-Deal-Hunter-Overrides: {"max_sites":1,"max_rounds":1}`.

## "Hermes" and other agent frameworks

If it takes MCP → stdio server above. If it takes OpenAPI / function definitions → import
`http://127.0.0.1:8791/openapi.json`. If it only takes a shell → the bridge is a normal CLI:

```bash
python bridge/deal_hunter_bridge.py deals_history --since-days 7
```

Whatever the host, the JSON shape is identical (`{"ok": true, "tool": ..., "data": {...}}`), because
all four transports call the same bridge.

## What each host loses compared to Cindy

| Capability | Cindy | MCP | HTTP/OpenAPI | Skill |
|---|---|---|---|---|
| Search, history, alerts, watchlist, reports | ✅ | ✅ | ✅ | ✅ |
| Settings page / persistent plugin settings | ✅ | ❌ (`--overrides`) | ❌ (header) | ❌ |
| Home-screen suggested tasks (recommendations) | ✅ | ❌ | ❌ | ❌ |
| Automations that call the tools | ✅ | per host | via the host's scheduler | via the host's scheduler |
| Automatic time ceiling + progress | ✅ | host-dependent | no (webhook timeout) | no |
