"""Meta-sources — the gateway registered as sources of itself.

Agents read gateway health and metrics the same way they read any other
source (``recent``, ``resources/read``, ``search``). Discovery is free.

Diagnostic distinction:
  ``gateway.health`` answers "is each source actually working?" — one Item
  per registered source, with the CredBox availability and last fetch
  status. This is the right place for an agent to check before assuming
  an empty ``recent()`` result means "nothing happened."

See HLD §Resilience and ``docs/EXTENDING.md`` §5.
"""
from __future__ import annotations

import asyncio
from typing import Any

from .item import Item
from .registry import register_source, sources, tools
from .source import SourceBase, SourceContext
from . import historical

# Module-level binding of the active CredBox. ``launch.py`` calls
# ``meta.bind_credbox(box)`` after constructing the box; before that, the
# meta sources fall back to "registered" status without availability info.
_credbox = None

# Module-level binding of the FastMCP app. ``launch.py`` calls
# ``meta.bind_app(app)`` after constructing the Gateway so tools_registered
# reflects the actual @app.tool registrations.
_app = None


def bind_credbox(box) -> None:
    """Bind the active CredBox so health Items can report real availability."""
    global _credbox
    _credbox = box


def bind_app(app) -> None:
    """Bind the FastMCP app so tools_registered returns a real count."""
    global _app
    _app = app


@register_source("gateway.health")
class HealthSource(SourceBase):
    """One Item per registered source: name, available, reason, last_item_at, items_24h.

    Agents probe this when a normal ``recent()`` returns empty to
    distinguish "nothing in window" from "source unconfigured / broken."
    ``last_item_at`` and ``items_24h`` are computed from the historical
    snapshot for intel sources; null/0 for non-historical sources.
    """

    name = "gateway.health"
    domain = "meta"
    kind = "snapshot"

    def content_schema(self) -> dict[str, Any]:
        return {
            "target": "string — name of the source being reported on",
            "available": "boolean — is the source loaded and runnable?",
            "reason": "string|null — why available=false, if not available",
            "domain": "string — intel | financial | meta | ...",
            "kind": "string — event | snapshot | reference",
            "last_item_at": "string|null — ISO 8601 UTC of the newest captured item",
            "items_24h": "integer — count of items with created_at in the last 24h",
        }

    def fetch(
        self, ctx: SourceContext
    ) -> tuple[list[Item], dict[str, Any]]:
        now = Item.now_iso()
        items: list[Item] = []
        registered = sources()
        for source_name, cls in sorted(registered.items()):
            if source_name == self.name:
                # Don't recurse on ourselves.
                continue
            try:
                inst = cls()
                domain = getattr(inst, "domain", "?")
                kind = getattr(inst, "kind", "?")
            except Exception as exc:
                domain = kind = "?"
                instantiation_error: str | None = str(exc)
            else:
                instantiation_error = None

            available = True
            reason: str | None = None
            if _credbox is not None:
                sc = _credbox.get(source_name)
                if sc is not None:
                    available = sc.available
                    reason = sc.reason
            if instantiation_error:
                available = False
                reason = f"instantiation: {instantiation_error}"

            # Compute historical staleness fields cheaply from signals.jsonl.
            if historical.is_historical_source(source_name):
                try:
                    lia = historical.last_item_at(source_name)
                    i24 = historical.items_24h(source_name)
                except Exception:
                    lia = None
                    i24 = 0
            else:
                lia = None
                i24 = 0

            items.append(
                Item(
                    source=self.name,
                    source_id=f"{source_name}@{now}",
                    kind="snapshot",
                    created_at=now,
                    seen_at=now,
                    title=f"Source health: {source_name}",
                    content={
                        "target": source_name,
                        "available": available,
                        "reason": reason,
                        "domain": domain,
                        "kind": kind,
                        "last_item_at": lia,
                        "items_24h": i24,
                    },
                )
            )
        return items, ctx.state


@register_source("gateway.metrics")
class MetricsSource(SourceBase):
    """Headline gateway metrics as Items."""

    name = "gateway.metrics"
    domain = "meta"
    kind = "snapshot"

    def content_schema(self) -> dict[str, Any]:
        return {
            "metric": "string — metric name",
            "value": "number — metric value at sampling time",
        }

    def fetch(
        self, ctx: SourceContext
    ) -> tuple[list[Item], dict[str, Any]]:
        now = Item.now_iso()
        registered = sources()
        if _credbox is not None:
            available_count = sum(
                1
                for name in registered
                if _credbox.get(name) is not None
                and _credbox.get(name).available
            )
        else:
            available_count = len(registered)

        # Count tools from the live FastMCP app if bound; fall back to
        # registry.tools() which only reflects @register_tool registrations
        # (returns 0 for @app.tool-only registrations from mcp.py).
        if _app is not None:
            try:
                tools_count = len(asyncio.run(_app.list_tools()))
            except RuntimeError:
                # Already inside an event loop (e.g. during async test).
                # Use asyncio.get_event_loop().run_until_complete as fallback.
                try:
                    loop = asyncio.get_event_loop()
                    tools_count = len(loop.run_until_complete(_app.list_tools()))
                except Exception:
                    tools_count = len(tools())
            except Exception:
                tools_count = len(tools())
        else:
            tools_count = len(tools())

        return [
            Item(
                source=self.name,
                source_id=f"sources_registered@{now}",
                kind="snapshot",
                created_at=now,
                seen_at=now,
                title="sources_registered",
                content={
                    "metric": "sources_registered",
                    "value": len(registered),
                },
            ),
            Item(
                source=self.name,
                source_id=f"sources_available@{now}",
                kind="snapshot",
                created_at=now,
                seen_at=now,
                title="sources_available",
                content={
                    "metric": "sources_available",
                    "value": available_count,
                },
            ),
            Item(
                source=self.name,
                source_id=f"tools_registered@{now}",
                kind="snapshot",
                created_at=now,
                seen_at=now,
                title="tools_registered",
                content={
                    "metric": "tools_registered",
                    "value": tools_count,
                },
            ),
        ], ctx.state
