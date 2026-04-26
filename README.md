# mcp-data-gateway

A personal MCP server that fans out N typed data sources into a single uniform read surface for AI agents.

Agents call three tools — `recent`, `search`, `resolve` — and get back the same `Item` envelope regardless of which source the data came from. Sources are plugins; adding one is ~50 lines of Python.

**Wire protocol:** MCP 2025-11-25, Streamable HTTP + stdio transports.  
**Auth:** bearer token → SHA-256 hash → scope ACLs (`read:source.*`, `subscribe:source.*`, `meta:*`, `write:action.*`).  
**Notifications:** JSONL tail → NATS → `resources/updated` fan-out (optional; degrades gracefully if NATS is absent).

## Quick start

```bash
git clone https://github.com/lockezhou18/mcp-data-gateway
cd mcp-data-gateway
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Dry-run: loads credentials, prints a source availability report, exits.
data-gateway-mcp --dry-run

# stdio transport (default — used by Claude Code / Claude Desktop)
data-gateway-mcp

# Streamable HTTP on 127.0.0.1:8001
data-gateway-mcp --http
```

Register with Claude Code:

```bash
claude mcp add data-gateway -- data-gateway-mcp
# or for HTTP transport:
claude mcp add data-gateway http://127.0.0.1:8001/mcp
```

## Writing a source plugin

Subclass `SourceBase` from `data_gateway_mcp.source`:

```python
import datetime as dt
import json
import urllib.request

from data_gateway_mcp.item import Item
from data_gateway_mcp.registry import register_source
from data_gateway_mcp.source import SourceBase, SourceContext

@register_source("hn.top")
class HackerNewsTopSource(SourceBase):
    domain = "news"
    kind = "event"

    def fetch(self, ctx: SourceContext) -> tuple[list[Item], dict]:
        n = int(ctx.config.get("n", 20))
        url = "https://hacker-news.firebaseio.com/v0/topstories.json"
        ids = json.loads(urllib.request.urlopen(url).read())[:n]
        items = []
        for story_id in ids:
            d = json.loads(urllib.request.urlopen(
                f"https://hacker-news.firebaseio.com/v0/item/{story_id}.json"
            ).read())
            created_at = (
                dt.datetime.fromtimestamp(d["time"], tz=dt.timezone.utc)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z")
            )
            items.append(Item(
                source="hn.top",
                source_id=str(d["id"]),
                kind="event",
                created_at=created_at,
                seen_at=Item.now_iso(),
                title=d.get("title"),
                url=d.get("url"),
                tags=["hn", "top"],
                content={"body": d.get("text", ""), "author": d.get("by")},
            ))
        return items, {}

    def content_schema(self) -> dict:
        return {"body": "string — story text", "author": "string — HN username"}
```

Then point the gateway at your module:

```bash
MCP_GATEWAY_DOMAINS=myapp.sources data-gateway-mcp --http
```

See `examples/hackernews_source.py` for a complete working example and `docs/EXTENDING.md` for the full plugin recipe.

## Agent setup

```bash
# Issue a token (manual for now — CLI provisioning is a backlog item)
python3 -c "
import secrets, hashlib
tok = secrets.token_hex(32)
h = hashlib.sha256(tok.encode()).hexdigest()[:32]
print('token:', tok)
print('hash: ', h)
"
```

Add to `~/.config/data-gateway/agents.json`:

```json
{
  "agents": [
    {
      "name": "my-agent",
      "token_hash": "<hash from above>",
      "scopes": ["read:source.*", "meta:*"]
    }
  ]
}
```

Set `MCP_AUTH_REQUIRED=true` when binding off localhost. See `docs/AUTH.md`.

## Architecture

```
                     ┌─────────────────────────────────────────┐
                     │              mcp-data-gateway            │
                     │                                          │
  Agent / Claude ───►│  recent()   search()   resolve()        │
                     │       │          │          │            │
                     │       ▼          ▼          ▼            │
                     │    ┌────────────────────────┐           │
                     │    │        registry         │           │
                     │    │  source_a  source_b ... │           │
                     │    └────────────────────────┘           │
                     │       │          │                       │
                     │    ┌──┴──┐   ┌───┴──┐                   │
                     │    │Item │   │Item  │  ← uniform shape  │
                     │    └─────┘   └──────┘                   │
                     └─────────────────────────────────────────┘
```

Full architecture: `docs/ARCHITECTURE.md`.

## Layout

```
data_gateway_mcp/
  item.py          — Item envelope (uniform output shape)
  source.py        — Source / SourceBase protocol
  registry.py      — @register_source decorator + discovery
  mcp.py           — FastMCP app: recent, search, resolve tools
  credbox.py       — Boot-time credential loading (vault/infisical/env/gh)
  auth.py          — Bearer auth + scope ACLs
  middleware.py    — FastMCP middleware wiring
  meta.py          — gateway.health, gateway.metrics meta-sources
  historical.py    — JSONL snapshot reader (optional NAS path)
  notifications.py — JSONL tail → NATS → resources/updated pipeline
  launch.py        — Entry point: --http / --dry-run / --stdio
  lint.py          — Static linter for source plugin correctness
  cli.py           — dgw CLI (currently: lint subcommand only)

read_signals_direct/
  server.py        — Minimal fallback MCP server (JSONL-only, no creds needed)

examples/
  hackernews_source.py   — Zero-cred working source (public HN API)

docs/
  ARCHITECTURE.md  — Full HLD + data flow
  EXTENDING.md     — Source plugin recipe
  AUTH.md          — Bearer auth setup
```

## License

MIT — see `LICENSE`.
