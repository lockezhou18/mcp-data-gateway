"""Source Protocol — the plugin contract every adapter implements.

Minimal required interface: ``name``, ``domain``, ``fetch()``. Optional
methods have default implementations so Protocol evolution stays additive
— new optional methods don't break existing adapters.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .item import Item


@dataclass
class SourceContext:
    """Runtime context passed to ``Source.fetch()``.

    Source receives only its own credential via ``credential``; full CredBox
    is never exposed to adapters (per phase-1 threat model §1 — adapter
    isolation).
    """

    credential: dict[str, Any] | None = None
    state: dict[str, Any] = field(default_factory=dict)
    logger: logging.Logger = field(
        default_factory=lambda: logging.getLogger("gateway.source")
    )


@runtime_checkable
class Source(Protocol):
    """Structural protocol every source implements."""

    name: str
    domain: str

    def fetch(
        self, ctx: SourceContext
    ) -> tuple[list[Item], dict[str, Any]]:
        ...


class SourceBase:
    """Convenience base class with default optional-method implementations.

    Adapters may inherit from this or implement ``Source`` structurally.
    Using ``SourceBase`` buys default implementations for ``content_schema``,
    ``capabilities``, ``health``, and ``required_creds``.
    """

    name: str = ""
    domain: str = ""
    kind: str = "event"

    def fetch(
        self, ctx: SourceContext
    ) -> tuple[list[Item], dict[str, Any]]:
        raise NotImplementedError(f"{self.name}: fetch() not implemented")

    def content_schema(self) -> dict[str, Any]:
        """JSON-Schema-like declaration of ``Item.content`` shape."""
        return {}

    def capabilities(self) -> list[str]:
        """Optional capability declaration (runtime-discoverable)."""
        return ["fetch"]

    def health(self) -> dict[str, Any]:
        return {"status": "unknown"}

    def required_creds(self) -> list[str]:
        """Credentials this source needs, resolved at boot via CredBox.

        Each entry is "<backend>:<item>". Supported backends::

            "vault:<item-name>"       # Vaultwarden via make_vault_resolver()
            "infisical:<path>"        # Infisical via make_infisical_resolver()
            "env:<VAR_NAME>"          # Environment variable via env_resolver
            "gh:auth-token"           # GitHub CLI token via make_gh_cli_resolver()

        Default: empty (source needs no credentials).
        """
        return []
