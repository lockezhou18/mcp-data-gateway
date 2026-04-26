"""Fallback MCP server — reads signals.jsonl directly, no gateway needed.

Three tools:

  - ``read_signals(source?, since?, limit)`` — return last ``limit`` raw
    signal lines, optionally filtered by source name and a ``since``
    ISO 8601 lower bound on ``created_at``.
  - ``signals_summary()`` — quick health: file size, line count, last
    modified, distinct sources observed.
  - ``available_sources()`` — distinct ``source`` values in the file
    (so agents can discover what's actually been ingested even if the
    main gateway is offline).

Configure the JSONL path via the ``READ_SIGNALS_DIRECT_PATH`` env var.
Defaults to ``~/signals/signals.jsonl``.

Run independently:

  python3 -m read_signals_direct.server                 # stdio
  python3 -m read_signals_direct.server --http          # http on :8005
"""
from __future__ import annotations

import argparse
import json
import logging
import os
from collections import Counter
from pathlib import Path
from typing import Annotated, Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

DEFAULT_SIGNALS_PATH = str(Path.home() / "signals" / "signals.jsonl")
SIGNALS_PATH = Path(
    os.environ.get("READ_SIGNALS_DIRECT_PATH", DEFAULT_SIGNALS_PATH)
)

log = logging.getLogger("read_signals_direct")


def _iter_lines() -> list[str]:
    """Read all lines from signals.jsonl. Returns empty list if file missing."""
    if not SIGNALS_PATH.exists():
        return []
    try:
        return SIGNALS_PATH.read_text(errors="replace").splitlines()
    except Exception as exc:
        log.error("read_signals_direct: failed to read %s: %s", SIGNALS_PATH, exc)
        return []


def _parse_lines(lines: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out


def build_app() -> FastMCP:
    app = FastMCP(
        name="read-signals-direct",
        instructions=(
            "Fallback signal reader. Use when the main data-gateway-mcp "
            "is unavailable. Reads signals.jsonl on NAS directly. "
            "No credentials, no live-source pulls — historical only."
        ),
    )

    @app.tool(
        name="read_signals",
        description=(
            "Return the most recent N raw signal lines from signals.jsonl. "
            "Optionally filter by source name and a `since` ISO 8601 lower "
            "bound on created_at. Each returned record is the raw JSON dict "
            "as written to the log — schema follows the intel platform's "
            "Signal envelope (NOT data-gateway-mcp's Item shape)."
        ),
    )
    def read_signals(
        source: Annotated[
            str | None,
            Field(default=None, description="Optional source filter, e.g. 'fin.fomc'"),
        ] = None,
        since: Annotated[
            str | None,
            Field(default=None, description="ISO 8601 lower bound on created_at"),
        ] = None,
        limit: Annotated[
            int,
            Field(ge=1, le=10000, description="Max records to return (1–10000)"),
        ] = 100,
    ) -> dict:
        if not SIGNALS_PATH.exists():
            raise ToolError(
                f"signals_path_unreachable: {SIGNALS_PATH} not present "
                "(NAS unmounted? config wrong?)"
            )
        records = _parse_lines(_iter_lines())
        filtered: list[dict[str, Any]] = []
        for r in records:
            if source and r.get("source") != source:
                continue
            if since and (r.get("created_at") or "") < since:
                continue
            filtered.append(r)
        # Newest first; signals.jsonl is append-only so reverse the window.
        filtered.reverse()
        return {"records": filtered[:limit], "total_matching": len(filtered)}

    @app.tool(
        name="signals_summary",
        description=(
            "Quick health snapshot of signals.jsonl: file size, line count, "
            "last modified, distinct source counts. Useful when the main "
            "gateway is down and you need to know what historical data is "
            "still accessible."
        ),
    )
    def signals_summary() -> dict:
        if not SIGNALS_PATH.exists():
            raise ToolError(
                f"signals_path_unreachable: {SIGNALS_PATH} not present"
            )
        st = SIGNALS_PATH.stat()
        records = _parse_lines(_iter_lines())
        per_source: Counter = Counter(r.get("source", "?") for r in records)
        return {
            "path": str(SIGNALS_PATH),
            "size_bytes": st.st_size,
            "line_count": len(records),
            "last_modified_unix": int(st.st_mtime),
            "per_source_counts": dict(per_source.most_common()),
        }

    @app.tool(
        name="available_sources",
        description=(
            "Return the distinct source names observed in signals.jsonl. "
            "Mirrors the main gateway's resources/templates/list discovery "
            "for the historical fallback path."
        ),
    )
    def available_sources() -> dict:
        if not SIGNALS_PATH.exists():
            raise ToolError(
                f"signals_path_unreachable: {SIGNALS_PATH} not present"
            )
        records = _parse_lines(_iter_lines())
        names = sorted({r.get("source", "?") for r in records})
        return {"sources": names}

    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="read-signals-direct")
    parser.add_argument(
        "--http",
        action="store_true",
        help="Run Streamable HTTP transport on 127.0.0.1:8005 (else stdio).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("MCP_PORT", "8005")),
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    log.info(
        "read-signals-direct: source=%s exists=%s",
        SIGNALS_PATH,
        SIGNALS_PATH.exists(),
    )

    app = build_app()
    if args.http:
        app.run(
            transport="streamable-http",
            host=os.environ.get("MCP_HOST", "127.0.0.1"),
            port=args.port,
        )
    else:
        app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
