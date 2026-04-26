"""Phase 2 #2 — bearer auth + scope ACLs for the MCP gateway.

Architecture
------------

Two concepts: **identity** (who is calling) and **scope** (what they may do).

Identity is established at the HTTP boundary by reading
``Authorization: Bearer <token>``. The token is hashed (SHA-256, truncated
to 32 hex chars) and looked up in an in-process registry that's loaded
once at gateway boot from ``~/.config/data-gateway/agents.json``.

Scope is checked at the MCP protocol layer via a ``Middleware``
(``BearerAuthMiddleware``) that hooks ``on_call_tool``,
``on_read_resource``, and the subscribe / unsubscribe paths. The middleware
derives the *required* scope from the request (e.g., ``recent({source:
"fin.insider"})`` → ``read:source.fin.insider``) and checks it against the
agent's *granted* scopes (e.g., ``read:*``).

Stdio sessions and missing-Authorization HTTP requests get the
``local`` identity with full scopes — *unless* ``MCP_AUTH_REQUIRED=true``
is set, in which case missing/invalid auth returns ``unauthorized``.
Default is OFF so existing local clients keep working; turn ON before
Tailscale exposure (phase 2 #3).

Scope grammar
-------------

::

    read:source.<name>         # recent / search / fresh_pull / resolve / read for that source
    read:source.*              # wildcard (any non-meta source)
    subscribe:source.<name>    # resources/subscribe for that source
    subscribe:source.*         # wildcard
    meta:source.<name>         # access to meta sources (gateway.health, gateway.metrics)
    meta:*                     # all meta sources
    write:action.<name>        # phase-4 placeholder, not enforced yet
    write:action.*             # phase-4 placeholder

Wildcards (`*`) are accepted only at *segment boundaries* — i.e. ``read:*``,
``read:source.*``, ``read:source.fin.*`` are valid; ``read:source.fin*``
is not (would over-grant ``read:source.finch.x``).

Discovery (``tools/list``, ``resources/list``, ``resources/templates/list``,
``initialize``) is always open — agents need to see what's available
before they can ask for the right scopes.

A request requires *at least one* matching granted scope.

Registry file shape
-------------------

``~/.config/data-gateway/agents.json``::

    {
      "agents": [
        {
          "name": "luke",
          "token_hash": "abcd1234...",   # sha256(token)[:32]
          "scopes": ["read:source.x.*", "subscribe:source.x.*", "meta:*"]
        },
        ...
      ]
    }

The plaintext token never lives on disk. Issuance is via
``data_gateway_mcp.cli issue_token`` (TBD; manual JSON edit for spike).
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("gateway.auth")

DEFAULT_REGISTRY_PATH = Path.home() / ".config" / "data-gateway" / "agents.json"
HEADER_NAME = "authorization"
LOCAL_IDENTITY_NAME = "local"
# Local identity (stdio + missing-Authorization-on-localhost) gets every
# scope including ``write:*``. The trust boundary is the OS user — anyone
# who can reach the stdio pipe or 127.0.0.1 is already the gateway owner,
# so a separate bearer-auth gate would be theatre. Remote agents over a
# VPN or Tailscale must hold ``write:action.<name>``.
LOCAL_IDENTITY_SCOPES = ("read:*", "subscribe:*", "meta:*", "write:*")


# ── Identity ─────────────────────────────────────────────────────────────────


@dataclasses.dataclass(frozen=True)
class AgentIdentity:
    name: str
    scopes: tuple[str, ...]
    is_local: bool = False

    def has_scope(self, required: str) -> bool:
        return any(_scope_matches(granted, required) for granted in self.scopes)


LOCAL_IDENTITY = AgentIdentity(
    name=LOCAL_IDENTITY_NAME,
    scopes=LOCAL_IDENTITY_SCOPES,
    is_local=True,
)


def _scope_matches(granted: str, required: str) -> bool:
    """Wildcard match — segment-boundary, NOT byte-suffix.

    Granted scopes ending in ``*`` are accepted only when the character
    *before* the ``*`` is ``.`` or ``:`` — i.e. ``read:*``, ``read:source.*``,
    ``read:source.fin.*``. This rejects byte-suffix overreach where, e.g.,
    ``read:source.fin*`` would otherwise match ``read:source.finch`` and
    ``read:source.fin`` itself. Operators copy-pasting prefix wildcards
    are the most likely source of accidental over-grant; constraining at
    the matcher layer is fail-closed.

    Examples::

        _scope_matches("read:*", "read:source.fin.insider")      → True
        _scope_matches("read:source.*", "read:source.fin.insider") → True
        _scope_matches("read:source.fin.*", "read:source.fin.insider") → True
        _scope_matches("read:source.fin.insider", "read:source.fin.insider") → True
        _scope_matches("read:source.fin.insider", "read:source.fin.fomc") → False
        _scope_matches("write:*", "read:source.x") → False
        _scope_matches("read:source.fin*", "read:source.finch.x") → False  # not segment boundary
        _scope_matches("read:source.fin*", "read:source.fin")     → False  # ditto
    """
    if granted == required:
        return True
    if granted.endswith("*"):
        prefix = granted[:-1]
        # Segment boundary: the char immediately before * must be . or :
        if not prefix or prefix[-1] not in (".", ":"):
            return False
        if required.startswith(prefix):
            return True
    return False


def hash_token(token: str) -> str:
    """SHA-256 of ``token``, truncated to 32 hex chars (16 bytes ≈ 128 bits)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]


