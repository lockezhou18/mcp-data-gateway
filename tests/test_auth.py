"""Phase 2 #2 — bearer auth + scope ACLs.

Two test layers:

1. **Unit:** scope-grammar matching, token hashing, registry parsing.
2. **Integration:** real subprocess gateway with ``MCP_AUTH_REQUIRED=true``
   and a temp registry file. Each test exercises a scope decision over
   the wire using ``mcp.client.streamable_http``. Adversarial: out-of-scope
   tool/resource/subscribe each return McpError(-32001) cleanly.
"""
from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from pydantic import AnyUrl


pytestmark_unit = pytest.mark.unit


def _nats_reachable(host: str = "localhost", port: int = 4222) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def _resolved_nats_url() -> str:
    if os.environ.get("AGENTBUS_NATS_URL"):
        return os.environ["AGENTBUS_NATS_URL"]
    agentbus_path = Path.home() / "agentbus"
    if not agentbus_path.is_dir():
        return "nats://localhost:4222"
    agent_name = os.environ.get("MCP_GATEWAY_NATS_AGENT", "gateway")
    sys.path.insert(0, str(agentbus_path))
    try:
        from agentbus.cli import _resolve_nats_url
        return _resolve_nats_url("nats://localhost:4222", agent_name)
    finally:
        sys.path.remove(str(agentbus_path))


# ── Unit ──────────────────────────────────────────────────────────────────


def test_scope_matches_wildcard():
    from data_gateway_mcp.auth import _scope_matches
    assert _scope_matches("read:*", "read:source.fin.insider")
    assert _scope_matches("read:source.*", "read:source.fin.insider")
    assert _scope_matches("read:source.fin.*", "read:source.fin.insider")
    assert _scope_matches("read:source.fin.insider", "read:source.fin.insider")


def test_scope_matches_negative():
    from data_gateway_mcp.auth import _scope_matches
    assert not _scope_matches("read:source.fin.insider", "read:source.fin.fomc")
    assert not _scope_matches("write:*", "read:source.x")
    assert not _scope_matches("read:source.fin.*", "read:source.openai.research")


def test_hash_token_is_stable_and_truncated():
    from data_gateway_mcp.auth import hash_token
    h1 = hash_token("hello-world")
    h2 = hash_token("hello-world")
    assert h1 == h2
    assert len(h1) == 32
    assert h1 != hash_token("hello-world!")


def test_required_scope_for_tool():
    from data_gateway_mcp.auth import required_scope_for_tool
    assert required_scope_for_tool("recent", {"source": "fin.insider"}) == "read:source.fin.insider"
    assert required_scope_for_tool("search", {"source": None}) == "read:source.*"
    assert required_scope_for_tool("search", {"source": "x.bookmarks"}) == "read:source.x.bookmarks"
    assert required_scope_for_tool("resolve", {"source": "fin.fomc"}) == "read:source.fin.fomc"
    assert required_scope_for_tool("fresh_pull", {"source": "yfinance.quote"}) == "read:source.yfinance.quote"
    # Unknown tool — caller will reject downstream; auth returns None.
    assert required_scope_for_tool("non_existent", {}) is None


def test_required_scope_for_resource_and_subscribe():
    from data_gateway_mcp.auth import (
        required_scope_for_resource,
        required_scope_for_subscribe,
    )
    assert required_scope_for_resource("source://fin.insider/abc") == "read:source.fin.insider"
    assert required_scope_for_resource("source://fin.insider/") == "read:source.fin.insider"
    assert required_scope_for_resource("https://example.com/") is None
    assert required_scope_for_subscribe("source://fin.insider/") == "subscribe:source.fin.insider"
    assert required_scope_for_subscribe("source://x.timeline/abc") == "subscribe:source.x.timeline"


def test_registry_from_file_roundtrip(tmp_path):
    from data_gateway_mcp.auth import AgentRegistry, hash_token
    p = tmp_path / "agents.json"
    token = secrets.token_hex(16)
    p.write_text(json.dumps({
        "agents": [
            {
                "name": "test-agent",
                "token_hash": hash_token(token),
                "scopes": ["read:source.fin.*", "meta:*"],
            }
        ]
    }))
    reg = AgentRegistry.from_file(p)
    ident = reg.resolve(token)
    assert ident is not None
    assert ident.name == "test-agent"
    assert ident.has_scope("read:source.fin.insider")
    assert not ident.has_scope("read:source.x.timeline")
    assert reg.resolve("wrong-token") is None


