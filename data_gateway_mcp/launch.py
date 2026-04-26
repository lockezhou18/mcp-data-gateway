"""Launch entry point — load credentials, configure CredBox, start server.

Usage::

  python3 -m data_gateway_mcp.launch              # stdio transport
  python3 -m data_gateway_mcp.launch --http       # streamable http on 127.0.0.1:8001
  python3 -m data_gateway_mcp.launch --dry-run    # load creds, print report, exit

No ``.env`` secrets — all credentials resolve via CredBox from Vaultwarden +
Infisical (+ ``env:`` fallback for dev). NATS credentials for the subscribe
pipeline resolve through agentbus's Infisical helper (same pattern agentbus
listeners use), so the plist does not carry the NATS token.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from . import registry
from .credbox import (
    CredBox,
    env_resolver,
    make_gh_cli_resolver,
    make_infisical_resolver,
    make_vault_resolver,
)


def _ensure_nats_url() -> None:
    """Populate ``AGENTBUS_NATS_URL`` via agentbus's Infisical helper if unset.

    Mirrors the per-agent NATS-token pattern agentbus listeners use — the
    plist stays credential-free; the token resolves at process boot from
    Infisical and is held only in this process's env. Set
    ``MCP_GATEWAY_NATS_AGENT`` to your agentbus agent name; defaults to
    ``gateway``.
    """
    log = logging.getLogger("gateway.launch")
    if os.environ.get("AGENTBUS_NATS_URL"):
        return  # explicit override (tests, ops)
    agentbus_path = Path.home() / "agentbus"
    if not agentbus_path.is_dir():
        log.info("launch: ~/agentbus not present; NATS URL resolution skipped")
        return
    sys.path.insert(0, str(agentbus_path))
    try:
        from agentbus.cli import _resolve_nats_url
        agent_name = os.environ.get("MCP_GATEWAY_NATS_AGENT", "gateway")
        url = _resolve_nats_url("nats://localhost:4222", agent_name)
        if url and url != "nats://localhost:4222":
            os.environ["AGENTBUS_NATS_URL"] = url
            log.info(
                "launch: NATS URL resolved via Infisical for agent=%r",
                agent_name,
            )
        else:
            log.info(
                "launch: Infisical lookup for NATS_TOKEN_%s returned no token; "
                "subscribe pipeline will run degraded (auth fail).",
                agent_name.upper(),
            )
    except Exception:
        log.exception("launch: NATS URL resolution failed; continuing without")
    finally:
        try:
            sys.path.remove(str(agentbus_path))
        except ValueError:
            pass


def build_credbox() -> CredBox:
    """Construct a CredBox with the four built-in backend resolvers."""
    box = CredBox()
    box.register_loader("env", env_resolver)
    box.register_loader("vault", make_vault_resolver())
    box.register_loader("infisical", make_infisical_resolver())
    box.register_loader("gh", make_gh_cli_resolver())
    return box


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="data-gateway-mcp")
    parser.add_argument(
        "--http",
        action="store_true",
        help="Run Streamable HTTP transport on 127.0.0.1:8001 (else stdio).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Load credentials, print CredBox report, exit 0.",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("GATEWAY_LOG_LEVEL", "INFO"),
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    log = logging.getLogger("gateway.launch")

    # 0. Resolve NATS URL via agentbus's Infisical helper if not already set.
    #    This is best-effort: failure leaves the gateway in fail-open mode
    #    (subscribe pipeline disabled, reads still work).
    _ensure_nats_url()

    # 1. Discover registered domains via env var
    imported = registry.discover_from_env()
    log.info("launch: imported domains: %s", imported or "(none)")

    # 2. Import built-in meta-sources (always registered)
    try:
        from . import meta  # noqa: F401
    except Exception:
        log.exception("launch: meta-source import failed")

    # 2a. Pre-warm GITHUB_TOKEN from gh CLI resolver if not already set.
    # github.releases hits api.github.com per repo per fetch; unauthenticated
    # is 60/hr (drained quickly by 18 watched repos × occasional agent calls).
    # Authenticated is 5,000/hr. Read from gh's keychain rather than putting
    # the token in the plist, so the env-var lifetime is bounded by the
    # gateway process and the secret never lands on disk.
    # Future: sources can declare required_creds = ["gh:auth-token"] in their
    # required_creds() method to have this injected via SourceContext.
    if not os.environ.get("GITHUB_TOKEN"):
        try:
            # Instantiate the resolver early to pre-warm the token.
            gh_resolver = make_gh_cli_resolver()
            token = gh_resolver("auth-token")
            if token:
                os.environ["GITHUB_TOKEN"] = token
                log.info("launch: GITHUB_TOKEN pre-warmed from gh CLI resolver")
            else:
                log.info("launch: gh CLI resolver unavailable — github.releases will run unauth (60/hr)")
        except Exception as exc:
            log.info("launch: gh CLI resolver skipped (%s) — github.releases unauth", exc)

    # 3. Build CredBox and load all registered sources' credentials
    credbox = build_credbox()
    credbox.load(registry.sources())
    credbox.install_sighup_handler(registry.sources())

    # 3a. Bind credbox into meta so gateway.health reports real availability.
    try:
        from . import meta as _meta
        _meta.bind_credbox(credbox)
    except Exception:
        log.exception("launch: meta.bind_credbox failed (continuing)")

    # 4. Dry-run short-circuit — validate config without starting server
    if args.dry_run:
        print(
            json.dumps(
                {
                    "status": "dry-run",
                    "protocol_version": "2025-11-25",
                    "sources_registered": len(registry.sources()),
                    "tools_registered": len(registry.tools()),
                    "domains_imported": imported,
                    "credbox": credbox.report(),
                },
                indent=2,
            )
        )
        return 0

    # 5. Construct the MCP server (imported lazily — fastmcp is heavy)
    from .mcp import Gateway

    gateway = Gateway(credbox)

    # 5a. Bind the FastMCP app into meta so tools_registered reflects
    #     the actual @app.tool count (not the registry.tools() count).
    try:
        from . import meta as _meta
        _meta.bind_app(gateway.app)
    except Exception:
        log.exception("launch: meta.bind_app failed (continuing)")

    if args.http:
        host = os.environ.get("MCP_HOST", "127.0.0.1")
        port = int(os.environ.get("MCP_PORT", "8001"))
        # Phase 2 #3 — Tailscale exposure guard. If we're binding off
        # 127.0.0.1, MCP_AUTH_REQUIRED must be on. Phase-1 trust boundary
        # was "127.0.0.1 binding"; opening to other interfaces (Tailscale,
        # 0.0.0.0) removes that boundary and forces bearer auth.
        auth_required = os.environ.get("MCP_AUTH_REQUIRED", "").lower() in (
            "1", "true", "yes"
        )
        # Case-insensitive: ``MCP_HOST=LOCALHOST`` should be treated as
        # localhost. Numeric forms (127.0.0.1, ::1) are unaffected by
        # lower(). Whitespace stripped to handle plist quirks.
        non_localhost = host.strip().lower() not in (
            "127.0.0.1", "localhost", "::1"
        )
        if non_localhost and not auth_required:
            log.error(
                "launch: refusing to bind %s without MCP_AUTH_REQUIRED=true. "
                "Non-localhost binding removes the phase-1 trust boundary; "
                "bearer auth must be enforced. Set MCP_AUTH_REQUIRED=true "
                "and provision agents.json before exposing on Tailscale.",
                host,
            )
            return 2
        log.info(
            "launch: starting Streamable HTTP on %s:%d (auth=%s)",
            host, port, "required" if auth_required else "off",
        )
        gateway.run_http(host, port)
    else:
        log.info("launch: starting stdio transport")
        gateway.run_stdio()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
