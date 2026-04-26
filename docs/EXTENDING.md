# Extending the Data Gateway

The gateway is designed so new use cases adopt via **named extension points**, not core forks. Pick the axis that matches your need.

## 1. Add a new data source

Drop a file in any package listed in the `MCP_GATEWAY_DOMAINS` env var (comma-separated). The decorator registers the class at import time:

```python
from data_gateway_mcp.item import Item
from data_gateway_mcp.registry import register_source
from data_gateway_mcp.source import SourceBase, SourceContext

@register_source("reddit.hot")
class RedditHotSource(SourceBase):
    domain = "intel"
    kind = "event"

    def fetch(self, ctx: SourceContext) -> tuple[list[Item], dict]:
        ...
        return items, new_state

    def content_schema(self) -> dict:
        return {"title": "string", "subreddit": "string", "upvotes": "integer"}

    def required_creds(self) -> list[str]:
        return ["env:REDDIT_API_KEY"]
```

`SourceBase` (in `data_gateway_mcp.source`) is the concrete base class with sensible defaults; `Source` is the structural Protocol it implements. Subclass `SourceBase` unless you have a reason to write the protocol from scratch.

Per-source config arrives via `ctx.config` (passed through unchanged from the gateway operator). `required_creds()` declares dependencies; CredBox resolves them at boot via the `vault:`, `infisical:`, `env:`, or `gh:` backends.

**Cost:** 1 file. Run `data-gateway-mcp --dry-run` to confirm the source registers and credentials resolve.

## 2. Add a new query tool

When `recent`, `search`, or `resolve` don't fit your query pattern:

```python
from data_gateway_mcp.registry import register_tool

@register_tool("aggregate")
def aggregate(source: str, since: str, group_by: str, ctx) -> list[dict]:
    """Group items by a content field and return counts."""
    ...
```

Tool registration fires `notifications/tools/list_changed` if the gateway is already running and the client supports it.

**Cost:** 1 file.

## 3. Add a cross-cutting concern (middleware)

Middleware wraps the FastMCP request path. Register a middleware factory:

```python
# my_app/rate_limit.py
from data_gateway_mcp.middleware import register_middleware

@register_middleware(order=30)
def rate_limit(handler):
    async def wrapped(args, ctx):
        # check rate limit for (agent_id, tool_name)
        ...
        return await handler(args, ctx)
    return wrapped
```

Ordering: lower runs first. Suggested bands: auth (10), rate_limit (30), cache (50), audit (70), retry (90). Auth (`BearerAuthMiddleware`) is wired in at gateway boot in `mcp.py`.

**Cost:** 1 file.

## 4. Add a reactive / event-driven use case

Don't build webhooks. Use native MCP subscriptions:

```python
# in your agent
await client.call("resources/subscribe", {"uri": "source://fin.insider/"})
# then handle notifications/resources/updated events
```

The gateway emits `notifications/resources/updated` when a new Item lands for a subscribed URI. The optional NATS pipeline (`notifications.py`) drives this for sources backed by an append-only JSONL snapshot.

**Cost:** 0 gateway-side infra (assuming the source is already producing items). Agent-side: one subscribe call + handler.

## 5. Add observability on a new thing

Register a meta-source. Agents read it with the same `recent` / `search` / `resources/read` tools they use for any other source:

```python
@register_source("gateway.rate_limits")
class RateLimitSource(SourceBase):
    domain = "meta"
    kind = "snapshot"
    def fetch(self, ctx): ...
```

No new tools. Discoverability comes for free via `gateway.health`.

**Cost:** 1 file.

## 6. Add a write action (future)

Phase 4 of the architecture reserves a scope grammar for write actions (`write:action.<name>` in `auth.py`), but the registration decorator and action invocation path are not yet implemented. When wired up, the shape will be roughly:

```python
# Future API — not yet implemented.
@register_action("x.post_tweet")
class PostTweetAction:
    input_schema = {"text": str, "reply_to_id": "Optional[str]"}
    reversible = True
    rate_limit = "50/day"
    required_scopes = ["write:action.x.post_tweet"]
    requires_confirmation = True   # uses MCP elicitation/create
    def invoke(self, args, ctx) -> "ActionResult": ...
```

For now, the scope grammar exists; nothing consumes it.

## 7. Add a new transport

The gateway ships stdio + Streamable HTTP (`launch.py` dispatches via `--http`). To add another front (gRPC, custom), construct a new entry script that builds the same `Gateway` object from `mcp.py` and wires it to the new transport. CredBox, registry, and middleware are reused.

**Cost:** 1 file.

---

## Extension-axis checklist

When in doubt, match your need to an axis:

| Your need | Axis |
|---|---|
| A new thing to read from | Source (§1) |
| A new query pattern | Tool (§2) |
| A cross-cutting behavior | Middleware (§3) |
| React to data arriving | Subscription (§4) |
| Expose state about the gateway itself | Meta-source (§5) |
| Do something external (write) | Action — future (§6) |
| Reach the gateway differently | Transport (§7) |

If your need doesn't fit any axis, open an issue — the design may need a new extension point, which is itself a deliberate decision.
