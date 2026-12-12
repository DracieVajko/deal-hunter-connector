# MCP variant

`deal_hunter_mcp.py` is a stdio MCP server over the same bridge the Cindy plugin uses.
It exists so Codex and Claude Code get the identical 12 tools without the plugin host.
`deals_configure` is deliberately absent: the plugin's settings store does not exist outside Cindy.

Design choices worth knowing:

- **Tool definitions come from `plugin/ghost.json`**, not from a second copy. Add a tool in
  the manifest and it appears here; a rename cannot drift.
- **The bridge runs in this process** (imported by path), so no shell sits in the middle and
  engine output cannot leak into the protocol: the bridge sends it to stderr.
- **No model.** The bridge runs the engine's deterministic search and returns the listings
  with their links; the MCP client (Claude, Codex, …) judges them. There is no endpoint or
  key to configure here.
- **Nothing is stateful.** Each call is a fresh engine read or a bounded search; a killed
  server leaves no children behind other than a Playwright browser the engine closed itself.

```bash
python variants/mcp/deal_hunter_mcp.py --list      # what it exposes
python variants/mcp/deal_hunter_mcp.py            # speak MCP on stdio
```

Register it:

```json
{
  "mcpServers": {
    "deal-hunter": {
      "command": "python",
      "args": ["<abs>/variants/mcp/deal_hunter_mcp.py"]
    }
  }
}
```

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.deal-hunter]
command = "python"
args = ["<abs>/variants/mcp/deal_hunter_mcp.py"]
```

### Unsloth Desktop / Unsloth Studio

Unsloth's MCP client accepts local (stdio) commands and remote HTTP servers.

1. Open the **MCP** dialog from the chat toolbar and choose **Add custom MCP**.
2. In **URL or executable** enter `python` (Windows) or `python3`, and add the
   argument `<abs>/variants/mcp/deal_hunter_mcp.py`.
3. **Test connection**, then **Add server**. Enable the server toggle and the
   **Use MCP Servers** master toggle.

Local commands are disabled while **Remote access** or **LAN access** is on in
Unsloth. In that mode run the HTTP variant (`variants/http/deal_hunter_http.py`)
bound to `127.0.0.1` and add its URL instead. See
<https://unsloth.ai/docs/basics/mcp>.
