# Extending the Data Gateway

The gateway is designed so new use cases adopt via **named extension points**, not core forks. Pick the axis that matches your need.

## 1. Add a new data source

Drop a file under `data_gateway_mcp/sources/` or in any package listed in `MCP_GATEWAY_DOMAINS`:

```python
from data_gateway_mcp.registry import register_source
from data_gateway_mcp.source import Source, SourceContext
from data_gateway_mcp.item import Item

@register_source("reddit.hot")
class RedditHotSource(Source):
    name = "reddit.hot"
    domain = "intel"
    kind = "event"

    def fetch(self, ctx: SourceContext) -> tuple[list[Item], dict]:
        ...
        return items, new_state

    def content_schema(self) -> dict:
        return {"title": "string", "subreddit": "string", "upvotes": "integer"}
```

Register the source's credential requirement via `required_creds()` — e.g. `["infisical:myproject/reddit-api-key"]` or `["env:REDDIT_API_KEY"]`. Gateway reloads credentials on SIGHUP or restart.

**Cost:** 1 file.

## 2. Add a new query tool

When `recent`, `search`, or `resolve` don't fit your query pattern:

```python
from data_gateway_mcp.registry import register_tool

@register_tool("aggregate")
def aggregate(source: str, since: str, group_by: str, ctx) -> list[dict]:
    """Group items by a content field and return counts."""
    ...
```

Tool registration fires `notifications/tools/list_changed`; connected clients auto-refresh their tool list.

**Cost:** 1 file.

## 3. Add a cross-cutting concern (middleware)

Middleware is a decorator chain around tool handlers. Add a new concern without touching tools or sources:

```python
# data_gateway_mcp/middleware/rate_limit.py
from data_gateway_mcp.middleware import register_middleware

@register_middleware(order=30)
def rate_limit(handler):
    async def wrapped(args, ctx):
        # check rate limit for (agent_id, tool_name)
        ...
        return await handler(args, ctx)
    return wrapped
```

Ordering: lower runs first. Suggested bands: auth (10), rate_limit (30), cache (50), audit (70), retry (90).

**Cost:** 1 file.

## 4. Add a reactive / event-driven use case

Don't build webhooks. Use native MCP subscriptions:

```python
# in your agent
await client.call("resources/subscribe", {"uri": "source://fin.insider/"})
# then handle notifications/resources/updated events
```

Gateway emits `notifications/resources/updated` when a new Item lands for a subscribed URI.

**Cost:** 0 gateway-side infra. Agent-side: one subscribe call + handler.

## 5. Add observability on a new thing

Register a meta-source. Agents read it with the same `recent` / `search` / `resources/read` tools they use for any other source:

```python
@register_source("gateway.rate_limits")
class RateLimitSource(Source):
    name = "gateway.rate_limits"
    domain = "meta"
    kind = "snapshot"
    def fetch(self, ctx): ...
```

No new tools. Discoverability comes for free.

**Cost:** 1 file.

## 6. Add a reusable agent workflow (skill)

Add a markdown skill under `skills/data-gateway/`:

```
skills/data-gateway/morning-brief/
├── SKILL.md        # agent-facing description + tool-call sequence
└── README.md       # human-facing notes
```

Skills compose existing tools into named workflows. They ship with the repo and are consumed by agent clients that support skill directories.

**Cost:** 1 directory.

## 7. Add a write action (phase 2)

```python
from data_gateway_mcp.registry import register_action

@register_action("x.post_tweet")
class PostTweetAction:
    name = "x.post_tweet"
    input_schema = {"text": str, "reply_to_id": Optional[str]}
    reversible = True
    rate_limit = "50/day"
    required_scopes = ["tweet.write"]
    requires_confirmation = True   # uses MCP elicitation/create

    def invoke(self, args, ctx) -> ActionResult: ...
```

**Cost:** 1 file. Ships in phase 2.

## 8. Add a new transport

Phase 1 ships stdio + Streamable HTTP (127.0.0.1). To add another front (NATS, gRPC, custom):

Create a new shim file (`data_gateway_mcp/transport_<name>.py`) that imports from `core.py`, wires the tool router to the new transport. Core stays untouched. All transports share CredBox, registry, middleware.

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
| Reusable agent workflow | Skill (§6) |
| Do something external | Action — phase 2 (§7) |
| Reach the gateway differently | Transport (§8) |

If your need doesn't fit any axis, open an issue — the design may need a new extension point, which is itself a deliberate decision.
