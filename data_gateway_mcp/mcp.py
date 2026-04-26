"""MCP server — FastMCP wiring for tools, resources, and notifications.

Exposes the agent-facing surface:

* Tools: ``recent``, ``search``, ``resolve``, ``fresh_pull``.
* Resource template: ``source://{name}/{id}`` — every registered source is
  addressable via ``resources/read``.
* Notifications: native MCP ``notifications/resources/list_changed`` on
  registry changes (fired via the FastMCP framework).

URIs are server-owned and opaque from the agent's perspective — every
returned Item has a populated ``uri`` field.

Error contract (post PR 1c-hotfix):
  - Business errors raise ``fastmcp.exceptions.ToolError`` with a
    ``"<error_code>: <human message>"`` string. FastMCP renders that with
    spec-level ``isError: true`` at the result level.
  - Agents can split on the first ``:`` to extract a stable error code
    (e.g. ``source_not_found``, ``source_unavailable``, ``not_found``,
    ``source_uninitialized``).
  - Tool success returns the typed payload directly (e.g. ``{"items": [...]}``).
    FastMCP populates ``structured_content`` with that dict in one hop —
    no double-wrapping.

Read path (phase-1 polish):
  - Intel sources (x.*, github.*, fin.*, anthropic.*, openai.*, xhs.*) are
    served from the pre-built ``signals.jsonl`` snapshot first.  Live API is
    only hit when historical returns nothing OR the agent calls ``fresh_pull``.
  - Financial + meta sources always use live fetch (not in signals.jsonl).
"""
from __future__ import annotations

import asyncio
import json as _json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastmcp import FastMCP
from fastmcp.exceptions import ResourceError, ToolError
from pydantic import Field

from . import registry
from .credbox import CredBox
from .item import Item, ItemList
from .source import SourceContext
from . import historical
from .auth import (
    DEFAULT_REGISTRY_PATH as AUTH_DEFAULT_REGISTRY_PATH,
    AgentRegistry,
    authorize_subscribe,
    make_bearer_auth_middleware,
)
from .notifications import (
    DEFAULT_NATS_URL,
    DEFAULT_SIGNALS_PATH,
    NotificationPipeline,
    Subscriptions,
    _parse_subscribe_uri,
)

log = logging.getLogger("gateway.mcp")

# Output schema for tools returning a list of Items.
_ITEM_LIST_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": Item.model_json_schema(),
        }
    },
    "required": ["items"],
}


