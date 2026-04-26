# CLAUDE.md — mcp-data-gateway

This file is loaded by Claude Code (and other AI coding assistants) when
working in this repo. It tells the assistant what the project is, how it's
laid out, and what conventions to follow.

## What this is

`mcp-data-gateway` is a generic [Model Context Protocol](https://modelcontextprotocol.io/)
server that mediates between AI agents and N typed data sources. The
thesis is **secure capability mediation**: agents request *capabilities*
(read this source, subscribe to that one) rather than holding raw
credentials, and every request is checked against a per-agent scope at
the protocol middleware before any source is touched.

The design report that motivated this project:
[Exploring Capability Mediation for Personal AI Agents](https://lockezhou18.github.io/2026-04-25-capability-mediation/).

## Architecture in one paragraph

Agents talk to the gateway via MCP — stdio for local, Streamable HTTP
(typically over Tailscale) for remote. Every HTTP request carries
`Authorization: Bearer <token>`. The gateway hashes the token, looks up
the identity in a registry loaded once at boot, and on every `tools/call`
or `resources/read` it derives the *required scope* from the request
shape (`recent({source: "fin.insider"})` → `read:source.fin.insider`)
and checks it against the identity's granted scopes. Scopes are
segment-bounded wildcards (`read:source.fin.*` matches
`read:source.fin.insider` but not `read:source.finch.x`). Sources are
plugin-discovered via `MCP_GATEWAY_DOMAINS` and each one receives only
its own credential through `SourceContext.credential` — sources never
see the full CredBox.

## Layout

```
data_gateway_mcp/        gateway core
  auth.py                  bearer auth + scope grammar + middleware
  credbox.py               per-source credential resolution
  historical.py            snapshot reader (signals.jsonl)
  item.py                  Item envelope (the wire shape)
  launch.py                CLI entry point + boot
  mcp.py                   FastMCP wiring (tools, resources, subscribe)
  meta.py                  built-in gateway.health + gateway.metrics
  notifications.py         tail → NATS → resources/updated fan-out
  registry.py              source registration
  source.py                Source protocol + SourceContext

examples/                source plugins you can run as-is
  hackernews_source.py     no-credential example, demonstrates the pattern

deployment/launchd/example/  launchd plist templates (use placeholders)
docs/                    ARCHITECTURE.md, EXTENDING.md, AUTH.md
read_signals_direct/     credentialless fallback service (NAS-backed)
tests/                   unit tests (no infra required)
```

## Adding a new source

See `docs/EXTENDING.md` for the full guide. The minimum is:

```python
from data_gateway_mcp.source import SourceBase, SourceContext
from data_gateway_mcp.item import Item
from data_gateway_mcp.registry import register_source

@register_source("your.source")
class YourSource(SourceBase):
    domain = "intel"  # or "financial", or your own
    kind = "event"

    def required_creds(self):
        return []  # or ["env:YOUR_API_KEY"], ["vault:..."], etc.

    def content_schema(self):
        return {"body": "string — main text"}

    def fetch(self, ctx: SourceContext):
        # ctx.credential is your one credential (or None)
        # ctx.state is per-call cursor state (empty on agent reads)
        items = [Item(source="your.source", source_id="...", ...)]
        new_state = {}
        return items, new_state
```

Then run with `MCP_GATEWAY_DOMAINS=your_module.path`.

`examples/hackernews_source.py` is a working reference — no credentials,
fetches the public HN front page, and shows the Item shape end-to-end.

## Adding agent identities

See `docs/AUTH.md`. Identities live in
`~/.config/data-gateway/agents.json` (path is hardcoded in
`auth.py:DEFAULT_REGISTRY_PATH` for now; env-var override is a backlog
item). Each entry has:

```json
{
  "name": "luke",
  "token_hash": "<sha256(token).hexdigest()[:32]>",
  "scopes": ["read:source.hn.*", "meta:*"]
}
```

Plaintext tokens never live on disk — only the truncated hash. Scope
grammar:

```
read:source.<name>         # recent / search / fresh_pull / resolve / read
read:source.*              # wildcard (segment boundary only)
subscribe:source.<name>    # resources/subscribe
meta:source.<name>         # gateway.health, gateway.metrics
write:action.<name>        # phase-4 placeholder, not enforced yet
```

`MCP_AUTH_REQUIRED=true` is enforced automatically when binding to any
non-localhost host — the launch script refuses to start otherwise.

## Conventions

- **No emojis** in code, comments, or docs unless explicitly requested.
- **Default to writing no comments.** Name things well; the code is the
  documentation. Comments are for *why* — a non-obvious invariant, a
  workaround for a specific bug, a constraint that isn't visible in the
  code. Don't write comments that describe what the code does.
- **Trust internal code.** Don't add validation or error-handling for
  scenarios that can't happen. Validate at system boundaries (HTTP
  requests, source fetches), not in internal helpers.
- **Errors are structured.** Tool errors raise
  `ToolError("error_code: human hint")`. Auth errors raise
  `McpError(code=-32001, ...)`. The error code (the part before `:`) is
  stable; agents branch on it. Don't introduce new formats.
- **Items are immutable on the wire.** Use `Item.with_uri()` to populate
  the server-owned `uri` field before returning.
- **Stateless per-call for agent reads.** Sources written for a daily
  cron use cursors in `ctx.state`; agent-facing reads pass an empty
  state dict so each call is "give me the last N regardless of what you
  saw last time."
- **No backwards-compatibility shims.** This is phase-0 OSS. Feel free
  to break things; we'll version when there's something to preserve.

## Testing

- `pytest tests/` runs the unit suite. Should be fast and require no
  external services.
- Tests that need a running gateway, real credentials, or specific
  external systems are marked with `@pytest.mark.acceptance` and skip
  by default.
- After changes to `historical.py` or any `signal_to_item`-style helper,
  re-run unit tests — content-shape regressions are easy to introduce
  and hard to spot.

## Optional integrations (lazy-loaded)

The gateway has two optional integrations that lazy-import only if
present on disk. Both are safe to ignore — the gateway runs without them.

- **`agentbus`** (`launch.py`): if `~/agentbus` exists, the gateway
  resolves a NATS URL via the agentbus Infisical helper at boot. If the
  directory is absent, NATS URL resolution is skipped silently and the
  subscribe pipeline runs degraded. Set `AGENTBUS_NATS_URL` directly to
  bypass entirely.
- **External vault client** (`credbox.py:make_vault_resolver`):
  `make_vault_resolver()` lazy-imports a user-supplied module to read
  Vaultwarden secrets. The defaults match the author's private layout
  (`xmcp.secrets_client.vault_read`); pass your own
  `vault_module=`/`vault_callable=` to point at any other client. Sources
  that don't use `vault:`-prefixed credentials never trigger this path.

## What this repo is *not*

- **Not a hosted service.** Run the gateway on your own machine for your
  own agents.
- **Not a credential vault.** Bring your own. Resolvers shipped: `env:`,
  `vault:` (any Vaultwarden client you wire up), `infisical:` (CLI),
  `gh:` (GitHub CLI keychain). Add more in `credbox.py`.
- **Not a write surface (yet).** The `write:action.*` scope grammar
  exists; no tool consumes it. Phase 4.
- **Not a managed plugin marketplace.** Plugins are bring-your-own
  Python modules pointed to via `MCP_GATEWAY_DOMAINS`. Curating an
  ecosystem is out of scope.

## License

MIT. See `LICENSE`.
