# Examples

## hackernews_source.py

A fully working source plugin using the public Hacker News Firebase API — no credentials required.

```bash
# From the repo root, with the venv active:
PYTHONPATH=. MCP_GATEWAY_DOMAINS=examples.hackernews_source \
    data-gateway-mcp --dry-run
```

Expected output (abbreviated):
```json
{
  "status": "dry-run",
  "sources_registered": 3,
  "credbox": [
    {"source": "gateway.health",  "available": true},
    {"source": "gateway.metrics", "available": true},
    {"source": "hn.top",          "available": true}
  ]
}
```

Run as an MCP server (HTTP mode):
```bash
PYTHONPATH=. MCP_GATEWAY_DOMAINS=examples.hackernews_source \
    data-gateway-mcp --http
```

Then call from any MCP client. The gateway exposes three tools — `recent`,
`search`, `resolve` — over the standard MCP wire protocol. From Claude Code:

```
recent("hn.top", n=5)
search("AI", source="hn.top")
```

The `dgw` CLI currently only ships a `lint` subcommand for source plugin
linting; richer CLI subcommands for `recent`/`search` are a backlog item.
For now, drive the gateway through any MCP client (Claude Code, Claude
Desktop, or a custom client using the `mcp` Python package).
