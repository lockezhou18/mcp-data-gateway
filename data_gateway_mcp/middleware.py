"""Middleware chain — decorator framework for cross-cutting concerns.

Middleware wrap tool handlers. Stacked decorators apply in order:
lower order runs first (outermost in the call chain).

Recommended order bands:

    10 — auth / identity
    30 — rate_limit
    50 — cache
    70 — audit
    90 — retry

See ``docs/EXTENDING.md`` §3 for how to add a new middleware.
"""
from __future__ import annotations

import logging
from typing import Any, Callable

log = logging.getLogger("gateway.middleware")

Handler = Callable[..., Any]
Middleware = Callable[[Handler], Handler]

_middleware: list[tuple[int, str, Middleware]] = []


def register_middleware(
    order: int, name: str | None = None
) -> Callable[[Middleware], Middleware]:
    """Decorator to register a middleware at the given order band."""

    def decorator(fn: Middleware) -> Middleware:
        resolved_name = name or fn.__name__
        _middleware.append((order, resolved_name, fn))
        _middleware.sort(key=lambda t: t[0])
        log.info(
            "middleware: registered %s @ order %d", resolved_name, order
        )
        return fn

    return decorator


def apply_chain(handler: Handler) -> Handler:
    """Wrap ``handler`` in all registered middleware.

    Lowest order runs first (outermost). The returned callable has the
    same signature as ``handler``.
    """
    wrapped = handler
    for _order, _name, mw in reversed(_middleware):
        wrapped = mw(wrapped)
    return wrapped


def list_middleware() -> list[tuple[int, str]]:
    """Snapshot of currently-registered middleware, for diagnostics."""
    return [(order, name) for order, name, _ in _middleware]


# Default middleware ──────────────────────────────────────────────────────────


@register_middleware(order=70, name="audit")
def audit(handler: Handler) -> Handler:
    """Audit middleware — structured log per tool call.

    Phase 1: logs to stdlib logging. Phase 2: writes to ``gateway.audit``
    meta-source as Items.
    """

    def wrapped(*args, **kwargs):
        tool_name = kwargs.get("_tool_name", "?")
        try:
            result = handler(*args, **kwargs)
            log.info("audit: tool=%s outcome=ok", tool_name)
            return result
        except Exception as exc:
            log.info(
                "audit: tool=%s outcome=error error_type=%s",
                tool_name,
                type(exc).__name__,
            )
            raise

    return wrapped
