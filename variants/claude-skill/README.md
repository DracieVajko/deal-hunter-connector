# Deal Hunter — Claude Code / Codex skill variant

This folder is the copy that goes into an agent's own skill directory when you do not use
the Cindy plugin. It describes the same 11 tools against the same bridge.

## Install

**As a skill** — copy this folder to `~/.claude/skills/deal-hunter/` (Claude Code) or to
your Codex skills directory, then point the skill at your copy of this repository. The
skill calls the bridge directly with `python`; there is no server to start.

**As MCP tools** — register `variants/mcp/deal_hunter_mcp.py` instead:

```json
{
  "mcpServers": {
    "deal-hunter": {
      "command": "python",
      "args": ["C:/Users/you/.../deal-hunter-connector/variants/mcp/deal_hunter_mcp.py"]
    }
  }
}
```

For Codex, the same server goes into `~/.codex/config.toml` under `[mcp_servers.deal-hunter]`.

## Prerequisites

```bash
pip install -r engine/requirements.txt      # in this repository
python -m playwright install chromium       # only if no Chrome/Brave is installed
```

Set `engine/config.yaml` — enabled shops, model backend, winner count. Start LM Studio or
Ollama if you want listings judged rather than just collected.

## Boundaries

The tools read and write one folder: the project's `state/` directory. `deals_search` writes reports
under `state/reports/` and copies the database to `state/backup/` first; `deals_watchlist add` writes
`state/watchlist.json`. The vendored `engine/` is code only, so it can be replaced without touching
the user's data. Nothing else on the machine is touched, and no credential is read by the skill.