def test_local_identity_has_full_scopes():
    from data_gateway_mcp.auth import LOCAL_IDENTITY
    assert LOCAL_IDENTITY.has_scope("read:source.anything")
    assert LOCAL_IDENTITY.has_scope("subscribe:source.fin.fomc")
    assert LOCAL_IDENTITY.has_scope("meta:source.gateway.health")
    # Local identity gets writes too — stdio + missing-auth fall back to
    # local on the same trust boundary as the OS user; agents over HTTP
    # still need explicit write:action.<name> via the registry.
    assert LOCAL_IDENTITY.has_scope("write:action.post_tweet")


def test_scope_matches_segment_boundary():
    """H1 fix — byte-suffix wildcards must NOT over-grant."""
    from data_gateway_mcp.auth import _scope_matches
    # Byte-suffix attempts that should fail closed:
    assert not _scope_matches("read:source.fin*", "read:source.finch.x")
    assert not _scope_matches("read:source.fin*", "read:source.fin")
    assert not _scope_matches("read*", "read:source.x")  # missing colon boundary
    # Proper segment-suffix wildcards should still work:
    assert _scope_matches("read:*", "read:source.fin.insider")
    assert _scope_matches("read:source.*", "read:source.fin.insider")
    assert _scope_matches("read:source.fin.*", "read:source.fin.insider")


def test_meta_source_routes_through_meta_scope():
    """C1 fix — gateway.* sources require meta:*, not read:source.*."""
    from data_gateway_mcp.auth import (
        required_scope_for_tool,
        required_scope_for_resource,
        required_scope_for_subscribe,
        AgentIdentity,
    )
    # Tool calls
    assert required_scope_for_tool("recent", {"source": "gateway.health"}) == "meta:source.gateway.health"
    assert required_scope_for_tool("recent", {"source": "gateway.metrics"}) == "meta:source.gateway.metrics"
    # Reads + subscribes on meta sources
    assert required_scope_for_resource("source://gateway.health/x") == "meta:source.gateway.health"
    assert required_scope_for_subscribe("source://gateway.health/") == "meta:source.gateway.health"
    # Non-meta still uses read:/subscribe:
    assert required_scope_for_tool("recent", {"source": "fin.insider"}) == "read:source.fin.insider"

    # An agent with only meta:* can access meta sources.
    meta_only = AgentIdentity(name="m", scopes=("meta:*",))
    assert meta_only.has_scope("meta:source.gateway.health")
    assert not meta_only.has_scope("read:source.fin.insider")


# ── Integration: live gateway with MCP_AUTH_REQUIRED=true ──────────────────


