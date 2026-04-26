"""Hacker News Top Stories — zero-credential source example.

Demonstrates the full Source plugin contract:
- @register_source decorator
- fetch() returning (list[Item], state_dict)
- content_schema()
- required_creds() (empty — public API, no auth needed)

Run it:

    MCP_GATEWAY_DOMAINS=examples.hackernews_source data-gateway-mcp --dry-run
    MCP_GATEWAY_DOMAINS=examples.hackernews_source data-gateway-mcp --http

Then from another terminal or Claude Code:

    recent("hn.top", n=5)
    search("hn.top", query="LLM")
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import urllib.request
from typing import Any

from data_gateway_mcp.item import Item
from data_gateway_mcp.registry import register_source
from data_gateway_mcp.source import SourceBase, SourceContext

log = logging.getLogger("gateway.hn.top")

HN_BASE = "https://hacker-news.firebaseio.com/v0"


def _fetch_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read())


@register_source("hn.top")
class HackerNewsTopSource(SourceBase):
    """Top stories from the Hacker News Firebase API.

    Config keys (in your source config or SourceContext.config):
      n (int, default 20): number of top stories to fetch
    """

    domain = "news"
    kind = "event"

    def fetch(self, ctx: SourceContext) -> tuple[list[Item], dict[str, Any]]:
        n = int(ctx.config.get("n", 20))
        seen_at = Item.now_iso()

        try:
            top_ids: list[int] = _fetch_json(f"{HN_BASE}/topstories.json")
        except Exception as exc:
            log.error("hn.top: failed to fetch top stories: %s", exc)
            return [], ctx.state

        items: list[Item] = []
        for story_id in top_ids[:n]:
            try:
                d = _fetch_json(f"{HN_BASE}/item/{story_id}.json")
            except Exception as exc:
                log.warning("hn.top: item %s fetch failed: %s", story_id, exc)
                continue

            if not d or d.get("type") != "story":
                continue

            # HN uses Unix timestamps; convert to ISO 8601.
            unix_ts = d.get("time")
            created_at = (
                dt.datetime.fromtimestamp(unix_ts, tz=dt.timezone.utc)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z")
                if unix_ts
                else seen_at
            )

            items.append(
                Item(
                    source="hn.top",
                    source_id=str(d["id"]),
                    kind="event",
                    created_at=created_at,
                    seen_at=seen_at,
                    title=d.get("title"),
                    url=d.get("url") or f"https://news.ycombinator.com/item?id={d['id']}",
                    tags=["hn", "top"],
                    content={
                        "body": d.get("text") or "",
                        "author": d.get("by"),
                        "engagement": {
                            "score": d.get("score"),
                            "comments": d.get("descendants"),
                        },
                    },
                )
            )

        log.info("hn.top: fetched %d stories", len(items))
        return items, {}

    def content_schema(self) -> dict[str, Any]:
        return {
            "body": "string — story text (empty for link-only submissions)",
            "author": "string — HN username",
            "engagement": {
                "score": "int — upvote count",
                "comments": "int — comment count",
            },
        }

    def required_creds(self) -> list[str]:
        return []  # Public API — no credentials needed.
