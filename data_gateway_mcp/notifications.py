"""Subscribe pipeline — signals.jsonl tail → NATS → MCP resources/updated.

Spike A architecture (graded coupling: NATS-only, no agentbus protocol):

    upstream cron    →  signals.jsonl (append-only)
                              │
                              ▼  [JsonlTailer, gateway-side]
                              │
            NATS publish ─────┘
            subject: gateway.source.{name}.updated
            payload: {source, source_id, uri, seen_at}
                              │
                              ▼  [NatsFanout, gateway-side]
                              │
            for each subscribed session matching source:
                session.send_resource_updated(uri)

Failure modes:
- NATS unreachable on startup → pipeline disabled; subscribe still accepted
  but never delivers. Logged loudly. Reads still work.
- signals.jsonl missing → tailer disabled. Same degradation.
- Session disconnect → two independent cleanup paths. (a) Fan-out: on
  next publish to the source, ``send_resource_updated`` raises on the
  closed transport and the entry is evicted. (b) Pruner: periodic
  background task (60s default) drops registry entries whose weakref
  has died. The registry holds *weak* refs to ``ServerSession`` so a
  disconnect-without-unsubscribe cannot leak the session strong ref;
  it only leaves a dead weakref behind, which the pruner sweeps.

NATS subject namespace: ``gateway.source.>`` — kept distinct from agentbus
``event.*`` / ``agent.*`` / ``team.*`` / ``task.*`` reserved hierarchy so
the two systems can share one NATS server without subject collision.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("gateway.notifications")

DEFAULT_SIGNALS_PATH = os.path.expanduser("~/signals/signals.jsonl")
DEFAULT_NATS_URL = "nats://localhost:4222"
SUBJECT_PREFIX = "gateway.source"
TAIL_POLL_SECONDS = 0.5
DEFAULT_PRUNE_INTERVAL_SECONDS = 60.0


def _nats_subject_for_source(source: str) -> str:
    """Map a source name to its NATS subject.

    Source names already contain dots (e.g. ``fin.insider``); NATS uses ``.``
    as a token separator so we pass them through. Wildcard subscribers use
    ``gateway.source.>`` (everything) or ``gateway.source.fin.>`` (all fin).
    """
    return f"{SUBJECT_PREFIX}.{source}.updated"


def _safe_url(url: str) -> str:
    """Strip ``user:pass@`` from a URL — for safe logging + error messages.

    Single source of truth. Use this anywhere a NATS URL crosses the
    output boundary. Tested for ``nats://user:tok@host:port`` and
    ``nats://host:port`` (no-op on the latter).
    """
    if "@" not in url:
        return url
    scheme, _, rest = url.partition("://")
    _, _, hostpart = rest.rpartition("@")
    return f"{scheme}://{hostpart}"


def _uri_for(source: str, source_id: str) -> str:
    return f"source://{source}/{source_id}"


def _parse_subscribe_uri(uri: str) -> Optional[str]:
    """Extract the source name from a subscribe URI.

    Accepted shapes::
        source://fin.insider/                 → "fin.insider"  (wildcard tail)
        source://fin.insider/<specific_id>    → "fin.insider"  (still tail; clients filter)

    Anything else returns None (caller decides how to error).
    """
    prefix = "source://"
    if not uri.startswith(prefix):
        return None
    rest = uri[len(prefix):]
    if "/" not in rest:
        return None
    name, _ = rest.split("/", 1)
    return name or None


# ── Subscription registry ────────────────────────────────────────────────────


@dataclass
class Subscriptions:
    """Per-source subscriber set — many sessions, possibly multiple URIs each.

    Stored as ``{source_name: {(weakref_session, session_id, uri), ...}}``.
    The session is held by *weakref* so a disconnect-without-unsubscribe
    cannot leak the ServerSession strong reference. ``session_id`` is the
    Python ``id()`` at registration time, kept as a stable lookup key for
    explicit unsubscribe / evict — the weakref alone can die out from
    under us between calls.

    The pruner (``prune_dead``) walks the registry periodically and drops
    entries whose weakref has died. Combined with the on-fanout eviction
    in ``NotificationPipeline._on_nats_message``, this gives us two
    independent paths to clean up dead sessions — high-traffic sources
    self-heal on the next publish; low-traffic sources are cleaned by the
    pruner within ``DEFAULT_PRUNE_INTERVAL_SECONDS``.
    """
    by_source: dict[str, set[tuple[weakref.ReferenceType, int, str]]] = field(default_factory=dict)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def add(self, source: str, session: Any, uri: str) -> None:
        sid = id(session)
        async with self._lock:
            entries = self.by_source.setdefault(source, set())
            # Explicit (sid, uri) dedup — don't rely on weakref interning
            # for portability across Python implementations. CPython
            # interns weakref proxies to the same referent (so set() does
            # the right thing on subscribe-same-URI-twice), but PyPy and
            # future runtimes may not. A duplicate subscribe is a no-op.
            if any(s == sid and u == uri for (_w, s, u) in entries):
                return
            entries.add((weakref.ref(session), sid, uri))
        log.info("subscribe: session+%s now watching source=%s", sid, source)

    async def remove(self, source: str, session: Any, uri: str) -> None:
        target_sid = id(session)
        async with self._lock:
            sset = self.by_source.get(source)
            if not sset:
                return
            sset.difference_update(
                {(wr, sid, u) for (wr, sid, u) in sset if sid == target_sid and u == uri}
            )
            if not sset:
                self.by_source.pop(source, None)
        log.info("unsubscribe: session+%s released source=%s", target_sid, source)

    async def evict_session(self, session: Any) -> None:
        """Remove every entry for a session (post-disconnect cleanup)."""
        target_sid = id(session)
        async with self._lock:
            for source in list(self.by_source.keys()):
                self.by_source[source] = {
                    (wr, sid, u)
                    for (wr, sid, u) in self.by_source[source]
                    if sid != target_sid
                }
                if not self.by_source[source]:
                    self.by_source.pop(source)

    async def sessions_for(self, source: str) -> list[Any]:
        """Return live sessions for ``source``. Dead weakrefs are filtered.

        Does not mutate the registry — pruning is the pruner's job.
        """
        async with self._lock:
            entries = list(self.by_source.get(source, set()))
        live: list[Any] = []
        for wr, _sid, _uri in entries:
            s = wr()
            if s is not None:
                live.append(s)
        return live

    async def prune_dead(self) -> int:
        """Drop entries whose weakref has died. Returns the count dropped.

        Called periodically by ``NotificationPipeline._pruner_loop``;
        also safe to call directly from tests.
        """
        dropped = 0
        async with self._lock:
            for source in list(self.by_source.keys()):
                before = len(self.by_source[source])
                self.by_source[source] = {
                    (wr, sid, u)
                    for (wr, sid, u) in self.by_source[source]
                    if wr() is not None
                }
                dropped += before - len(self.by_source[source])
                if not self.by_source[source]:
                    self.by_source.pop(source)
        if dropped:
            log.info("prune: evicted %d dead session entries", dropped)
        return dropped

    async def total_entries(self) -> int:
        """Sum of entries across all sources — for tests / metrics."""
        async with self._lock:
            return sum(len(s) for s in self.by_source.values())


# ── JSONL tailer ─────────────────────────────────────────────────────────────


class JsonlTailer:
    """Polls a JSONL file; yields parsed dicts as new lines arrive.

    Starts at EOF — only emits *new* items, never historical. Survives
    file rotation by re-stat'ing on every tick. Tolerates partial last
    line (waits for newline).
    """

    def __init__(self, path: str, poll_seconds: float = TAIL_POLL_SECONDS):
        self.path = Path(path)
        self.poll_seconds = poll_seconds
        self._stop = asyncio.Event()
        self._inode: Optional[int] = None
        self._offset: int = 0
        self._partial: bytes = b""

    def stop(self) -> None:
        self._stop.set()

    async def run(self, on_record):
        """Tail loop. ``on_record(dict)`` called per JSON line."""
        if not self.path.exists():
            log.warning("tailer: %s does not exist; tailer idle", self.path)
            # still loop in case file appears later
        else:
            st = self.path.stat()
            self._inode = st.st_ino
            self._offset = st.st_size  # start at EOF
            log.info("tailer: starting at %s (offset=%d)", self.path, self._offset)

        while not self._stop.is_set():
            try:
                await self._tick(on_record)
            except Exception:
                log.exception("tailer: tick failed; backing off")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.poll_seconds)
            except asyncio.TimeoutError:
                pass

    async def _tick(self, on_record):
        if not self.path.exists():
            return
        st = self.path.stat()
        if self._inode is None:
            self._inode = st.st_ino
            self._offset = 0
        elif st.st_ino != self._inode:
            log.info("tailer: %s rotated (inode change); resetting", self.path)
            self._inode = st.st_ino
            self._offset = 0
            self._partial = b""
        if st.st_size < self._offset:
            log.info("tailer: %s truncated; resetting", self.path)
            self._offset = 0
            self._partial = b""
        if st.st_size == self._offset:
            return

        # Read appended bytes off-thread to avoid blocking the loop on NAS I/O.
        new_bytes = await asyncio.to_thread(self._read_tail, st.st_size)
        if not new_bytes:
            return
        chunk = self._partial + new_bytes
        lines = chunk.split(b"\n")
        self._partial = lines[-1]  # may be incomplete
        for raw in lines[:-1]:
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                log.debug("tailer: bad JSON line skipped (%d bytes)", len(raw))
                continue
            try:
                await on_record(rec)
            except Exception:
                log.exception("tailer: on_record raised; continuing")

    def _read_tail(self, end: int) -> bytes:
        with self.path.open("rb") as f:
            f.seek(self._offset)
            data = f.read(end - self._offset)
        self._offset = end
        return data


# ── NATS bridge ──────────────────────────────────────────────────────────────


class NatsBridge:
    """Thin wrapper around nats-py for publish + wildcard subscribe.

    Connect failure is non-fatal — sets ``connected=False`` and logs.
    Callers MUST check ``bridge.connected`` before publishing. Subscribe
    similarly fails open; no callbacks fire if disconnected.
    """

    def __init__(self, url: str = DEFAULT_NATS_URL):
        self.url = url
        self._nc = None
        self.connected = False

    async def connect(self) -> bool:
        try:
            from nats.aio.client import Client as NATS
            self._nc = NATS()
            # Fail-fast: hard outer timeout because nats-py has been
            # observed to retry internally even with allow_reconnect=False
            # in DNS-failure / TCP-refused cases. wait_for is the only
            # guarantee we won't block the FastMCP lifespan forever.
            await asyncio.wait_for(
                self._nc.connect(
                    servers=[self.url],
                    connect_timeout=2,
                    allow_reconnect=False,
                    max_reconnect_attempts=0,
                ),
                timeout=3,
            )
            self.connected = True
            log.info("nats: connected to %s", _safe_url(self.url))
            return True
        except Exception as exc:
            # Best-effort cleanup of any half-built client.
            if self._nc is not None:
                try:
                    await self._nc.close()
                except Exception:
                    pass
            self._nc = None
            self.connected = False
            # Sanitize the exception's str — defensive against future nats-py
            # versions embedding the connect URL in error messages. Today's
            # 2.14.0 does not, but the cost of regex-stripping a credential
            # pattern is one log line; the cost of a regression is a token
            # leak across CI logs.
            import re
            safe_exc = re.sub(
                r"://[^@\s]+@", "://", str(exc)
            )[:200]
            log.warning(
                "nats: connect failed (%s: %s); subscribe pipeline disabled",
                type(exc).__name__, safe_exc,
            )
            return False

    async def close(self) -> None:
        if self._nc is not None:
            try:
                await self._nc.drain()
            except Exception:
                pass
            self._nc = None
            self.connected = False

    async def publish(self, subject: str, payload: dict) -> None:
        if not self.connected or self._nc is None:
            return
        try:
            await self._nc.publish(subject, json.dumps(payload).encode("utf-8"))
        except Exception:
            log.exception("nats: publish to %s failed", subject)

    async def subscribe(self, subject: str, cb) -> None:
        """Subscribe; ``cb(msg)`` called per-message. msg.data is bytes."""
        if not self.connected or self._nc is None:
            return
        try:
            await self._nc.subscribe(subject, cb=cb)
            log.info("nats: subscribed to %s", subject)
        except Exception:
            log.exception("nats: subscribe to %s failed", subject)


# ── Pipeline orchestrator ────────────────────────────────────────────────────


class NotificationPipeline:
    """Wires Tailer → NATS publish → NATS subscribe → MCP fan-out."""

    def __init__(
        self,
        subscriptions: Subscriptions,
        signals_path: str = DEFAULT_SIGNALS_PATH,
        nats_url: str = DEFAULT_NATS_URL,
        prune_interval_seconds: float = DEFAULT_PRUNE_INTERVAL_SECONDS,
    ):
        self.subscriptions = subscriptions
        self.signals_path = signals_path
        self.nats_url = nats_url
        self.prune_interval_seconds = prune_interval_seconds
        self.tailer = JsonlTailer(signals_path)
        self.nats = NatsBridge(nats_url)
        self._tail_task: Optional[asyncio.Task] = None
        self._pruner_task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        await self.nats.connect()
        # Subscribe to all gateway.source.>.updated for fan-out.
        await self.nats.subscribe(f"{SUBJECT_PREFIX}.>", self._on_nats_message)
        # Start the tailer pumping into NATS publish.
        self._tail_task = asyncio.create_task(
            self.tailer.run(self._on_signal_record),
            name="gateway.tailer",
        )
        # Periodic pruner — evicts dead-session weakrefs from registry.
        self._pruner_task = asyncio.create_task(
            self._pruner_loop(),
            name="gateway.pruner",
        )
        log.info(
            "pipeline: started (signals=%s nats=%s connected=%s prune=%.0fs)",
            self.signals_path, _safe_url(self.nats_url),
            self.nats.connected, self.prune_interval_seconds,
        )

    async def stop(self) -> None:
        self._stop_event.set()
        self.tailer.stop()
        for task in (self._tail_task, self._pruner_task):
            if task is None:
                continue
            try:
                await asyncio.wait_for(task, timeout=2)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                task.cancel()
        await self.nats.close()
        log.info("pipeline: stopped")

    async def _pruner_loop(self) -> None:
        """Drop dead-session weakrefs every ``prune_interval_seconds``."""
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self.prune_interval_seconds,
                )
                return  # stop_event fired
            except asyncio.TimeoutError:
                pass
            try:
                await self.subscriptions.prune_dead()
            except Exception:
                log.exception("pruner: prune_dead raised; continuing")

    async def _on_signal_record(self, rec: dict) -> None:
        source = rec.get("source")
        source_id = rec.get("source_id")
        if not source or not source_id:
            return
        payload = {
            "source": source,
            "source_id": str(source_id),
            "uri": _uri_for(source, str(source_id)),
            "seen_at": rec.get("seen_at"),
        }
        await self.nats.publish(_nats_subject_for_source(source), payload)

    async def _on_nats_message(self, msg) -> None:
        try:
            payload = json.loads(msg.data.decode("utf-8"))
        except Exception:
            log.warning("nats: dropped malformed message on %s", msg.subject)
            return
        source = payload.get("source")
        uri = payload.get("uri")
        if not source or not uri:
            return
        sessions = await self.subscriptions.sessions_for(source)
        if not sessions:
            return
        # Fan out to every subscribed session. send_resource_updated wants
        # an AnyUrl; pydantic will coerce from str.
        from pydantic import AnyUrl
        try:
            target_uri = AnyUrl(uri)
        except Exception:
            log.warning("nats: bad uri in payload %r", uri)
            return
        dead: list[Any] = []
        for s in sessions:
            try:
                await s.send_resource_updated(target_uri)
            except Exception:
                log.info(
                    "fanout: session %s send failed; evicting",
                    id(s),
                )
                dead.append(s)
        for s in dead:
            await self.subscriptions.evict_session(s)


# ── Test helper (used by spike-A end-to-end test) ────────────────────────────


async def publish_synthetic(
    source: str,
    source_id: str,
    nats_url: str = DEFAULT_NATS_URL,
) -> None:
    """Publish a synthetic update to NATS as if a tailer had observed it.

    Used by the spike-A end-to-end test to skip the real tailer path —
    we want to validate fanout, not file-system behavior.
    """
    bridge = NatsBridge(nats_url)
    await bridge.connect()
    if not bridge.connected:
        raise RuntimeError(f"NATS not reachable at {_safe_url(nats_url)}")
    payload = {
        "source": source,
        "source_id": source_id,
        "uri": _uri_for(source, source_id),
        "seen_at": None,
    }
    await bridge.publish(_nats_subject_for_source(source), payload)
    await bridge.close()
