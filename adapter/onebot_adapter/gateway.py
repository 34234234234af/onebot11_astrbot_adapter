"""Core gateway: protocol backend <-> AstrBot, with buffering and health."""

from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import logging
import os
import random
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import websockets
from websockets.exceptions import ConnectionClosed

from . import __version__
from .config import AdapterConfig

LOG = logging.getLogger("onebot_adapter.gateway")

# Fields that identify one logical OneBot event; used for replay de-duplication.
_EVENT_KEY_FIELDS = (
    "post_type",
    "time",
    "message_id",
    "user_id",
    "group_id",
    "notice_type",
    "request_type",
    "meta_event_type",
    "sub_type",
    "target_id",
)

# Message text is truncated before it reaches the status file / console.
_MESSAGE_TEXT_LIMIT = 300
_MESSAGE_BUFFER_SIZE = 120


class Gateway:
    """Two WebSocket legs plus the glue that keeps AstrBot online.

    The protocol backend (NapCat/SnowLuma) is a WS *client*; the gateway is a
    WS *server* for it. AstrBot's ``aiocqhttp`` platform is a WS *server*; the
    gateway is a WS *client* for it. Traffic is forwarded verbatim, with
    de-duplication and a short event buffer across backend outages.
    """

    def __init__(self, cfg: AdapterConfig) -> None:
        """Create a gateway from a validated config.

        Args:
            cfg: Parsed adapter configuration.
        """
        self.cfg = cfg
        self._stopping = asyncio.Event()
        self._upstream: Any = None
        self._downstream: Any = None
        self._to_upstream: asyncio.Queue[str] = asyncio.Queue(
            maxsize=cfg.upstream.queue_size,
        )
        self._buffer: collections.deque[tuple[float, str]] = collections.deque()
        self._dedupe: collections.OrderedDict[str, float] = collections.OrderedDict()
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._echo_actions: collections.OrderedDict[str, str] = collections.OrderedDict()
        self._recent_actions: collections.deque[tuple[float, str]] = collections.deque(
            maxlen=20,
        )
        self._recent_messages: collections.deque[dict[str, Any]] = collections.deque(
            maxlen=_MESSAGE_BUFFER_SIZE,
        )
        self._echo_seq = 0
        self._last_downstream_msg = 0.0
        self._last_event_ts = 0.0
        self._started_at = time.time()
        self._tasks: list[asyncio.Task[Any]] = []
        self._health: dict[str, Any] = {}
        self._stats: dict[str, Any] = {
            "events_in": 0,
            "events_deduped": 0,
            "actions_in": 0,
            "responses_in": 0,
            "sent_upstream": 0,
            "sent_downstream": 0,
            "buffered": 0,
            "dropped": 0,
            "dropped_events": 0,
            "dropped_responses": 0,
            "buffered_dropped_age": 0,
            "upstream_connects": 0,
            "upstream_reconnects": 0,
            "upstream_errors": 0,
            "last_upstream_error": "",
            "backend_restarts": 0,
            "event_types": {},
            "action_results": {},
        }

    # ------------------------------------------------------------------ public

    @property
    def stopping(self) -> bool:
        """Whether shutdown has been requested."""
        return self._stopping.is_set()

    @property
    def downstream_online(self) -> bool:
        """Whether the protocol backend is currently connected."""
        return self._downstream is not None

    @property
    def upstream_online(self) -> bool:
        """Whether the AstrBot connection is currently established."""
        return self._upstream is not None

    @property
    def buffered_count(self) -> int:
        """Number of events waiting for the upstream leg to come back."""
        return len(self._buffer)

    async def sleep(self, seconds: float) -> None:
        """Sleep, but wake immediately when shutdown is requested."""
        try:
            await asyncio.wait_for(self._stopping.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def call_backend(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        timeout: float = 8.0,
    ) -> dict[str, Any]:
        """Call one OneBot action on the protocol backend and await its reply.

        Args:
            action: OneBot action name, e.g. ``get_status``.
            params: Action parameters.
            timeout: Seconds to wait for the reply.

        Returns:
            The backend's response object.

        Raises:
            RuntimeError: If the backend is not connected.
            asyncio.TimeoutError: If the backend does not answer in time.
        """
        ws = self._downstream
        if ws is None:
            raise RuntimeError("protocol backend is not connected")
        self._echo_seq += 1
        echo = f"__adapter_{action}_{self._echo_seq}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[echo] = fut
        try:
            await ws.send(json.dumps({"action": action, "params": params or {}, "echo": echo}))
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(echo, None)

    def update_health(self, **kwargs: Any) -> None:
        """Merge supervisor probe results into the status snapshot."""
        self._health.update(kwargs)

    def note_backend_restart(self, total: int) -> None:
        """Record that the supervisor restarted the protocol backend."""
        self._stats["backend_restarts"] = total

    # -------------------------------------------------------------------- run

    async def run(self, supervisor: Any = None) -> None:
        """Start both legs and the background managers, then block.

        Args:
            supervisor: Optional object with an awaitable ``run()`` method.
        """
        if not self.cfg.downstream.token:
            LOG.warning(
                "downstream.token is empty: ws://%s:%d%s accepts unauthenticated clients",
                self.cfg.downstream.host,
                self.cfg.downstream.port,
                self.cfg.downstream.path,
            )
        self._tasks = [
            asyncio.create_task(self._run_downstream_server(), name="downstream-server"),
            asyncio.create_task(self._run_upstream(), name="upstream-client"),
            asyncio.create_task(self._run_watchdog(), name="watchdog"),
            asyncio.create_task(self._run_status_writer(), name="status-writer"),
        ]
        if supervisor is not None:
            self._tasks.append(asyncio.create_task(supervisor.run(), name="supervisor"))
        try:
            await asyncio.gather(*self._tasks)
        except asyncio.CancelledError:
            pass
        finally:
            await self.stop()

    async def stop(self) -> None:
        """Close both legs and cancel every background task."""
        if self._stopping.is_set():
            return
        self._stopping.set()
        for ws in (self._downstream, self._upstream):
            if ws is not None:
                try:
                    await ws.close(code=1001)
                except Exception:  # noqa: BLE001 - best effort on shutdown
                    pass
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._write_status()
        LOG.info("gateway stopped")

    # ------------------------------------------------------- downstream (QQ)

    async def _run_downstream_server(self) -> None:
        d = self.cfg.downstream
        async with websockets.serve(
            self._handle_downstream,
            d.host,
            d.port,
            max_size=d.max_message_bytes,
            ping_interval=30,
            ping_timeout=30,
            close_timeout=5,
        ):
            LOG.info(
                "downstream (protocol backend) listening on ws://%s:%d%s",
                d.host,
                d.port,
                d.path,
            )
            await self._stopping.wait()

    async def _handle_downstream(self, ws: Any, path: str | None = None) -> None:
        token = self._extract_token(ws, path)
        if self.cfg.downstream.token and token != self.cfg.downstream.token:
            LOG.warning("downstream rejected: bad token")
            await ws.close(code=1008, reason="invalid token")
            return
        previous = self._downstream
        if previous is not None and previous is not ws:
            LOG.warning("downstream: closing previous connection before replacing it")
            try:
                await previous.close(code=1001, reason="replaced by newer connection")
            except Exception:  # noqa: BLE001 - the old socket may already be dead
                pass
        self._downstream = ws
        self._last_downstream_msg = time.time()
        LOG.info("downstream connected from %s", getattr(ws, "remote_address", "?"))
        try:
            async for raw in ws:
                # A superseded connection must not keep feeding the upstream leg.
                if self._downstream is not ws:
                    LOG.info("downstream: dropping frame from superseded connection")
                    return
                self._last_downstream_msg = time.time()
                try:
                    await self._on_downstream_message(raw)
                except Exception:  # noqa: BLE001 - one bad frame must not kill the link
                    LOG.exception("failed to handle downstream frame")
        except ConnectionClosed:
            pass
        finally:
            if self._downstream is ws:
                self._downstream = None
                LOG.info("downstream disconnected")

    async def _on_downstream_message(self, raw: str | bytes) -> None:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            LOG.debug("dropping non-JSON downstream frame")
            return
        if not isinstance(msg, dict):
            return
        echo = msg.get("echo")
        # Some backends reply with a non-string echo; only our own string echoes
        # can match a pending supervisor probe.
        if isinstance(echo, str) and echo in self._pending:
            fut = self._pending.pop(echo)
            if not fut.done():
                fut.set_result(msg)
            return
        if echo is not None:
            echo_key = self._echo_key(echo)
            if echo_key in self._echo_actions:
                action = self._echo_actions.pop(echo_key)
                status = str(msg.get("status", "unknown"))
                result_key = f"{action}:{status}"
                results = self._stats["action_results"]
                results[result_key] = results.get(result_key, 0) + 1
        if "post_type" in msg:
            if self._is_duplicate(msg):
                self._stats["events_deduped"] += 1
                return
            self._stats["events_in"] += 1
            # Coarse traffic counters keep status readable without logging payloads.
            event_key = str(msg.get("post_type", "?"))
            if event_key == "meta_event":
                event_key += ":" + str(msg.get("meta_event_type", "?"))
            elif event_key == "message":
                event_key += ":" + str(msg.get("message_type", "?"))
            elif event_key == "notice":
                event_key += ":" + str(msg.get("notice_type", "?"))
            elif event_key == "request":
                event_key += ":" + str(msg.get("request_type", "?"))
            event_types = self._stats["event_types"]
            event_types[event_key] = event_types.get(event_key, 0) + 1
            self._last_event_ts = time.time()
            # Forward first; console bookkeeping must never cost us an event.
            await self._send_upstream(raw)
            if str(msg.get("post_type", "")) in ("message", "message_sent"):
                try:
                    self._recent_messages.append(self._summarize_message(msg))
                except Exception:  # noqa: BLE001 - display-only data
                    LOG.debug("cannot summarize message", exc_info=True)
        else:
            self._stats["responses_in"] += 1
            await self._send_upstream(raw, kind="response")

    # ------------------------------------------------------- upstream (AstrBot)

    async def _run_upstream(self) -> None:
        cfg = self.cfg.upstream
        backoff = cfg.reconnect_min
        while not self._stopping.is_set():
            try:
                headers: dict[str, str] = {}
                if cfg.token:
                    headers["Authorization"] = f"Bearer {cfg.token}"
                # AstrBot's aiocqhttp server identifies the client by these headers.
                headers["X-Client-Role"] = "universal"
                if cfg.self_id:
                    headers["X-Self-ID"] = cfg.self_id
                LOG.info("connecting upstream %s", cfg.url)
                async with websockets.connect(
                    cfg.url,
                    extra_headers=headers,
                    open_timeout=cfg.open_timeout,
                    ping_interval=cfg.ping_interval,
                    ping_timeout=cfg.ping_timeout,
                    max_size=cfg.max_message_bytes,
                    close_timeout=5,
                ) as ws:
                    backoff = cfg.reconnect_min
                    self._upstream = ws
                    self._stats["upstream_connects"] += 1
                    LOG.info("upstream (AstrBot) connected")
                    # Frames queued before the outage go first, then buffered events.
                    await self._drain_queue(ws)
                    await self._flush_buffer(ws)
                    sender = asyncio.create_task(self._upstream_sender(ws), name="upstream-sender")
                    try:
                        async for raw in ws:
                            try:
                                await self._on_upstream_message(raw)
                            except Exception:  # noqa: BLE001 - keep the link usable
                                LOG.exception("failed to handle upstream frame")
                    finally:
                        sender.cancel()
                        await asyncio.gather(sender, return_exceptions=True)
                        self._upstream = None
                        LOG.info("upstream disconnected")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - any failure triggers a retry
                self._stats["upstream_errors"] += 1
                self._stats["last_upstream_error"] = f"{type(exc).__name__}: {exc}"
                LOG.warning("upstream connection failed: %s", exc)
            self._upstream = None
            if self._stopping.is_set():
                return
            self._stats["upstream_reconnects"] += 1
            delay = min(backoff, cfg.reconnect_max) * (0.8 + random.random() * 0.4)
            LOG.info("upstream reconnect in %.1fs", delay)
            await self.sleep(delay)
            backoff = min(backoff * cfg.reconnect_factor, cfg.reconnect_max)

    async def _upstream_sender(self, ws: Any) -> None:
        while True:
            raw = await self._to_upstream.get()
            try:
                await ws.send(raw)
            except Exception:
                # Put the frame back so the next connection retries it.
                try:
                    self._to_upstream.put_nowait(raw)
                except asyncio.QueueFull:
                    self._stats["dropped"] += 1
                raise
            self._stats["sent_upstream"] += 1

    async def _drain_queue(self, ws: Any) -> None:
        """Send frames queued before a reconnect, oldest first.

        Args:
            ws: Newly connected upstream socket.
        """
        drained = 0
        while True:
            try:
                raw = self._to_upstream.get_nowait()
            except asyncio.QueueEmpty:
                break
            try:
                await ws.send(raw)
            except ConnectionClosed:
                try:
                    self._to_upstream.put_nowait(raw)
                except asyncio.QueueFull:
                    pass
                raise
            drained += 1
            self._stats["sent_upstream"] += 1
        if drained:
            LOG.info("drained %d queued frames before buffer flush", drained)

    async def _on_upstream_message(self, raw: str | bytes) -> None:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            LOG.debug("dropping non-JSON upstream frame")
            return
        if not isinstance(msg, dict) or "action" not in msg:
            return
        self._stats["actions_in"] += 1
        action = msg.get("action")
        if isinstance(action, str):
            self._recent_actions.append((time.time(), action))
            echo = msg.get("echo")
            if echo is not None:
                self._echo_actions[self._echo_key(echo)] = action
                while len(self._echo_actions) > 2000:
                    self._echo_actions.popitem(last=False)
        ws = self._downstream
        if ws is None:
            # Fail fast so AstrBot does not hang on a dead protocol backend.
            reply = {
                "status": "failed",
                "retcode": 1404,
                "data": None,
                "echo": msg.get("echo"),
                "wording": "adapter: protocol backend offline",
            }
            await self._send_upstream(json.dumps(reply, ensure_ascii=False), kind="response")
            return
        try:
            await ws.send(raw)
            self._stats["sent_downstream"] += 1
        except ConnectionClosed:
            LOG.warning("downstream closed while forwarding action")

    # ---------------------------------------------------------------- helpers

    async def _send_upstream(self, raw: str, kind: str = "event") -> None:
        if self._upstream is None:
            self._buffer_event(raw)
            return
        try:
            self._to_upstream.put_nowait(raw)
        except asyncio.QueueFull:
            self._stats["dropped"] += 1
            counter = "dropped_responses" if kind == "response" else "dropped_events"
            self._stats[counter] = self._stats.get(counter, 0) + 1
            LOG.warning("upstream queue full, dropping %s frame", kind)

    def _buffer_event(self, raw: str) -> None:
        cfg = self.cfg.buffer
        self._buffer.append((time.time(), raw))
        while len(self._buffer) > cfg.max_events:
            self._buffer.popleft()
            self._stats["dropped"] += 1
        self._stats["buffered"] = len(self._buffer)

    async def _flush_buffer(self, ws: Any) -> None:
        if not self._buffer:
            return
        now = time.time()
        pending = list(self._buffer)
        self._buffer.clear()
        sent = 0
        expired = 0
        for ts, raw in pending:
            if now - ts > self.cfg.buffer.max_age_sec:
                self._stats["dropped"] += 1
                expired += 1
                continue
            try:
                await ws.send(raw)
                sent += 1
            except ConnectionClosed:
                break
        self._stats["sent_upstream"] += sent
        self._stats["buffered"] = 0
        if expired:
            self._stats["buffered_dropped_age"] = (
                self._stats.get("buffered_dropped_age", 0) + expired
            )
        LOG.info(
            "flushed %d buffered events after upstream reconnect (%d expired)",
            sent,
            expired,
        )

    def _is_duplicate(self, msg: dict[str, Any]) -> bool:
        dedupe = self.cfg.dedupe
        key = "|".join(str(msg.get(name, "")) for name in _EVENT_KEY_FIELDS)
        # Without a protocol-unique identifier two different events from the same
        # second would collapse; fold a content digest into the key.
        if not any(msg.get(name) for name in ("message_id", "notice_seq", "request_id")):
            payload = msg.get("message")
            if payload is None:
                payload = msg.get("raw_message", "")
            try:
                digest = hashlib.blake2b(
                    json.dumps(payload, sort_keys=True, ensure_ascii=False).encode(),
                    digest_size=8,
                ).hexdigest()
            except (TypeError, ValueError):
                digest = str(payload)[:64]
            key += "|" + digest
        now = time.time()
        while self._dedupe:
            oldest_key = next(iter(self._dedupe))
            if now - self._dedupe[oldest_key] <= dedupe.window_sec:
                break
            self._dedupe.popitem(last=False)
        if key in self._dedupe:
            return True
        self._dedupe[key] = now
        while len(self._dedupe) > dedupe.max_entries:
            self._dedupe.popitem(last=False)
        return False

    @staticmethod
    def _extract_token(ws: Any, path: str | None) -> str:
        headers = getattr(ws, "request_headers", None) or {}
        auth = headers.get("Authorization") or headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        request_path = getattr(ws, "path", None) or path or ""
        if "?" in request_path:
            query = parse_qs(request_path.split("?", 1)[1])
            for name in ("access_token", "token"):
                if name in query:
                    return query[name][0]
        return ""

    @staticmethod
    def _echo_key(echo: Any) -> str:
        """Normalise an echo value so non-string echoes still correlate.

        AstrBot (or an intermediary) may send a structured echo; correlating on
        its canonical JSON keeps ``action_results`` working in that case.

        Args:
            echo: Echo value from an action request or response.

        Returns:
            Stable string key.
        """
        if isinstance(echo, str):
            return echo
        try:
            return json.dumps(echo, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(echo)

    @staticmethod
    def _summarize_message(msg: dict[str, Any]) -> dict[str, Any]:
        """Build a compact, display-friendly record of one message event.

        Args:
            msg: Raw OneBot message / message_sent event.

        Returns:
            Dict with time, scope, sender, text and ids, safe for the console.
        """
        segments = msg.get("message")
        parts: list[str] = []
        if isinstance(segments, list):
            for segment in segments:
                if not isinstance(segment, dict):
                    continue
                seg_type = str(segment.get("type", "?"))
                seg_data = segment.get("data")
                if not isinstance(seg_data, dict):
                    seg_data = {}
                if seg_type == "text":
                    parts.append(str(seg_data.get("text", "")))
                elif seg_type == "image":
                    parts.append("[图片]")
                elif seg_type == "face":
                    parts.append("[表情]")
                elif seg_type == "mface":
                    parts.append("[表情]")
                elif seg_type == "at":
                    parts.append("@" + str(seg_data.get("qq", "")))
                elif seg_type == "reply":
                    parts.append("[引用]")
                elif seg_type == "file":
                    parts.append("[文件]")
                elif seg_type == "record":
                    parts.append("[语音]")
                elif seg_type == "video":
                    parts.append("[视频]")
                else:
                    parts.append(f"[{seg_type}]")
        else:
            parts.append(str(msg.get("raw_message", "")))
        text = "".join(parts)[:_MESSAGE_TEXT_LIMIT]
        sender_raw = msg.get("sender")
        sender = sender_raw if isinstance(sender_raw, dict) else {}
        return {
            "ts": msg.get("time") or int(time.time()),
            "scope": str(msg.get("message_type") or msg.get("post_type") or "?"),
            "group_id": msg.get("group_id"),
            "user_id": msg.get("user_id") or sender.get("user_id"),
            "nick": str(
                sender.get("card")
                or sender.get("nickname")
                or msg.get("user_id", "")
            )[:_MESSAGE_TEXT_LIMIT],
            "text": text,
            "outgoing": msg.get("post_type") == "message_sent",
            "message_id": msg.get("message_id"),
        }

    async def _run_watchdog(self) -> None:
        while not self._stopping.is_set():
            await self.sleep(10)
            ws = self._downstream
            if ws is None:
                continue
            idle = time.time() - self._last_downstream_msg
            if idle > self.cfg.downstream.heartbeat_timeout:
                LOG.warning("downstream silent for %.0fs, forcing reconnect", idle)
                try:
                    await ws.close(code=1011, reason="heartbeat timeout")
                except Exception:  # noqa: BLE001 - closing a dead socket is fine
                    pass

    async def _run_status_writer(self) -> None:
        while not self._stopping.is_set():
            self._write_status()
            await self.sleep(5)

    def _write_status(self) -> None:
        if not self.cfg.status_file:
            return
        snapshot = {
            "version": __version__,
            "pid": os.getpid(),
            "started_at": self._started_at,
            "uptime_sec": round(time.time() - self._started_at, 1),
            "upstream": {
                "url": self.cfg.upstream.url,
                "connected": self._upstream is not None,
            },
            "downstream": {
                "endpoint": (
                    f"ws://{self.cfg.downstream.host}:{self.cfg.downstream.port}"
                    f"{self.cfg.downstream.path}"
                ),
                "connected": self._downstream is not None,
                "last_message_age_sec": (
                    round(time.time() - self._last_downstream_msg, 1)
                    if self._last_downstream_msg
                    else None
                ),
                "last_event_age_sec": (
                    round(time.time() - self._last_event_ts, 1)
                    if self._last_event_ts
                    else None
                ),
            },
            "buffer": len(self._buffer),
            "stats": dict(self._stats),
            "recent_actions": [
                {"age_sec": round(time.time() - ts, 1), "action": action}
                for ts, action in list(self._recent_actions)[-10:]
            ],
            "recent_messages": list(self._recent_messages)[-60:],
            "health": dict(self._health),
        }
        path = Path(self.cfg.status_file)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            LOG.debug("cannot write status file %s: %s", path, exc)
