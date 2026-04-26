# Examples

## hackernews_source.py

A fully working source plugin using the public Hacker News Firebase API — no credentials required.

```bash
# From the repo root, with the venv active:
MCP_GATEWAY_DOMAINS=examples.hackernews_source data-gateway-mcp --dry-run
```

Expected output:
```json
{
  "status": "dry-run",
  "sources_registered": 3,
  "credbox": [
    {"source": "gateway.health",  "available": true},
    {"source": "gateway.metrics", "available": true},
    {"source": "hn.top",         "available": true}
  ]
}
```

Run as an MCP server (HTTP mode):
```bash
MCP_GATEWAY_DOMAINS=examples.hackernews_source data-gateway-mcp --http
```

Then call from an agent or `dgw` CLI:
```bash
dgw recent hn.top --n 5
dgw search hn.top --query "AI agents"
```
