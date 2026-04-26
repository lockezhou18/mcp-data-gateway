"""CredBox — boot-time credential loading for all registered sources.

Design (HLD §D5):
  1. At boot, iterate registered sources, call each's ``required_creds()``.
  2. Resolve each cred spec via a per-backend resolver
     (``vault:<item>``, ``infisical:<path>``, ``env:<VAR>``).
  3. On failure, mark source ``available=False`` with a ``reason`` — gateway
     still starts, other sources unaffected.
  4. On SIGHUP, ``reload()`` re-resolves without process restart.

Credentials are held in process memory only. Never logged, never serialized
in tool responses, never written to disk after boot.
"""
from __future__ import annotations

import logging
import os
import signal
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger("gateway.credbox")


@dataclass
class SourceCreds:
    source: str
    creds: dict[str, Any] = field(default_factory=dict)
    available: bool = True
    reason: str | None = None


Resolver = Callable[[str], Any | None]


class CredBox:
    """In-memory credential store, keyed by source name."""

    def __init__(self) -> None:
        self._box: dict[str, SourceCreds] = {}
        self._loaders: dict[str, Resolver] = {}

    def register_loader(self, backend: str, resolver: Resolver) -> None:
        """Register a resolver for a backend prefix (e.g. ``vault``)."""
        self._loaders[backend] = resolver

    def load(self, sources: dict[str, type]) -> None:
        """Populate the box from all registered sources."""
        self._box.clear()
        for name, cls in sources.items():
            self._box[name] = self._load_one(name, cls)

    def _load_one(self, name: str, cls: type) -> SourceCreds:
        try:
            inst = cls()
            specs = (
                getattr(inst, "required_creds", lambda: [])() or []
            )
        except Exception as exc:
            return SourceCreds(
                source=name,
                available=False,
                reason=f"source instantiation failed: {exc}",
            )

        creds: dict[str, Any] = {}
        for spec in specs:
            if ":" not in spec:
                return SourceCreds(
                    source=name,
                    available=False,
                    reason=f"malformed cred spec {spec!r}",
                )
            backend, item = spec.split(":", 1)
            resolver = self._loaders.get(backend)
            if resolver is None:
                return SourceCreds(
                    source=name,
                    available=False,
                    reason=f"no resolver for backend {backend!r}",
                )
            try:
                value = resolver(item)
            except Exception as exc:
                return SourceCreds(
                    source=name,
                    available=False,
                    reason=f"cred fetch failed for {spec!r}: {exc}",
                )
            if value is None:
                return SourceCreds(
                    source=name,
                    available=False,
                    reason=f"credential {spec!r} not found",
                )
            creds[spec] = value

        return SourceCreds(source=name, creds=creds, available=True)

    def get(self, source_name: str) -> SourceCreds | None:
        return self._box.get(source_name)

    def is_available(self, source_name: str) -> bool:
        sc = self._box.get(source_name)
        return sc is not None and sc.available

    def reload(self, sources: dict[str, type]) -> None:
        """Re-read all credentials. Called on SIGHUP."""
        log.info(
            "credbox: reloading credentials for %d sources", len(sources)
        )
        self.load(sources)

    def install_sighup_handler(self, sources: dict[str, type]) -> None:
        """Wire SIGHUP → reload(sources)."""

        def _handler(signum, frame):  # noqa: ARG001
            self.reload(sources)

        try:
            signal.signal(signal.SIGHUP, _handler)
        except ValueError:
            # Not on the main thread, or SIGHUP unavailable (Windows). Skip.
            log.info("credbox: SIGHUP handler not installed (likely non-main thread)")

    def report(self) -> list[dict[str, Any]]:
        """Human-readable availability report for ``--dry-run`` output."""
        return [
            {"source": sc.source, "available": sc.available, "reason": sc.reason}
            for sc in sorted(self._box.values(), key=lambda c: c.source)
        ]


# Built-in resolvers ──────────────────────────────────────────────────────────


def env_resolver(var: str) -> str | None:
    """Read a credential from ``os.environ`` (dev / testing)."""
    return os.environ.get(var)


def make_vault_resolver(
    vault_module_path: str | None = None,
    vault_module: str = "xmcp.secrets_client",
    vault_callable: str = "vault_read",
) -> Resolver:
    """Return a resolver reading from a user-supplied Vaultwarden client.

    Defaults match the author's private secrets-client module layout
    (`xmcp.secrets_client.vault_read`). Override to point at your own:

        make_vault_resolver(
            vault_module_path="~/my-secrets-pkg",
            vault_module="my_secrets",
            vault_callable="read",
        )

    The resolver lazy-imports its target so this gateway does not require
    a vault client at install time. If the import fails (e.g. you don't
    use vault), the resolver returns ``None`` and `CredBox` records a
    `available=False` reason for any source that asked for `vault:` items.
    """
    import importlib

    def _resolver(item_name: str):
        try:
            import sys

            if vault_module_path:
                expanded = os.path.expanduser(vault_module_path)
                if expanded not in sys.path:
                    sys.path.insert(0, expanded)
            mod = importlib.import_module(vault_module)
            fn = getattr(mod, vault_callable)
            return fn(item_name)
        except Exception as exc:
            log.error(
                "credbox: vault resolver failed for %r: %s", item_name, exc
            )
            return None

    return _resolver


def make_infisical_resolver() -> Resolver:
    """Return a resolver reading from Infisical via the CLI.

    Uses ``infisical secrets get <path> --plain``. Returns stripped stdout
    or ``None``.
    """

    def _resolver(path: str):
        import subprocess

        try:
            result = subprocess.run(
                ["infisical", "secrets", "get", path, "--plain"],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
            return result.stdout.strip() or None
        except Exception as exc:
            log.error(
                "credbox: infisical resolver failed for %r: %s", path, exc
            )
            return None

    return _resolver


def make_gh_cli_resolver() -> Resolver:
    """Return a resolver reading from GitHub CLI's stored auth token.

    Uses ``gh auth token`` to fetch the stored token. Caches the result
    to avoid repeated CLI invocations. Returns the token string or ``None``.
    """
    _cached: dict[str, str | None] = {}

    def _resolver(item: str) -> str | None:
        # Only support "auth-token" for now. Could expand if needed.
        if item != "auth-token":
            log.error("credbox: gh resolver only supports 'auth-token', got %r", item)
            return None

        # Cache hit.
        if "auth-token" in _cached:
            return _cached["auth-token"]

        import subprocess

        try:
            result = subprocess.run(
                ["gh", "auth", "token"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0 and result.stdout.strip():
                token = result.stdout.strip()
                _cached["auth-token"] = token
                return token
            else:
                log.error("credbox: gh auth token returned exit code %d", result.returncode)
                _cached["auth-token"] = None
                return None
        except Exception as exc:
            log.error("credbox: gh resolver failed: %s", exc)
            _cached["auth-token"] = None
            return None

    return _resolver
