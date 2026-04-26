"""Shared pytest fixtures for mcp-data-gateway tests."""
from __future__ import annotations

import os
import socket
import subprocess
import time
from pathlib import Path

import pytest


def _wait_for_port(host: str, port: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1):
                return True
        except (OSError, socket.timeout):
            time.sleep(0.3)
    return False


@pytest.fixture(scope="session")
def live_gateway() -> dict:
    """Spawn a real gateway subprocess + clean up on session teardown.

    Returns ``{"url": "...", "host": "...", "port": ..., "proc": Popen}``.
    Skips the test if the venv isn't present (acceptance tests only).

    Set ``MCP_GATEWAY_DOMAINS`` in your environment to register source
    domains (e.g. ``myapp.sources``). Without it, only meta sources
    (gateway.health, gateway.metrics) are available.
    """
    repo_root = Path(__file__).resolve().parents[1]
    venv_python = repo_root / ".venv" / "bin" / "python"
    if not venv_python.exists():
        pytest.skip(f"venv not present at {venv_python}")

    env = os.environ.copy()
    env.setdefault("PYTHONPATH", str(repo_root))

    host = "127.0.0.1"
    port = 8002  # distinct from default 8001 to avoid collision
    env["MCP_HOST"] = host
    env["MCP_PORT"] = str(port)
    env["GATEWAY_LOG_LEVEL"] = "WARNING"

    proc = subprocess.Popen(
        [str(venv_python), "-m", "data_gateway_mcp.launch", "--http"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        cwd=str(repo_root),
    )

    if not _wait_for_port(host, port, timeout=15.0):
        proc.kill()
        stderr = proc.stderr.read().decode(errors="replace")[:1000] if proc.stderr else ""
        pytest.fail(f"gateway did not bind {host}:{port} within 15s\n{stderr}")

    url = f"http://{host}:{port}/mcp"

    yield {"url": url, "host": host, "port": port, "proc": proc}

    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