class Gateway:
    """Bundles CredBox + FastMCP app + tool / resource wiring."""

    def __init__(
        self, credbox: CredBox, name: str = "data-gateway-mcp"
    ) -> None:
        self.credbox = credbox
        self._subscriptions = Subscriptions()
        self._pipeline = NotificationPipeline(
            subscriptions=self._subscriptions,
            signals_path=os.environ.get("SIGNALS_JSONL_PATH", DEFAULT_SIGNALS_PATH),
            nats_url=os.environ.get("AGENTBUS_NATS_URL", DEFAULT_NATS_URL),
        )
        pipeline_ref = self._pipeline

        @asynccontextmanager
        async def lifespan(app):
            # Pipeline startup runs *concurrently* with HTTP bind — never
            # blocks "application startup complete." If NATS is unreachable
            # at boot, the server still serves reads + accepts subscribes;
            # subscribe just doesn't deliver until NATS recovers + we
            # restart. Fail-open is the right shape (HLD §Resilience).
            start_task = asyncio.create_task(
                pipeline_ref.start(), name="gw.pipeline.start"
            )
            try:
                yield {}
            finally:
                if not start_task.done():
                    start_task.cancel()
                    try:
                        await start_task
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        # Don't crash teardown on a partial-startup bug —
                        # but log it. Silent swallow would mask real bugs
                        # in the pipeline start path.
                        log.exception("lifespan: pipeline.start() raised on cancel")
                await pipeline_ref.stop()

        self.app = FastMCP(
            name=name,
            instructions=(
                "Generic MCP gateway fanning N typed data sources into one "
                "read/write surface. Tools: recent, search, resolve. "
                "Resources: every registered source at source://{name}/{id}. "
                "URIs are server-owned — do not parse or construct them; "
                "use them by reference from Item.uri. Errors are signalled "
                "via spec-level isError=true; the message is "
                "'<error_code>: <human hint>' (e.g. "
                "'source_not_found: no source registered as foo'). "
                "Discover available sources via resources/templates/list. "
                "Subscribe to source://{name}/ for notifications/resources/updated "
                "when a new item lands in that source."
            ),
            lifespan=lifespan,
        )
        # Auth: load agent registry once. Stdio + missing-Authorization
        # default to LOCAL_IDENTITY with full scopes unless
        # MCP_AUTH_REQUIRED=true. See auth.py docstring.
        registry_path = Path(
            os.environ.get(
                "MCP_AGENTS_REGISTRY_PATH", str(AUTH_DEFAULT_REGISTRY_PATH)
            )
        )
        self._auth_registry = AgentRegistry.from_file(registry_path)
        self.app.add_middleware(
            make_bearer_auth_middleware(self._auth_registry)
        )

        self._states: dict[str, dict[str, Any]] = {}
        self._wire_tools()
        self._wire_resources()
        self._wire_notifications()
        self._wire_subscribe()
        self._patch_capabilities()

    # ── Tools ─────────────────────────────────────────────────────────────

    def _wire_tools(self) -> None:
        gateway = self

        @gateway.app.tool(
            name="recent",
            description=(
                "Return the N newest Items from a named source, newest first. "
                "Intel sources (x.*, github.*, fin.*, anthropic.*, openai.*, "
                "xhs.*) are served from the pre-built signals.jsonl snapshot — "
                "no live API call. Financial + meta sources fetch live. "
                "Use fresh_pull() when you need data fresher than the last "
                "cron run. For filtered results use search(); for a specific "
                "item by id, call resources/read with the item's uri. Source "
                "names are discoverable via resources/templates/list (each "
                "template URI is source://{source}/{id}). "
                "Optional `since` and `until` (ISO 8601) restrict to a time "
                "window: items with created_at in [since, until). Both bounds "
                "compare as ISO strings — same convention as search()."
            ),
            output_schema=_ITEM_LIST_SCHEMA,
        )
        def recent(
            source: Annotated[
                str,
                Field(
                    min_length=1,
                    description="Source name, e.g. 'fin.fomc' or 'mercury.balance'",
                ),
            ],
            n: Annotated[
                int,
                Field(ge=1, le=1000, description="Max items to return (1–1000)"),
            ] = 5,
            since: Annotated[
                str | None,
                Field(default=None, description="ISO 8601 lower bound on created_at (inclusive)"),
            ] = None,
            until: Annotated[
                str | None,
                Field(default=None, description="ISO 8601 upper bound on created_at (exclusive)"),
            ] = None,
        ) -> dict:
            return gateway._call_recent(source, n, since=since, until=until)

        @gateway.app.tool(
            name="search",
            description=(
                "Metadata search across Items. Matches the query against title, "
                "tags, and source_id. Optionally constrained to one source "
                "and to Items created on or after `since` (ISO 8601). "
                "Empty queries are rejected. Intel sources are searched from "
                "the pre-built signals.jsonl snapshot; financial sources fetch "
                "live."
            ),
            output_schema=_ITEM_LIST_SCHEMA,
        )
        def search(
            query: Annotated[
                str,
                Field(min_length=1, description="Search term (non-empty)"),
            ],
            source: Annotated[
                str | None,
                Field(default=None, description="Optional source filter"),
            ] = None,
            since: Annotated[
                str | None,
                Field(default=None, description="ISO 8601 lower bound on created_at"),
            ] = None,
        ) -> dict:
            return gateway._call_search(query, source, since)

        @gateway.app.tool(
            name="resolve",
            description=(
                "Semantic URI lookup. Provide a source name and a criteria "
                "object (e.g. {symbol: 'NVDA', latest: true}); returns the "
                "URI of the matching Item as an opaque handle. Pass the "
                "returned URI to resources/read or resources/subscribe — "
                "do not parse it. Per-source criteria contracts are "
                "informal in phase 1; validation comes in a follow-up."
            ),
        )
        def resolve(source: str, criteria: dict) -> dict:
            return gateway._call_resolve(source, criteria)

        @gateway.app.tool(
            name="fresh_pull",
            description=(
                "Bypass historical cache and fetch live from the source's "
                "upstream API right now. Use this ONLY when you specifically "
                "need data fresher than the last cron run (e.g. a live price "
                "quote, a tweet posted in the last few minutes). For all other "
                "reads, default to recent() which is faster and free. "
                "Same input/output shape as recent()."
            ),
            output_schema=_ITEM_LIST_SCHEMA,
        )
        def fresh_pull(
            source: Annotated[
                str,
                Field(
                    min_length=1,
                    description="Source name, e.g. 'github.releases' or 'fin.fomc'",
                ),
            ],
            n: Annotated[
                int,
                Field(ge=1, le=1000, description="Max items to return (1–1000)"),
            ] = 5,
        ) -> dict:
            return gateway._call_fresh_pull(source, n)

    def _call_recent(
        self,
        source: str,
        n: int,
        since: str | None = None,
        until: str | None = None,
    ) -> dict:
        cls = registry.sources().get(source)
        if cls is None:
            raise ToolError(
                f"source_not_found: no source registered as {source!r}"
            )
        if not self.credbox.is_available(source):
            sc = self.credbox.get(source)
            hint = sc.reason if sc and sc.reason else "source not loaded"
            raise ToolError(f"source_unavailable: {hint} (source={source})")

        # When since/until restrict the window, over-read more aggressively
        # so the post-filter still has enough survivors to honor n. Phase
        # 2.5 friction #3: previously you'd over-fetch and clip, then find
        # zero items in the window because the snapshot's newest-first
        # tail had already moved past the window.
        fetch_n = n if (since is None and until is None) else max(n * 4, 200)
        items = self._fetch_source(source, cls, n=fetch_n)
        if since is not None:
            items = [i for i in items if i.created_at >= since]
        if until is not None:
            items = [i for i in items if i.created_at < until]
        items.sort(key=lambda i: i.created_at, reverse=True)
        items = items[:max(0, n)]
        items = [i.with_uri() for i in items]
        return {"items": [i.model_dump() for i in items]}

    def _call_fresh_pull(self, source: str, n: int) -> dict:
        """Bypass historical cache; always hit the live upstream API."""
        cls = registry.sources().get(source)
        if cls is None:
            raise ToolError(
                f"source_not_found: no source registered as {source!r}"
            )
        if not self.credbox.is_available(source):
            sc = self.credbox.get(source)
            hint = sc.reason if sc and sc.reason else "source not loaded"
            raise ToolError(f"source_unavailable: {hint} (source={source})")

        items = self._fetch_source_live(source, cls)
        items.sort(key=lambda i: i.created_at, reverse=True)
        items = items[:max(0, n)]
        items = [i.with_uri() for i in items]
        return {"items": [i.model_dump() for i in items]}

    def _call_search(
        self, query: str, source: str | None, since: str | None
    ) -> dict:
        matches: list[Item] = []
        sources_to_scan = (
            [source] if source else list(registry.sources().keys())
        )
        if source is not None and source not in registry.sources():
            raise ToolError(
                f"source_not_found: no source registered as {source!r}"
            )

        q = query.lower()
        for src in sources_to_scan:
            cls = registry.sources().get(src)
            if cls is None or not self.credbox.is_available(src):
                continue
            try:
                fetched = self._fetch_source(src, cls)
            except ToolError:
                # individual source failures don't abort cross-source search
                continue
            for it in fetched:
                if since and it.created_at < since:
                    continue
                hay = " ".join(
                    filter(
                        None,
                        [it.title, it.source_id, " ".join(it.tags)],
                    )
                ).lower()
                if q in hay:
                    matches.append(it.with_uri())
        return {"items": [m.model_dump() for m in matches]}

    def _call_resolve(self, source: str, criteria: dict) -> dict:
        cls = registry.sources().get(source)
        if cls is None:
            raise ToolError(
                f"source_not_found: no source registered as {source!r}"
            )
        if not self.credbox.is_available(source):
            sc = self.credbox.get(source)
            hint = sc.reason if sc and sc.reason else "source not loaded"
            raise ToolError(f"source_unavailable: {hint} (source={source})")

        fetched = self._fetch_source(source, cls)
        candidates = [it.with_uri() for it in fetched if _matches(it, criteria)]
        if not candidates:
            keys = sorted(criteria.keys())
            raise ToolError(
                f"not_found: no item in {source} matching criteria fields {keys}"
            )
        if criteria.get("latest"):
            candidates.sort(key=lambda i: i.created_at, reverse=True)
        return {"uri": candidates[0].uri}

    def _fetch_source(self, source: str, cls: type, n: int = 50) -> list[Item]:
        """Return Items for ``source``, preferring the historical snapshot.

        Read path:
        1. If ``source`` is an intel source (present in signals.jsonl), read
           from the pre-built snapshot — no live API call.
        2. Only fall back to live ``inst.fetch()`` if historical returns nothing
           (e.g. file absent, source not yet captured).
        3. Financial + meta sources always use live fetch (not in signals.jsonl).

        Callers that need guaranteed-live data should use ``_fetch_source_live``.
        """
        if historical.is_historical_source(source):
            items = historical.read(source, n=max(n, 50))
            if items:
                log.debug(
                    "gateway: %s served %d items from signals.jsonl",
                    source, len(items),
                )
                return items
            log.info(
                "gateway: %s not in historical snapshot, falling back to live",
                source,
            )

        return self._fetch_source_live(source, cls)

    def _fetch_source_live(self, source: str, cls: type) -> list[Item]:
        """Instantiate and call fetch() against the live upstream API.

        **Stateless per-call.** Cron-style sources (X, GitHub) use cursors
        in `state` to emit only items new-since-last-run. That semantic is
        wrong for agent-facing reads, where each call is "give me the last
        N regardless of what you saw last time." We pass an empty state in
        and discard the new state going out — agents always see the latest
        page.
        """
        try:
            inst = cls()
            sc = self.credbox.get(source)
            ctx = SourceContext(
                credential=(sc.creds if sc else None),
                state={},
            )
            items, _ = inst.fetch(ctx)
            return items
        except Exception as exc:
            log.exception("gateway: %s.fetch() raised", source)
            raise ToolError(
                f"fetch_failed: {type(exc).__name__} in source={source}"
            ) from None

    # ── Resources ─────────────────────────────────────────────────────────

    def _wire_resources(self) -> None:
        """Register one resource template per currently-registered source.

        Each template carries that source's ``content_schema`` in its
        description — agents see per-source discovery natively via
        ``resources/templates/list``.

        Sources registered after Gateway init won't be reflected until
        restart; phase-1 limitation. ``notifications/resources/list_changed``
        fires but dynamic re-registration on the FastMCP side is deferred.
        """
        for source_name, cls in registry.sources().items():
            self._register_source_template(source_name, cls)

    def _register_source_template(self, source_name: str, cls: type) -> None:
        try:
            inst = cls()
            schema = (
                inst.content_schema() if hasattr(inst, "content_schema") else {}
            )
        except Exception:
            schema = {}

        desc_lines = [f"Items from source {source_name!r}."]
        if schema:
            desc_lines.append(f"Content shape: {sorted(schema.keys())}.")
        else:
            desc_lines.append(
                "Content shape: undeclared (source has not implemented content_schema())."
            )
        desc_lines.append(
            "URIs are server-owned; use them by reference from Item.uri "
            "rather than constructing them."
        )
        desc = " ".join(desc_lines)

        uri_template = f"source://{source_name}/{{id}}"

        def _make_handler(src_name: str):
            def handler(id: str) -> dict:  # noqa: A002 — MCP param name
                # FastMCP serializes the dict to JSON for the wire response;
                # combined with mime_type="application/json" on the
                # decorator, the wire response carries the right MIME.
                return self._read_item(src_name, id)
            handler.__name__ = f"read_{src_name.replace('.', '_')}"
            return handler

        self.app.resource(
            uri=uri_template,
            mime_type="application/json",
            description=desc,
        )(_make_handler(source_name))

    def _read_item(self, name: str, item_id: str) -> dict:
        cls = registry.sources().get(name)
        if cls is None:
            raise ResourceError(
                f"not_found: no source registered as {name!r}"
            )
        if not self.credbox.is_available(name):
            sc = self.credbox.get(name)
            hint = sc.reason if sc and sc.reason else "source not loaded"
            raise ResourceError(
                f"source_unavailable: {hint} (source={name})"
            )
        try:
            inst = cls()
            sc = self.credbox.get(name)
            # Stateless per-call (see _fetch_source for rationale).
            ctx = SourceContext(
                credential=(sc.creds if sc else None),
                state={},
            )
            items, _ = inst.fetch(ctx)
        except Exception as exc:
            log.exception("gateway: %s.fetch() raised on read", name)
            raise ResourceError(
                f"fetch_failed: {type(exc).__name__} in source={name}"
            ) from None
        for it in items:
            if it.source_id == item_id:
                return it.with_uri().model_dump()
        raise ResourceError(
            f"not_found: id {item_id!r} not present in {name}"
        )

    # ── Notifications ─────────────────────────────────────────────────────

    def _wire_notifications(self) -> None:
        """Bridge registry changes to MCP notifications.

        FastMCP emits ``notifications/resources/list_changed`` automatically
        on resource registration in phase 1. Custom hooks for new-source
        registrations land in PR-1g (resilience batch).
        """

        def on_change(kind: str, name: str) -> None:
            log.info(
                "mcp: registry change %s %s — MCP notification fires via FastMCP",
                kind,
                name,
            )

        registry.on_change(on_change)

    # ── Subscribe (resources/subscribe + notifications/resources/updated) ──

    def _wire_subscribe(self) -> None:
        """Register subscribe / unsubscribe handlers on the lowlevel server.

        On subscribe, the requesting session is registered against the source
        parsed out of the URI. On NATS-published updates for that source, the
        notifications pipeline calls ``session.send_resource_updated(uri)``
        with the *specific item URI* (not the wildcard subscribe URI).

        Spec semantic: subscribe URIs we accept are wildcard-style
        ``source://<name>/`` — meaning "tell me when any item from this source
        appears." Item-specific subscribes are accepted but treated identically
        (the agent gets every update for that source; clients can filter).
        """
        gateway = self
        ll = self.app._mcp_server

        # Use spec-aligned JSON-RPC errors (code -32602 = Invalid Params).
        # mcp lowlevel maps non-McpError exceptions to code=0 — a non-spec
        # value structured-error consumers can't categorize.
        from mcp.shared.exceptions import McpError
        from mcp.types import ErrorData

        INVALID_PARAMS = -32602

        @ll.subscribe_resource()
        async def on_subscribe(uri):  # uri is AnyUrl
            uri_str = str(uri)
            source = _parse_subscribe_uri(uri_str)
            if source is None:
                raise McpError(ErrorData(
                    code=INVALID_PARAMS,
                    message=f"bad_subscribe_uri: expected source://<name>/[id], got {uri_str!r}",
                ))
            if source not in registry.sources():
                raise McpError(ErrorData(
                    code=INVALID_PARAMS,
                    message=f"source_not_found: no source registered as {source!r}",
                ))
            # Scope check — raises McpError(-32001) if denied.
            authorize_subscribe(gateway._auth_registry, uri_str)
            session = ll.request_context.session
            await gateway._subscriptions.add(source, session, uri_str)

        @ll.unsubscribe_resource()
        async def on_unsubscribe(uri):
            uri_str = str(uri)
            source = _parse_subscribe_uri(uri_str)
            if source is None:
                return  # idempotent on garbage
            session = ll.request_context.session
            await gateway._subscriptions.remove(source, session, uri_str)

    def _patch_capabilities(self) -> None:
        """Force ``resources.subscribe = True`` in advertised capabilities.

        The mcp SDK's ``Server.get_capabilities`` hardcodes ``subscribe=False``
        regardless of whether a SubscribeRequest handler is registered. We
        wrap the method to flip the flag — clients otherwise won't try
        ``resources/subscribe`` even though we now handle it.
        """
        ll = self.app._mcp_server
        original = ll.get_capabilities

        def patched(notification_options, experimental_capabilities):
            caps = original(notification_options, experimental_capabilities)
            if caps.resources is not None:
                caps.resources.subscribe = True
            return caps

        ll.get_capabilities = patched  # type: ignore[method-assign]

    # ── Entry points ──────────────────────────────────────────────────────

    def run_stdio(self) -> None:
        """Run the server over stdio."""
        self.app.run()

    def run_http(self, host: str = "127.0.0.1", port: int = 8001) -> None:
        """Run the server over Streamable HTTP."""
        self.app.run(transport="streamable-http", host=host, port=port)


# Helpers ────────────────────────────────────────────────────────────────────


def _matches(item: Item, criteria: dict) -> bool:
    """Loose matching of Item against criteria dict.

    Recognises common fields: ``symbol`` (in content or tags), ``title_contains``,
    and explicit content-field matches. ``latest`` is flag-only (caller sorts).
    Unknown criteria fields are matched against ``item.content`` directly —
    a phase-1 stopgap; per-source criteria validation is a follow-up.
    """
    for key, expected in criteria.items():
        if key == "latest":
            continue
        if key == "symbol":
            content_sym = item.content.get("symbol")
            content_author = item.content.get("author")
            sym_matches = (
                (content_sym is not None and content_sym == expected)
                or (content_author is not None and content_author == expected)
                or expected in item.tags
            )
            if not sym_matches:
                return False
        elif key == "title_contains":
            if not item.title or expected.lower() not in item.title.lower():
                return False
        else:
            if item.content.get(key) != expected:
                return False
    return True