# ── Registry ─────────────────────────────────────────────────────────────────


@dataclasses.dataclass
class AgentRegistry:
    """Maps token-hash → AgentIdentity. Loaded once at boot.

    SIGHUP-triggered reload is a backlog item; for now, agent additions /
    revocations require a gateway restart. ``data-gateway-mcp.watchdog``
    handles that within ~30s of a kickstart -k.
    """

    by_hash: dict[str, AgentIdentity] = dataclasses.field(default_factory=dict)

    @classmethod
    def from_file(cls, path: Path) -> "AgentRegistry":
        registry = cls()
        if not path.exists():
            log.info(
                "auth: no registry at %s; only local identity will resolve",
                path,
            )
        else:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                log.exception("auth: failed to parse %s; treating as empty", path)
                data = {}
            for entry in data.get("agents", []):
                try:
                    ident = AgentIdentity(
                        name=str(entry["name"]),
                        scopes=tuple(entry.get("scopes", [])),
                    )
                    token_hash = str(entry["token_hash"]).strip().lower()
                except Exception:
                    log.warning("auth: skipping malformed entry: %r", entry)
                    continue
                existing = registry.by_hash.get(token_hash)
                if existing is not None and existing.name != ident.name:
                    log.warning(
                        "auth: token_hash collision — %r overwriting %r "
                        "(check agents.json for duplicate token_hash entries)",
                        ident.name, existing.name,
                    )
                registry.by_hash[token_hash] = ident
            log.info("auth: loaded %d agent(s) from %s", len(registry.by_hash), path)

        # Single convergence point for the operational warning — fires on
        # missing-file, parse-error, and explicit-empty paths uniformly.
        if _is_auth_required() and not registry.by_hash:
            log.warning(
                "auth: MCP_AUTH_REQUIRED=true but agent registry is empty — "
                "every authenticated request will be denied. Provision "
                "agents.json before exposing the gateway off localhost."
            )
        return registry

    def resolve(self, token: str) -> Optional[AgentIdentity]:
        return self.by_hash.get(hash_token(token))


# ── Required-scope derivation ────────────────────────────────────────────────


def _is_meta_source(source: str) -> bool:
    """Sources whose access is gated by ``meta:*`` rather than ``read:*``.

    Today: anything in the ``gateway.*`` namespace (gateway.health,
    gateway.metrics). Operators provisioning agents use ``meta:*`` to
    grant diagnostic visibility without having to enumerate each meta
    source. New meta sources added by ``meta.py`` automatically inherit
    the same gating because the prefix is what's checked.
    """
    return source.startswith("gateway.")


def _scope_for_source(source: str, kind: str) -> str:
    """Map ``(source, kind)`` to the required scope.

    ``kind`` is ``"read"`` or ``"subscribe"``. Meta sources route through
    the ``meta:*`` namespace; everything else uses ``<kind>:source.<name>``.
    """
    if _is_meta_source(source):
        return f"meta:source.{source}"
    return f"{kind}:source.{source}"


def required_scope_for_tool(tool: str, args: dict | None) -> Optional[str]:
    """Return the scope a tool call requires, or None for always-allowed."""
    args = args or {}
    if tool in ("recent", "search", "resolve", "fresh_pull"):
        source = args.get("source")
        if source:
            return _scope_for_source(source, "read")
        return "read:source.*"  # cross-source search is wildcard
    return None  # unknown tool — caller will reject anyway


def required_scope_for_resource(uri: str) -> Optional[str]:
    """Return the scope a resources/read requires."""
    if not uri.startswith("source://"):
        return None
    rest = uri[len("source://"):]
    name = rest.split("/", 1)[0] if "/" in rest else rest
    if not name:
        return None
    return _scope_for_source(name, "read")


def required_scope_for_subscribe(uri: str) -> Optional[str]:
    """Return the scope a resources/subscribe requires."""
    if not uri.startswith("source://"):
        return None
    rest = uri[len("source://"):]
    name = rest.split("/", 1)[0] if "/" in rest else rest
    if not name:
        return None
    return _scope_for_source(name, "subscribe")


# ── Middleware ───────────────────────────────────────────────────────────────


def _is_auth_required() -> bool:
    """True if MCP_AUTH_REQUIRED env var is truthy (default OFF for compat)."""
    return os.environ.get("MCP_AUTH_REQUIRED", "").lower() in ("1", "true", "yes")


