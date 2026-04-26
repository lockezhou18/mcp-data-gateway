# Architecture

## High-level design

```
                ┌──────────────────────────────────────────────────┐
                │                 mcp-data-gateway                  │
                │                                                    │
  MCP client ──►│  BearerAuthMiddleware  (scope ACL check)          │
                │          │                                         │
                │          ▼                                         │
                │  ┌──────────────────────────────┐                 │
                │  │       FastMCP app             │                 │
                │  │  recent()  search()  resolve()│                 │
                │  │  fresh_pull()                 │                 │
                │  └──────────┬───────────────────┘                 │
                │             │                                      │
                │             ▼                                      │
                │  ┌──────────────────────┐                         │
                │  │      Registry        │                         │
                │  │  source_a  source_b  │  ← @register_source     │
                │  │  source_c  ...       │                         │
                │  └──────────┬───────────┘                         │
                │             │  fetch(SourceContext)                │
                │             ▼                                      │
                │  ┌──────────────────────┐                         │
                │  │  CredBox             │  ← vault / infisical /   │
                │  │  per-source creds    │    env / gh CLI          │
                │  └──────────┬───────────┘                         │
                │             │  credential injected into context    │
                │             ▼                                      │
                │  ┌──────────────────────┐                         │
                │  │  Source.fetch()      │  ← your plugin code     │
                │  │  → list[Item]        │                         │
                │  └──────────┬───────────┘                         │
                │             │                                      │
                │             ▼                                      │
                │     Item envelope (uniform shape)                  │
                │     source, source_id, kind, created_at,           │
                │     seen_at, title, url, tags, uri, content        │
                └──────────────────────────────────────────────────┘
```

## Capability mediation layers

**1. Transport boundary** — stdio (local, full trust) or Streamable HTTP.
For HTTP, `MCP_AUTH_REQUIRED=true` mandates a bearer token on every request.

**2. BearerAuthMiddleware** — resolves `Authorization: Bearer <token>` to an
`AgentIdentity` by SHA-256 hashing the token and looking it up in
`~/.config/data-gateway/agents.json`. Checks the derived scope for the
requested operation before the handler fires.

**3. CredBox** — at boot, iterates every registered source's `required_creds()`
list, resolves each credential spec (`vault:`, `infisical:`, `env:`, `gh:`)
from its backend, and injects the result into the source's `SourceContext`.
A credential failure marks that source `available=False`; the gateway still
starts and other sources are unaffected.

**4. Source.fetch()** — receives a `SourceContext` with only its own credentials.
No cross-source credential access is possible at this layer.

## Scope grammar

```
read:source.<name>      — recent / search / fresh_pull / resolve for that source
read:source.*           — wildcard (any non-meta source)
subscribe:source.<name> — resources/subscribe for that source
subscribe:source.*      — wildcard
meta:source.<name>      — gateway.health / gateway.metrics access
meta:*                  — all meta sources
write:action.<name>     — write actions (future)
write:action.*          — all write actions
```

Wildcards are segment-boundary only: `read:source.*` is valid; `read:source.fin*` is not.

## Data flow: `recent("fin.earnings", n=10)`

1. Agent sends MCP `tools/call` with `{"name": "recent", "arguments": {"source": "fin.earnings", "n": 10}}`
2. `BearerAuthMiddleware.on_call_tool` derives required scope `read:source.fin.earnings`, checks against agent's granted scopes.
3. `Gateway._call_recent` looks up `FinEarningsSource` in registry, checks `CredBox.is_available("fin.earnings")`.
4. Checks `historical.is_historical_source("fin.earnings")` — if true, reads from JSONL snapshot on disk (fast, no API calls).
5. Falls back to `source.fetch(ctx)` if snapshot is empty or source is live-only.
6. Sorts by `created_at` descending, clips to `n`, applies `since`/`until` window filters.
7. Returns `{items: [...], source: "fin.earnings", count: 10}`.

## Subscribe / notification pipeline

```
  append-only JSONL file
       │
       ▼ JsonlTailer (polls every 0.5s)
       │
       ▼ NATS publish  subject: gateway.source.<name>.updated
       │
       ▼ NatsBridge subscribe
       │
       ▼ fan-out: session.send_resource_updated(uri)
              for each subscribed MCP session
```

NATS is optional. If unreachable at boot, the subscribe pipeline is disabled;
`recent` / `search` / `resolve` still work normally.

## Historical snapshot

`historical.py` reads a `signals.jsonl` file (configurable via `SIGNALS_JSONL_PATH`).
Lines are JSONL records in the intel platform's Signal envelope shape. The reader
translates them to the same `Item` shape that live fetch produces, applying the same
content normalization (2000-char caps, body aliasing from `linked_content`, oversize-dict
stubs).

Sources not present in `_INTEL_SOURCES` frozenset always go to live fetch.
Sources in the set use the snapshot if it exists and has records for that source,
and fall back to live fetch if the snapshot is absent or empty.

## `read_signals_direct` — fallback server

A separate minimal FastMCP server that reads `signals.jsonl` directly (no
credentials, no live-source pulls). Useful when the main gateway process is
down. Run it on a different port (default: 8005).

## Key invariants

- **Item shape is stable** — `source`, `source_id`, `created_at` are always
  present and non-empty. `created_at` falls back to `seen_at` if the source
  doesn't populate it.
- **`source_id` is stable** — used for dedup, `resources/read` URIs, and
  `since`-based cursor queries. Must not be random (UUID) or time-stamped.
- **Content is capped** — `body` and `linked_content` are capped at 2000 chars.
  Oversize dicts (e.g. raw API responses) are replaced with `{"_truncated": true, "_original_size_chars": N}`.
  Full content is available via `resources/read` on the item URI.
