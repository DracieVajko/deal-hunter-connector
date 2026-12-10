# tools/

Scripts that check or package this repository. They are not part of the plugin package.

| Script | What it does | Run it when |
|---|---|---|
| `check_bridge.py` | behavioural tests for the bridge (argument validation, patches, every read-only verb, MCP load-order) | after touching `bridge/` or `variants/` |
| `check_types.py` | mypy over two pools: the connector and `engine/src` | after any Python change |
| `build_package.py` | builds `plugin/deal-hunter-<version>.cindy` (unsigned) | before importing the plugin |
| `sync_payload.py` | copies the tracked bridge and engine into `plugin/` so the package is self-contained; `--check` fails when the copy is stale | after any change under `bridge/` or `engine/`, before packing |

Test suites that ship inside their subject live next to it: `plugin/tests/` (manifest wiring and the
plugin brain) and `engine/tests/` (the engine's own 850+ tests).
