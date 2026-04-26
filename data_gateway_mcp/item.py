"""Item envelope — the uniform shape every source emits.

8 top-level metadata fields (routing / dedup / search / addressing) + `content`
dict (domain-specific, opaque to gateway). See HLD §Item Envelope.
"""
from __future__ import annotations

import datetime as _dt
from typing import Any

from pydantic import BaseModel, Field


class Item(BaseModel):
    """Uniform envelope for any data source's output.

    Metadata is stable and gateway-aware; `content` is domain-specific and
    opaque to the gateway. Each source declares its own shape via
    ``Source.content_schema()``.
    """

    source: str
    source_id: str
    kind: str = "event"          # "event" | "snapshot" | "reference"
    created_at: str              # ISO 8601 UTC
    seen_at: str                 # ISO 8601 UTC

    title: str | None = None
    url: str | None = None
    tags: list[str] = Field(default_factory=list)
    uri: str | None = None       # server-populated; agents use by reference

    content: dict[str, Any] = Field(default_factory=dict)

    @staticmethod
    def now_iso() -> str:
        return (
            _dt.datetime.now(_dt.UTC)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )

    def with_uri(self) -> "Item":
        """Return a copy with canonical URI populated."""
        if self.uri is not None:
            return self
        data = self.model_dump()
        data["uri"] = f"source://{self.source}/{self.source_id}"
        return Item(**data)


class ItemList(BaseModel):
    """Envelope for tool results returning multiple Items."""

    items: list[Item] = Field(default_factory=list)
