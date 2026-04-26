"""Plugin registry — sources, tools, and domain discovery.

Extension points (documented in ``docs/EXTENDING.md``):

    @register_source("reddit.hot")
    class RedditHotSource(SourceBase): ...

    @register_tool("aggregate")
    def aggregate(source: str, ...): ...

Discovery at boot: the ``MCP_GATEWAY_DOMAINS`` env var lists packages to
import; importing them triggers ``@register_*`` decorator calls.
"""
from __future__ import annotations

import importlib
import logging
import os
from typing import Callable, TypeVar

from .source import Source

log = logging.getLogger("gateway.registry")

_sources: dict[str, type[Source]] = {}
_tools: dict[str, Callable] = {}
_change_listeners: list[Callable[[str, str], None]] = []

T = TypeVar("T")


def register_source(name: str) -> Callable[[type[T]], type[T]]:
    """Class decorator: register a Source implementation under ``name``."""

    def decorator(cls: type[T]) -> type[T]:
        if name in _sources:
            log.warning(
                "registry: source %r re-registered (was %s, now %s)",
                name, _sources[name], cls,
            )
        setattr(cls, "name", name)
        _sources[name] = cls  # type: ignore[assignment]
        _notify_change("source_added", name)
        return cls

    return decorator


def register_tool(name: str) -> Callable[[Callable], Callable]:
    """Function decorator: register a tool handler under ``name``."""

    def decorator(fn: Callable) -> Callable:
        if name in _tools:
            log.warning("registry: tool %r re-registered", name)
        _tools[name] = fn
        _notify_change("tool_added", name)
        return fn

    return decorator


def sources() -> dict[str, type[Source]]:
    """Return a snapshot of registered sources."""
    return dict(_sources)


def tools() -> dict[str, Callable]:
    """Return a snapshot of registered tools."""
    return dict(_tools)


def discover_from_env(var: str = "MCP_GATEWAY_DOMAINS") -> list[str]:
    """Import packages listed in the named env var.

    Packages are imported in order; importing them triggers
    ``@register_*`` decorator calls at module load time.

    Returns the list of successfully imported packages.
    """
    domains = os.environ.get(var, "").strip()
    if not domains:
        return []
    imported: list[str] = []
    for pkg in (d.strip() for d in domains.split(",")):
        if not pkg:
            continue
        try:
            importlib.import_module(pkg)
            imported.append(pkg)
            log.info("registry: discovered domain %r", pkg)
        except Exception as exc:
            log.error("registry: failed to import domain %r: %s", pkg, exc)
    return imported


def on_change(callback: Callable[[str, str], None]) -> None:
    """Register a listener for registry-change events.

    Callback receives ``(event_kind, name)`` — used by the MCP server to
    emit ``notifications/*/list_changed``.
    """
    _change_listeners.append(callback)


def _notify_change(kind: str, name: str) -> None:
    for cb in _change_listeners:
        try:
            cb(kind, name)
        except Exception as exc:
            log.error(
                "registry: listener raised on %s %s: %s", kind, name, exc
            )
