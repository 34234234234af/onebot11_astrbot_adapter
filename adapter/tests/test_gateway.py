"""End-to-end tests for the OneBot V11 adapter gateway.

The tests run the real gateway against a fake AstrBot WS server and a fake
protocol backend, so forwarding, de-duplication, buffering and failure
reporting are all exercised over real sockets.
"""

from __future__ import annotations

import asyncio
import json
import random
import sys
import time
import unittest
from pathlib import Path
from typing import Any, Awaitable, Callable

import websockets

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from onebot_adapter.config import AdapterConfig  # noqa: E402
from onebot_adapter.gateway import Gateway  # noqa: E402
from onebot_adapter.supervisor import parse_mem_usage  # noqa: E402
from onebot_adapter.supervisor import Supervisor  # noqa: E402


def free_port() -> int:
    """Pick a port likely to be free for the duration of a test."""
    return random.randint(20000, 45000)


async def wait_until(
    predicate: Callable[[], bool],
    timeout: float = 8.0,
    interval: float = 0.02,
) -> None:
    """Poll ``predicate`` until it is true or the timeout elapses."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("condition not met within timeout")


class FakeAstrBot:
    """Minimal OneBot V11 WS server, the way AstrBot's aiocqhttp behaves."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.responses: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []
        self.clients: list[Any] = []
        self.server: Any = None
        self.port = 0

    async def start(self, port: int = 0) -> None:
        self.server = await websockets.serve(
            self._handle,
            "127.0.0.1",
            port,
            ping_interval=None,
            max_size=4 * 1024 * 1024,
        )
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    async def _handle(self, ws: Any, path: str | None = None) -> None:
        self.clients.append(ws)
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if "post_type" in msg:
                    self.events.append(msg)
                else:
                    self.responses.append(msg)
        except websockets.ConnectionClosed:
            pass
        finally:
            if ws in self.clients:
                self.clients.remove(ws)

    async def send_action(self, action: str, params: dict[str, Any]) -> None:
        await wait_until(lambda: bool(self.clients))
        frame = {"action": action, "params": params, "echo": f"astrbot-{action}"}
        self.actions.append(frame)
        await self.clients[-1].send(json.dumps(frame))


class FakeBackend:
    """Minimal protocol backend: connects to the gateway and answers actions."""

    def __init__(self, port: int, token: str, answer: dict[str, Any] | None = None) -> None:
        self.port = port
        self.token = token
        self.answer = answer if answer is not None else {"online": True, "good": True}
        self.ws: Any = None
        self.actions: list[dict[str, Any]] = []
        self._task: asyncio.Task[Any] | None = None

    async def connect(self) -> None:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        self.ws = await websockets.connect(
            f"ws://127.0.0.1:{self.port}/ws",
            extra_headers=headers,
            ping_interval=None,
        )
        self._task = asyncio.create_task(self._recv())

    async def _recv(self) -> None:
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                if "action" in msg:
                    self.actions.append(msg)
                    reply = {
                        "status": "ok",
                        "retcode": 0,
                        "data": self.answer,
                        "echo": msg.get("echo"),
                    }
                    await self.ws.send(json.dumps(reply))
        except websockets.ConnectionClosed:
            pass

    async def push_event(self, event: dict[str, Any]) -> None:
        await wait_until(lambda: self.ws is not None)
        await self.ws.send(json.dumps(event))

    async def close(self) -> None:
        if self.ws is not None:
            await self.ws.close()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


def make_config(upstream_url: str, port: int, token: str) -> AdapterConfig:
    """Build an AdapterConfig for a test run."""
    return AdapterConfig.from_dict(
        {
            "upstream": {
                "url": upstream_url,
                "token": "astrbot-token",
                "reconnect_min": 0.05,
                "reconnect_max": 0.2,
                "ping_interval": None,
                "ping_timeout": None,
                "open_timeout": 3.0,
            },
            "downstream": {
                "host": "127.0.0.1",
                "port": port,
                "path": "/ws",
                "token": token,
                "heartbeat_timeout": 60.0,
            },
            "buffer": {"max_events": 32, "max_age_sec": 30.0},
            "dedupe": {"window_sec": 5.0, "max_entries": 256},
            "supervisor": {"enabled": False},
            "log": {"level": "WARNING", "console": False},
            "status_file": "",
        }
    )