def _spawn_auth_gateway(tmp_path: Path, port: int, agents: list[dict]) -> subprocess.Popen:
    """Spawn a gateway with auth enforced + a temp registry file.

    Returns the live process; caller must terminate.
    """
    repo_root = Path(__file__).resolve().parents[1]
    venv_python = repo_root / ".venv" / "bin" / "python"
    if not venv_python.exists():
        pytest.skip(f"venv not present at {venv_python}")

    info_intel = Path("/nonexistent/path")
    fin_engine = Path("/nonexistent/path2")
    env = os.environ.copy()
    env["PYTHONPATH"] = ":".join(
        [str(repo_root)]
        + ([str(info_intel)] if info_intel.is_dir() else [])
        + ([str(fin_engine)] if fin_engine.is_dir() else [])
    )
    domains = []
    if info_intel.is_dir():
        domains.append()
    if fin_engine.is_dir():
        domains.append()
    env["MCP_GATEWAY_DOMAINS"] = ",".join(domains)
    env["MCP_HOST"] = "127.0.0.1"
    env["MCP_PORT"] = str(port)
    env["GATEWAY_LOG_LEVEL"] = "INFO"
    env["MCP_AUTH_REQUIRED"] = "true"

    registry_path = tmp_path / "agents.json"
    registry_path.write_text(json.dumps({"agents": agents}))
    env["MCP_AGENTS_REGISTRY_PATH"] = str(registry_path)

    if _nats_reachable():
        env["AGENTBUS_NATS_URL"] = _resolved_nats_url()

    proc = subprocess.Popen(
        [str(venv_python), "-m", "data_gateway_mcp.launch", "--http"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        cwd=str(repo_root),
    )

    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return proc
        except OSError:
            time.sleep(0.2)
    proc.kill()
    stderr = proc.stderr.read().decode(errors="replace")[:1500] if proc.stderr else ""
    pytest.fail(f"auth gateway did not bind port {port}\n{stderr}")


def _http_client(url: str, token: str | None = None):
    from mcp.client.streamable_http import streamablehttp_client
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return streamablehttp_client(url, headers=headers)


def _tool_error_text(result) -> str:
    """Extract the error message from a CallToolResult with isError=True."""
    for c in (result.content or []):
        text = getattr(c, "text", None)
        if text:
            return text
    return ""


@pytest.mark.acceptance
@pytest.mark.asyncio
async def test_auth_required_missing_header_blocks_recent(tmp_path):
    """No Authorization → tool result with isError=True + missing_token."""
    from mcp.client.session import ClientSession

    from data_gateway_mcp.auth import hash_token

    token = secrets.token_hex(16)
    proc = _spawn_auth_gateway(tmp_path, port=8021, agents=[
        {"name": "a", "token_hash": hash_token(token), "scopes": ["read:*"]}
    ])
    try:
        url = "http://127.0.0.1:8021/mcp"
        async with _http_client(url) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(
                    "recent", {"source": "fin.insider", "n": 1}
                )
                assert result.isError, "expected isError=True"
                err = _tool_error_text(result)
                assert "missing_token" in err, f"unexpected error: {err}"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


@pytest.mark.acceptance
@pytest.mark.asyncio
async def test_auth_bad_token_blocks(tmp_path):
    """Bogus bearer token → isError=True + invalid_token."""
    from mcp.client.session import ClientSession

    from data_gateway_mcp.auth import hash_token

    token = secrets.token_hex(16)
    proc = _spawn_auth_gateway(tmp_path, port=8022, agents=[
        {"name": "a", "token_hash": hash_token(token), "scopes": ["read:*"]}
    ])
    try:
        url = "http://127.0.0.1:8022/mcp"
        async with _http_client(url, token="not-a-real-token") as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(
                    "recent", {"source": "fin.insider", "n": 1}
                )
                assert result.isError
                err = _tool_error_text(result)
                assert "invalid_token" in err, f"unexpected error: {err}"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


@pytest.mark.acceptance
@pytest.mark.asyncio
async def test_auth_valid_token_in_scope_passes_auth_layer(tmp_path):
    """Valid token + scoped tool call → auth layer passes.

    We don't assert on downstream success because the test subprocess
    may not have credentials for the source; we only assert that *if*
    the result is an error, it's not an auth-layer error. Auth's job
    is to gate, not to fetch.
    """
    from mcp.client.session import ClientSession

    from data_gateway_mcp.auth import hash_token

    token = secrets.token_hex(16)
    proc = _spawn_auth_gateway(tmp_path, port=8023, agents=[
        {"name": "a", "token_hash": hash_token(token),
         "scopes": ["read:source.fin.*", "meta:*"]}
    ])
    try:
        url = "http://127.0.0.1:8023/mcp"
        async with _http_client(url, token=token) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(
                    "recent", {"source": "fin.insider", "n": 1}
                )
                # If it failed, must NOT be an auth error.
                if result.isError:
                    err = _tool_error_text(result)
                    for keyword in ("missing_token", "invalid_token", "forbidden"):
                        assert keyword not in err, (
                            f"auth layer mistakenly fired for valid scoped call: {err}"
                        )
    finally:
        proc.terminate()
        proc.wait(timeout=5)


@pytest.mark.acceptance
@pytest.mark.asyncio
async def test_auth_valid_token_out_of_scope_forbidden(tmp_path):
    """Valid token + tool call outside granted scope → isError + forbidden."""
    from mcp.client.session import ClientSession

    from data_gateway_mcp.auth import hash_token

    token = secrets.token_hex(16)
    proc = _spawn_auth_gateway(tmp_path, port=8024, agents=[
        {"name": "narrow", "token_hash": hash_token(token),
         "scopes": ["read:source.fin.insider"]}  # only fin.insider, nothing else
    ])
    try:
        url = "http://127.0.0.1:8024/mcp"
        async with _http_client(url, token=token) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                # Out-of-scope: x.timeline.
                result = await session.call_tool(
                    "recent", {"source": "x.timeline", "n": 1}
                )
                assert result.isError
                err = _tool_error_text(result)
                assert "forbidden" in err, f"unexpected error: {err}"
                assert "read:source.x.timeline" in err, f"unexpected error: {err}"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_stdio_auth_required_does_not_deny(monkeypatch):
    """H3 fix — stdio (no HTTP context) gets LOCAL_IDENTITY even when auth required."""
    from data_gateway_mcp import auth as auth_mod
    from data_gateway_mcp.auth import _resolve_identity, AgentRegistry, LOCAL_IDENTITY

    monkeypatch.setenv("MCP_AUTH_REQUIRED", "true")
    # Force "no HTTP context" path — stdio behaves this way naturally.
    monkeypatch.setattr(auth_mod, "_has_http_context", lambda: False)

    reg = AgentRegistry()  # empty
    ident = _resolve_identity(reg)
    assert ident is LOCAL_IDENTITY, f"stdio identity should be LOCAL, got {ident}"


def test_http_auth_required_does_deny(monkeypatch):
    """Counter-test to H3 — HTTP context + auth required + no token = deny."""
    from data_gateway_mcp import auth as auth_mod
    from data_gateway_mcp.auth import _resolve_identity, AgentRegistry
    from mcp.shared.exceptions import McpError

    monkeypatch.setenv("MCP_AUTH_REQUIRED", "true")
    monkeypatch.setattr(auth_mod, "_has_http_context", lambda: True)
    monkeypatch.setattr(auth_mod, "_extract_token", lambda: None)

    reg = AgentRegistry()
    with pytest.raises(McpError) as exc:
        _resolve_identity(reg)
    assert exc.value.error.code == -32001
    assert "missing_token" in exc.value.error.message


def test_token_hash_collision_warns(tmp_path, caplog):
    """M4 fix — duplicate token_hash entries warn, last write wins."""
    import logging
    from data_gateway_mcp.auth import AgentRegistry, hash_token

    p = tmp_path / "agents.json"
    p.write_text(json.dumps({
        "agents": [
            {"name": "alice", "token_hash": hash_token("samehash"), "scopes": ["read:*"]},
            {"name": "bob",   "token_hash": hash_token("samehash"), "scopes": ["meta:*"]},
        ]
    }))
    with caplog.at_level(logging.WARNING, logger="gateway.auth"):
        reg = AgentRegistry.from_file(p)
    assert reg.resolve("samehash").name == "bob"
    msgs = [r.getMessage() for r in caplog.records if r.name == "gateway.auth"]
    assert any("collision" in m for m in msgs), f"expected collision warning, got: {msgs}"


def test_empty_registry_with_auth_required_warns(tmp_path, caplog, monkeypatch):
    """H2 fix — auth required + empty registry surfaces a startup WARN.

    Three paths must surface the warning: file exists but empty,
    file missing entirely, file present but unparseable.
    """
    import logging
    from data_gateway_mcp.auth import AgentRegistry

    monkeypatch.setenv("MCP_AUTH_REQUIRED", "true")

    def _warns_about_empty(reg_path: Path) -> bool:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="gateway.auth"):
            AgentRegistry.from_file(reg_path)
        return any(
            "registry is empty" in r.getMessage()
            and "every authenticated request" in r.getMessage()
            for r in caplog.records if r.name == "gateway.auth"
        )

    # Path 1: exists but empty
    p1 = tmp_path / "empty.json"
    p1.write_text(json.dumps({"agents": []}))
    assert _warns_about_empty(p1)

    # Path 2: missing file
    p2 = tmp_path / "does-not-exist.json"
    assert _warns_about_empty(p2)

    # Path 3: malformed
    p3 = tmp_path / "broken.json"
    p3.write_text("{not-json")
    assert _warns_about_empty(p3)


