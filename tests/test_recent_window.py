"""Phase 2.5 — `since` / `until` params on recent().

Tests the time-window filter at the gateway boundary. Uses a small
in-process fake source rather than the live launchd unit because
windowing is gateway-side logic, not adapter-side.
"""
from __future__ import annotations

import datetime as dt
from typing import Any

import pytest

from data_gateway_mcp.credbox import CredBox
from data_gateway_mcp.item import Item
from data_gateway_mcp.mcp import Gateway
from data_gateway_mcp import registry


@pytest.fixture
def windowed_gateway(monkeypatch):
    """Build a Gateway with a single fake source that yields a known
    spread of timestamps. Windowing is exercised on the gateway side.
    """
    from data_gateway_mcp.source import SourceContext

    timestamps = [
        "2026-01-01T00:00:00Z",
        "2026-02-01T00:00:00Z",
        "2026-03-01T00:00:00Z",
        "2026-04-01T00:00:00Z",
        "2026-04-15T00:00:00Z",
        "2026-04-25T00:00:00Z",
    ]

    class FakeSource:
        name = "fake.window"
        domain = "test"
        kind = "snapshot"

        def fetch(self, ctx: SourceContext) -> tuple[list[Item], dict[str, Any]]:
            items = [
                Item(
                    source=self.name,
                    source_id=f"id-{i}",
                    kind="snapshot",
                    created_at=ts,
                    seen_at="2026-04-25T00:00:00Z",
                    title=f"item @ {ts}",
                )
                for i, ts in enumerate(timestamps)
            ]
            return items, {}

        def content_schema(self):
            return {}

    # Register against a fresh registry snapshot
    original_sources = dict(registry._sources)
    registry._sources.clear()
    registry._sources["fake.window"] = FakeSource

    cb = CredBox()
    # Stub credbox to mark our fake source available without needing creds.
    monkeypatch.setattr(cb, "is_available", lambda src: True)
    monkeypatch.setattr(cb, "get", lambda src: None)

    gw = Gateway(cb, name="windowed-test")
    yield gw

    # Restore registry
    registry._sources.clear()
    registry._sources.update(original_sources)


def test_recent_no_window_returns_all(windowed_gateway):
    res = windowed_gateway._call_recent("fake.window", n=10)
    assert len(res["items"]) == 6


def test_recent_since_lower_bound_inclusive(windowed_gateway):
    res = windowed_gateway._call_recent(
        "fake.window", n=10, since="2026-04-01T00:00:00Z",
    )
    timestamps = [i["created_at"] for i in res["items"]]
    assert "2026-04-01T00:00:00Z" in timestamps  # boundary included
    assert "2026-03-01T00:00:00Z" not in timestamps
    assert len(timestamps) == 3  # 04-01, 04-15, 04-25


def test_recent_until_upper_bound_exclusive(windowed_gateway):
    res = windowed_gateway._call_recent(
        "fake.window", n=10, until="2026-04-01T00:00:00Z",
    )
    timestamps = [i["created_at"] for i in res["items"]]
    assert "2026-04-01T00:00:00Z" not in timestamps  # boundary excluded
    assert "2026-03-01T00:00:00Z" in timestamps
    assert len(timestamps) == 3  # 01-01, 02-01, 03-01


def test_recent_window_isolates_5day_range(windowed_gateway):
    """Phase 2.5 friction #3 — agents need to ask 'what was happening
    around 2026-04-15' without post-hoc filtering. since + until = clean
    isolation."""
    res = windowed_gateway._call_recent(
        "fake.window",
        n=10,
        since="2026-04-10T00:00:00Z",
        until="2026-04-20T00:00:00Z",
    )
    timestamps = [i["created_at"] for i in res["items"]]
    assert timestamps == ["2026-04-15T00:00:00Z"]


def test_recent_empty_window(windowed_gateway):
    res = windowed_gateway._call_recent(
        "fake.window",
        n=10,
        since="2050-01-01T00:00:00Z",
        until="2050-01-02T00:00:00Z",
    )
    assert res["items"] == []


def test_recent_window_then_clip_to_n(windowed_gateway):
    """Window first, then clip to n. Latest-first ordering preserved."""
    res = windowed_gateway._call_recent(
        "fake.window",
        n=2,
        since="2026-01-01T00:00:00Z",
    )
    timestamps = [i["created_at"] for i in res["items"]]
    assert timestamps == ["2026-04-25T00:00:00Z", "2026-04-15T00:00:00Z"]