class GatewayTest(unittest.IsolatedAsyncioTestCase):
    """Scenario tests against real sockets."""

    async def asyncSetUp(self) -> None:
        self.port = free_port()
        self.backend_token = "backend-token"
        self.astrbot = FakeAstrBot()
        await self.astrbot.start()
        self.cfg = make_config(
            f"ws://127.0.0.1:{self.astrbot.port}/ws",
            self.port,
            self.backend_token,
        )
        self.gateway = Gateway(self.cfg)
        self.gateway_task = asyncio.create_task(self.gateway.run())
        await wait_until(lambda: self.gateway.upstream_online)

    async def asyncTearDown(self) -> None:
        await self.gateway.stop()
        await asyncio.gather(self.gateway_task, return_exceptions=True)
        await self.astrbot.stop()

    async def _connect_backend(self) -> FakeBackend:
        backend = FakeBackend(self.port, self.backend_token)
        await backend.connect()
        await wait_until(lambda: self.gateway.downstream_online)
        return backend

    async def test_event_forwarded_to_astrbot(self) -> None:
        backend = await self._connect_backend()
        event = {
            "post_type": "message",
            "message_type": "group",
            "time": 1700000000,
            "message_id": 1,
            "user_id": 10001,
            "group_id": 90001,
            "raw_message": "hello",
        }
        await backend.push_event(event)
        await wait_until(lambda: len(self.astrbot.events) == 1)
        self.assertEqual(self.astrbot.events[0]["message_id"], 1)
        await backend.close()

    async def test_action_forwarded_and_response_returned(self) -> None:
        backend = await self._connect_backend()
        await self.astrbot.send_action("get_status", {})
        await wait_until(lambda: bool(backend.actions))
        self.assertEqual(backend.actions[0]["action"], "get_status")
        await wait_until(lambda: bool(self.astrbot.responses))
        self.assertEqual(self.astrbot.responses[0]["echo"], "astrbot-get_status")
        self.assertEqual(self.astrbot.responses[0]["status"], "ok")
        await backend.close()

    async def test_action_fails_fast_when_backend_offline(self) -> None:
        await self.astrbot.send_action("get_login_info", {})
        await wait_until(lambda: bool(self.astrbot.responses))
        self.assertEqual(self.astrbot.responses[0]["status"], "failed")
        self.assertEqual(self.astrbot.responses[0]["retcode"], 1404)

    async def test_duplicate_events_are_dropped(self) -> None:
        backend = await self._connect_backend()
        event = {
            "post_type": "message",
            "message_type": "private",
            "time": 1700000001,
            "message_id": 7,
            "user_id": 10002,
            "raw_message": "dup",
        }
        await backend.push_event(event)
        await backend.push_event(event)
        await wait_until(lambda: len(self.astrbot.events) == 1)
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.astrbot.events), 1)
        await backend.close()

    async def test_events_buffered_while_astrbot_down(self) -> None:
        backend = await self._connect_backend()
        await self.astrbot.stop()
        await wait_until(lambda: not self.gateway.upstream_online)
        event = {
            "post_type": "message",
            "message_type": "group",
            "time": 1700000002,
            "message_id": 42,
            "user_id": 10003,
            "group_id": 90002,
            "raw_message": "buffered",
        }
        await backend.push_event(event)
        await wait_until(lambda: self.gateway.buffered_count == 1)
        fresh = FakeAstrBot()
        await fresh.start(self.astrbot.port)
        self.astrbot = fresh
        await wait_until(lambda: bool(fresh.events), timeout=10.0)
        self.assertEqual(fresh.events[0]["message_id"], 42)
        await backend.close()

    async def test_bad_backend_token_is_rejected(self) -> None:
        backend = FakeBackend(self.port, "wrong-token")
        # The gateway closes the socket with 1008; the client must observe a
        # ConnectionClosed instead of the test passing on any assertion error.
        with self.assertRaises(websockets.ConnectionClosed):
            await backend.connect()
            await asyncio.sleep(0.3)
            await backend.push_event({"post_type": "meta_event"})

    async def test_same_second_different_messages_are_not_deduped(self) -> None:
        backend = await self._connect_backend()
        base = {
            "post_type": "message",
            "message_type": "group",
            "time": 1700000100,
            "user_id": 10004,
            "group_id": 90003,
        }
        first = dict(base, message=[{"type": "text", "data": {"text": "第一句"}}], raw_message="第一句")
        second = dict(base, message=[{"type": "text", "data": {"text": "第二句"}}], raw_message="第二句")
        await backend.push_event(first)
        await backend.push_event(second)
        await wait_until(lambda: len(self.astrbot.events) == 2)
        await backend.close()