def _has_http_context() -> bool:
    """True iff we're handling an HTTP request right now.

    Used to make auth transport-aware: stdio sessions have no HTTP
    request context, and ``MCP_AUTH_REQUIRED`` is HTTP-only — we never
    deny a stdio caller, because stdio is process-piped and the trust
    boundary is the OS user, not a bearer token.

    Without this, turning on MCP_AUTH_REQUIRED for the HTTP/Tailscale
    side would silently break Claude Code's stdio integration.
    """
    try:
        from fastmcp.server.dependencies import get_http_request
        get_http_request()
        return True
    except Exception:
        return False


def _extract_token() -> Optional[str]:
    """Pull bearer token from current HTTP request, if any.

    Stdio sessions or missing-header HTTP return None.

    Implementation note: fastmcp's ``get_http_headers()`` excludes the
    ``authorization`` header by default to prevent accidental forwarding
    to downstream services; we opt back in via ``include={"authorization"}``
    because we *are* the authorization boundary here.
    """
    try:
        from fastmcp.server.dependencies import get_http_headers
        headers = get_http_headers(include={"authorization"})
    except Exception:
        return None
    if not headers:
        return None
    # get_http_headers normalizes names to lowercase.
    auth = headers.get(HEADER_NAME)
    if not auth:
        return None
    auth = auth.strip()
    if not auth.lower().startswith("bearer "):
        return None
    return auth[7:].strip() or None


def _resolve_identity(registry: AgentRegistry) -> AgentIdentity:
    """Resolve the identity for the current request.

    Order:
    1. Stdio (no HTTP context) → ``LOCAL_IDENTITY`` regardless of
       ``MCP_AUTH_REQUIRED``. Stdio is process-piped; trust boundary is
       the OS user, not a bearer token.
    2. HTTP with ``Authorization: Bearer <token>`` valid → that identity.
    3. HTTP with ``Authorization`` present but invalid → unauthorized.
    4. HTTP without Authorization:
       - ``MCP_AUTH_REQUIRED=true`` → unauthorized.
       - else → ``LOCAL_IDENTITY``.
    """
    if not _has_http_context():
        return LOCAL_IDENTITY
    token = _extract_token()
    if token is not None:
        ident = registry.resolve(token)
        if ident is None:
            _raise_unauthorized("invalid_token: bearer token not recognized")
        return ident
    if _is_auth_required():
        _raise_unauthorized("missing_token: Authorization header required")
    return LOCAL_IDENTITY


def _raise_unauthorized(message: str):
    from mcp.shared.exceptions import McpError
    from mcp.types import ErrorData
    # JSON-RPC code -32001 is the Anthropic/MCP convention for "request
    # rejected by server policy" (custom server-defined error codes start
    # at -32000). Pairs cleanly with our existing -32602 for invalid params.
    raise McpError(ErrorData(code=-32001, message=message))


def _raise_forbidden(required_scope: str, identity: AgentIdentity):
    from mcp.shared.exceptions import McpError
    from mcp.types import ErrorData
    raise McpError(ErrorData(
        code=-32001,
        message=(
            f"forbidden: agent {identity.name!r} lacks scope "
            f"{required_scope!r} (granted: {sorted(identity.scopes)})"
        ),
    ))


# Lazy import — Middleware base lives in fastmcp.
def make_bearer_auth_middleware(registry: AgentRegistry):
    from fastmcp.server.middleware import Middleware

    class BearerAuthMiddleware(Middleware):
        async def on_call_tool(self, context, call_next):
            ident = _resolve_identity(registry)
            # context.message IS CallToolRequestParams (not a wrapper).
            tool = context.message.name
            args = context.message.arguments or {}
            scope = required_scope_for_tool(tool, args) if tool else None
            if scope and not ident.has_scope(scope):
                _raise_forbidden(scope, ident)
            return await call_next(context)

        async def on_read_resource(self, context, call_next):
            ident = _resolve_identity(registry)
            # context.message IS ReadResourceRequestParams.
            uri = getattr(context.message, "uri", None)
            scope = required_scope_for_resource(str(uri)) if uri else None
            if scope and not ident.has_scope(scope):
                _raise_forbidden(scope, ident)
            return await call_next(context)

        # Subscribe / unsubscribe aren't dispatched through fastmcp's
        # Middleware base — those go through the lowlevel server's request
        # handlers we wired in mcp.py. The check there pulls identity via
        # _resolve_identity and required_scope_for_subscribe directly.

    return BearerAuthMiddleware()


# ── Public hook for the lowlevel subscribe handler ───────────────────────────


def authorize_subscribe(registry: AgentRegistry, uri: str) -> None:
    """Raise McpError if the current caller can't subscribe to ``uri``.

    Called from the subscribe_resource handler in mcp.py; identity
    resolution mirrors the Middleware path (HTTP header + env gate).
    """
    ident = _resolve_identity(registry)
    scope = required_scope_for_subscribe(uri)
    if scope and not ident.has_scope(scope):
        _raise_forbidden(scope, ident)
