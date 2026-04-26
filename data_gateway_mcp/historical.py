"""Historical reader — serves Items from a pre-built signals.jsonl snapshot.

An optional append-only JSONL snapshot can be configured via the
``SIGNALS_JSONL_PATH`` environment variable (default: ``~/signals/signals.jsonl``).
Reads from this file are free (no API calls, no rate limits) and provide
a consistent history window for agent queries.

``read(source, n)`` returns the N newest Items for a given source,
translating the Signal envelope to the same Item shape that live
source fetch produces.

Sources NOT present in ``_INTEL_SOURCES`` (meta sources like
``gateway.health`` / ``gateway.metrics``) return an empty list — the
caller falls back to live fetch.

Signal field mapping:
  - source, source_id, created_at, seen_at, title, url → top-level Item fields
  - topics → tags
  - body, author, engagement, topics, entities, linked_content, name, raw → content
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from .item import Item

log = logging.getLogger("gateway.historical")

# Default path; override with SIGNALS_JSONL_PATH env var.
_DEFAULT_PATH = str(Path.home() / "signals" / "signals.jsonl")

# Fields routed into Item.content (mirrors gateway_adapter._LEGACY_CONTENT_FIELDS).
_CONTENT_FIELDS = (
    "body", "author", "engagement", "topics", "entities",
    "linked_content", "name", "raw",
)

# Per-field cap for content text. n=10 on rich sources (anthropic.research,
# github.releases) was returning ~120KB items because raw scraped bodies
# were embedded verbatim. Cap brings that to ~20KB at n=10. Agents that
# want the full body call resources/read on the item URI.
_MAX_CONTENT_CHARS = 2000


def _derive_tags(source: str, content: dict, existing: list[str] | None = None) -> list[str]:
    """Synthesize search-friendly tags when ingest hasn't populated topics.

    Phase-2 topic enrichment runs in the cron, not at the gateway boundary,
    so most intel sources arrive with ``topics=[]`` and the search-over-tags
    contract is vacuous. Derive a small tag set from the source name
    (segment-split) plus obvious content fields (author, symbol, name) so
    ``search("anthropic")`` and ``search("github")`` work today.
    Deeper topic discovery still needs real enrichment.
    """
    tags: list[str] = list(existing or [])
    seen = {t.lower() for t in tags if isinstance(t, str)}
    for piece in source.split("."):
        if piece and piece.lower() not in seen:
            tags.append(piece)
            seen.add(piece.lower())
    if isinstance(content, dict):
        for key in ("symbol", "author", "name"):
            v = content.get(key)
            if isinstance(v, str) and v and v.lower() not in seen:
                tags.append(v)
                seen.add(v.lower())
    return tags


def _normalize_content(content: dict) -> dict:
    """Cap content size and ensure ``body`` is the canonical text field.

    Three corrections in one pass:
    1. If ``body`` is empty but ``linked_content`` is present, alias body
       from the (truncated) linked_content. Single canonical text field
       across sources — ``anthropic.research`` and ``openai.research`` no
       longer surface as content-empty to a consumer reading ``body``.
    2. Truncate ``body`` and ``linked_content`` to ~2000 chars each.
    3. Defensive cap on every other content field: any string > 2000 chars
       is clipped; any dict whose JSON repr exceeds ~4000 chars (e.g.,
       ``raw`` carrying full GitHub release API responses) is replaced
       with a stub recording its original size. ``_truncated: true`` is
       set on the content if anything was clipped — consumers know to
       fetch the full payload via ``resources/read`` on the item URI.
    """
    if not isinstance(content, dict):
        return content
    body = content.get("body") if isinstance(content.get("body"), str) else ""
    linked = content.get("linked_content") if isinstance(content.get("linked_content"), str) else ""
    if not body.strip() and linked:
        body = linked
    truncated = False
    if len(body) > _MAX_CONTENT_CHARS:
        body = body[:_MAX_CONTENT_CHARS]
        truncated = True
    if len(linked) > _MAX_CONTENT_CHARS:
        linked = linked[:_MAX_CONTENT_CHARS]
        truncated = True
    if body:
        content["body"] = body
    if linked:
        content["linked_content"] = linked
    # Defensive cap on remaining fields. github.releases.raw and similar
    # carry full API responses — without this, n=3 returns ~90KB.
    for key in list(content.keys()):
        if key in ("body", "linked_content", "_truncated"):
            continue
        val = content.get(key)
        if isinstance(val, str) and len(val) > _MAX_CONTENT_CHARS:
            content[key] = val[:_MAX_CONTENT_CHARS]
            truncated = True
        elif isinstance(val, dict):
            try:
                size = len(json.dumps(val, default=str))
            except Exception:
                size = 0
            if size > _MAX_CONTENT_CHARS * 2:
                content[key] = {"_truncated": True, "_original_size_chars": size}
                truncated = True
    if truncated:
        content["_truncated"] = True
    return content

# Sources that live in signals.jsonl (intel sources only).
#
# fin.fomc is intentionally NOT here: it's a hardcoded date-list calendar,
# not a streaming source. Routing it through the snapshot caches whatever
# fetch() returned at one moment in time, which froze the forward-only
# behavior even after the source learned to emit historical meetings. Live
# fetch is cheap (in-memory) so it's the right path.
_INTEL_SOURCES = frozenset({
    "x.bookmarks",
    "x.timeline",
    "x.watched",
    "xhs.bookmarks",
    "github.releases",
    "github.user_activity",
    "anthropic.research",
    "openai.research",
    "fin.earnings",
    "fin.filings",
    "fin.insider",
})


def _signals_path() -> str:
    return os.environ.get("SIGNALS_JSONL_PATH", _DEFAULT_PATH)


def is_historical_source(source: str) -> bool:
    """Return True if this source is served from signals.jsonl."""
    return source in _INTEL_SOURCES


def _signal_dict_to_item(d: dict[str, Any]) -> Item:
    """Convert a raw signals.jsonl dict to an Item.

    Operates on raw dicts (no upstream Signal class dependency); the field
    layout matches the Signal envelope conventionally used by the producing
    cron.
    """
    content: dict[str, Any] = {}
    for fld in _CONTENT_FIELDS:
        val = d.get(fld)
        if val:
            content[fld] = val

    content = _normalize_content(content)
    tags = _derive_tags(d["source"], content, list(d.get("topics") or []))

    created_at = d.get("created_at") or d.get("seen_at") or Item.now_iso()
    seen_at = d.get("seen_at") or created_at

    return Item(
        source=d["source"],
        source_id=d["source_id"],
        kind="event",
        created_at=created_at,
        seen_at=seen_at,
        title=d.get("title"),
        url=d.get("url"),
        tags=tags,
        content=content,
    )


def read(source: str, n: int = 50) -> list[Item]:
    """Return the N newest Items for ``source`` from signals.jsonl.

    Returns an empty list if:
    - ``source`` is not an intel source (caller should use live fetch).
    - The signals file is absent or unreadable.
    - No records match the requested source.

    Items are returned newest-first.
    """
    if not is_historical_source(source):
        return []

    path = _signals_path()
    if not os.path.exists(path):
        log.warning("historical: signals.jsonl not found at %s", path)
        return []

    matching: list[Item] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for raw_line in fh:
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    d = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if d.get("source") == source:
                    try:
                        matching.append(_signal_dict_to_item(d))
                    except Exception:
                        pass
    except OSError as exc:
        log.error("historical: could not read %s: %s", path, exc)
        return []

    # Sort newest-first and cap to n.
    matching.sort(key=lambda i: i.created_at, reverse=True)
    return matching[:n]


def last_item_at(source: str) -> str | None:
    """Return the max ``created_at`` seen for ``source``, or None if no data."""
    items = read(source, n=1)
    return items[0].created_at if items else None


def items_24h(source: str) -> int:
    """Return count of Items with ``created_at`` in the last 24 hours."""
    import datetime as _dt

    cutoff = (
        _dt.datetime.now(_dt.UTC) - _dt.timedelta(hours=24)
    ).isoformat(timespec="seconds").replace("+00:00", "Z")

    # Read a large window — 24h is at most ~500 signals per source in practice.
    items = read(source, n=10_000)
    return sum(1 for it in items if it.created_at >= cutoff)