class SupervisorParsingTest(unittest.TestCase):
    """Unit tests for values parsed out of docker output."""

    def test_parse_mem_usage_units(self) -> None:
        self.assertAlmostEqual(parse_mem_usage("512.3MiB"), 512.3, places=1)
        self.assertAlmostEqual(parse_mem_usage("1.924GiB"), 1970.176, places=1)
        self.assertAlmostEqual(parse_mem_usage("1.2GB"), 1.2 * 1e9 / 1024 / 1024, places=1)
        self.assertAlmostEqual(parse_mem_usage("123B"), 123 / 1024 / 1024, places=9)
        self.assertIsNone(parse_mem_usage("garbage"))


class FakeGateway:
    """Minimal gateway stand-in for supervisor logic tests."""

    def __init__(self) -> None:
        self.stopping = False
        self.sleeps: list[float] = []
        self.health: dict = {}

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def update_health(self, **kwargs: object) -> None:
        self.health.update(kwargs)


class AutoRecoverTest(unittest.IsolatedAsyncioTestCase):
    """Auto-recover must restart once, then respect cooldown and daily budget."""

    async def test_auto_recover_restarts_then_cools_down(self) -> None:
        cfg = AdapterConfig.from_dict(
            {
                "supervisor": {
                    "enabled": True,
                    "auto_recover": True,
                    "auto_recover_after_sec": 300,
                    "auto_recover_cooldown_sec": 3600,
                    "auto_recover_max_per_day": 2,
                    "state_file": "",
                }
            }
        )
        gateway = FakeGateway()
        supervisor = Supervisor(cfg, gateway)
        calls: list[tuple] = []

        async def fake_docker(*args: object, **kwargs: object) -> str:
            calls.append(args)
            return "ok"

        supervisor._docker = fake_docker  # type: ignore[method-assign]
        now = time.time()
        supervisor._state = "login_lost"
        supervisor._login_lost_since = now - 400
        health: dict = {}
        await supervisor._maybe_auto_recover(now, health)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "restart")
        self.assertEqual(health.get("auto_recover"), "attempted")
        self.assertEqual(gateway.sleeps, [90])

        # Within the cooldown window a second drop must not restart again.
        supervisor._login_lost_since = now - 400
        health2: dict = {}
        await supervisor._maybe_auto_recover(now + 60, health2)
        self.assertEqual(len(calls), 1)
        self.assertEqual(health2.get("auto_recover"), "cooldown")

    async def test_auto_recover_waits_for_threshold(self) -> None:
        cfg = AdapterConfig.from_dict(
            {"supervisor": {"enabled": True, "auto_recover": True, "state_file": ""}}
        )
        gateway = FakeGateway()
        supervisor = Supervisor(cfg, gateway)
        calls: list[tuple] = []

        async def fake_docker(*args: object, **kwargs: object) -> str:
            calls.append(args)
            return "ok"

        supervisor._docker = fake_docker  # type: ignore[method-assign]
        now = time.time()
        supervisor._state = "login_lost"
        supervisor._login_lost_since = now - 60
        health: dict = {}
        await supervisor._maybe_auto_recover(now, health)
        self.assertEqual(calls, [])
        self.assertEqual(health.get("login_lost_sec"), 60.0)

    async def test_periodic_relogin_schedules_next_quiet_hour(self) -> None:
        cfg = AdapterConfig.from_dict(
            {
                "supervisor": {
                    "enabled": True,
                    "periodic_relogin_days": 7,
                    "periodic_relogin_hour": 4,
                    "state_file": "",
                }
            }
        )
        gateway = FakeGateway()
        supervisor = Supervisor(cfg, gateway)
        supervisor._state = "online"
        calls: list[tuple] = []

        async def fake_docker(*args: object, **kwargs: object) -> str:
            calls.append(args)
            return "ok"

        supervisor._docker = fake_docker  # type: ignore[method-assign]
        health: dict = {}
        await supervisor._maybe_periodic_relogin(time.time(), health)
        self.assertEqual(calls, [])
        hours = health.get("next_periodic_relogin_in_h")
        self.assertIsNotNone(hours)
        self.assertGreater(hours, 0)
        self.assertLessEqual(hours, 24.1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