@pytest.mark.parametrize("host", ["LOCALHOST", "Localhost", " localhost ", "127.0.0.1"])
def test_launch_accepts_case_insensitive_localhost_without_auth(tmp_path, host):
    """QA3 fix — `MCP_HOST=LOCALHOST` must be treated as localhost.

    Originally case-sensitive; uppercase tripped the Tailscale guard.
    All localhost variants (case + whitespace) should bind without
    requiring auth.
    """
    repo_root = Path(__file__).resolve().parents[1]
    venv_python = repo_root / ".venv" / "bin" / "python"
    if not venv_python.exists():
        pytest.skip(f"venv not present at {venv_python}")

    info_intel = Path("/nonexistent/path")
    fin_engine = Path("/nonexistent/path2")
    env = os.environ.copy()
    env["PYTHONPATH"] = ":".join(
        [str(repo_root)]
        + ([str(info_intel)] if info_intel.is_dir() else [])
        + ([str(fin_engine)] if fin_engine.is_dir() else [])
    )
    env["MCP_GATEWAY_DOMAINS"] = ""
    env["MCP_HOST"] = host
    env["MCP_PORT"] = "8017"
    env.pop("MCP_AUTH_REQUIRED", None)

    proc = subprocess.Popen(
        [str(venv_python), "-m", "data_gateway_mcp.launch", "--http"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        cwd=str(repo_root),
    )
    try:
        # The guard should NOT fire — gateway should bind. We don't need
        # to verify the bind itself; we only need to confirm exit != 2
        # within a short window. If it bound, it'll keep running until
        # we kill it.
        time.sleep(2.5)
        # If still running, the guard didn't fire (good).
        if proc.poll() is None:
            return  # success
        # If it exited, exit code 2 = guard fired (bad)
        if proc.returncode == 2:
            stderr = proc.stderr.read().decode(errors="replace")[:500] if proc.stderr else ""
            pytest.fail(
                f"guard fired on host={host!r} (should have been treated as localhost)\n{stderr}"
            )
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_launch_refuses_non_localhost_without_auth(tmp_path):
    """Phase 2 #3 guard — refusing to bind 0.0.0.0 without MCP_AUTH_REQUIRED."""
    repo_root = Path(__file__).resolve().parents[1]
    venv_python = repo_root / ".venv" / "bin" / "python"
    if not venv_python.exists():
        pytest.skip(f"venv not present at {venv_python}")

    info_intel = Path("/nonexistent/path")
    fin_engine = Path("/nonexistent/path2")
    env = os.environ.copy()
    env["PYTHONPATH"] = ":".join(
        [str(repo_root)]
        + ([str(info_intel)] if info_intel.is_dir() else [])
        + ([str(fin_engine)] if fin_engine.is_dir() else [])
    )
    env["MCP_GATEWAY_DOMAINS"] = ""
    env["MCP_HOST"] = "0.0.0.0"
    env["MCP_PORT"] = "8016"
    # Deliberately NOT setting MCP_AUTH_REQUIRED.
    env.pop("MCP_AUTH_REQUIRED", None)

    proc = subprocess.run(
        [str(venv_python), "-m", "data_gateway_mcp.launch", "--http"],
        env=env,
        capture_output=True,
        timeout=15,
    )
    assert proc.returncode == 2, f"expected exit 2, got {proc.returncode}"
    combined = proc.stderr.decode() + proc.stdout.decode()
    assert "refusing to bind" in combined.lower(), (
        f"missing guard message in output: {combined[-500:]}"
    )


@pytest.mark.acceptance
@pytest.mark.asyncio
@pytest.mark.skipif(not _nats_reachable(), reason="NATS server not reachable on localhost:4222")
async def test_auth_subscribe_scope_enforced(tmp_path):
    """Valid token; granted read:* but not subscribe:* → subscribe forbidden."""
    from mcp.client.session import ClientSession
    from mcp.shared.exceptions import McpError

    from data_gateway_mcp.auth import hash_token

    token = secrets.token_hex(16)
    proc = _spawn_auth_gateway(tmp_path, port=8025, agents=[
        {"name": "read-only", "token_hash": hash_token(token),
         "scopes": ["read:*", "meta:*"]}  # no subscribe
    ])
    try:
        url = "http://127.0.0.1:8025/mcp"
        async with _http_client(url, token=token) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                # Reads work.
                await session.call_tool("recent", {"source": "fin.insider", "n": 1})
                # Subscribe blocked.
                with pytest.raises(McpError) as exc:
                    await session.subscribe_resource(AnyUrl("source://fin.insider/"))
                assert exc.value.error.code == -32001
                assert "subscribe:source.fin.insider" in exc.value.error.message
    finally:
        proc.terminate()
        proc.wait(timeout=5)
