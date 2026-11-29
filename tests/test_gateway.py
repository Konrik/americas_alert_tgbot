"""Gateway against a fake Fluxer WebSocket server: identify, heartbeat, drop, resume, invalid session, fatal."""
import asyncio

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from app.fluxer.gateway import FluxerGateway


def mc(seq_id: int) -> dict:
    return {"id": str(seq_id), "channel_id": "c", "guild_id": "g", "content": f"m{seq_id}",
            "author": {"id": "u", "username": "u"}, "timestamp": "2026-11-28T18:00:00+00:00"}


class FakeFluxer:
    def __init__(self, script: str) -> None:
        self.script = script
        self.received: list[dict] = []
        self.connections = 0
        self.done = asyncio.Event()

    async def handler(self, request: web.Request) -> web.WebSocketResponse:
        assert request.query.get("v") == "1"
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.connections += 1
        n = self.connections
        await ws.send_json({"op": 10, "d": {"heartbeat_interval": 150}})
        try:
            if self.script == "resume":
                await self._resume_script(ws, n)
            elif self.script == "invalid":
                await self._invalid_script(ws, n)
            elif self.script == "fatal":
                await ws.receive_json()
                await ws.close(code=4004, message=b"Invalid token")
            elif self.script == "user":
                first = await self._recv(ws)
                assert first["op"] == 2 and "ignored_events" not in first["d"]
                await ws.send_json({"op": 0, "t": "READY", "s": 1, "d": {"session_id": "u", "guilds": []}})
                lazy = await self._recv(ws)
                assert lazy == {"op": 14, "d": {"subscriptions": {"g1": {"active": True, "typing": False}}}}
                self.done.set()
                await self._recv(ws)
            elif self.script == "timeout":
                await self._timeout_script(ws, n)
        except (TypeError, asyncio.CancelledError, ConnectionResetError):
            pass
        return ws

    async def _recv(self, ws) -> dict:
        while True:
            m = await ws.receive_json()
            self.received.append(m)
            if m["op"] == 1:  # answer heartbeats
                await ws.send_json({"op": 11})
                continue
            return m

    async def _resume_script(self, ws, n):
        first = await self._recv(ws)
        if n == 1:
            assert first["op"] == 2 and first["d"]["token"] == "TOKEN" and "properties" in first["d"]
            assert "intents" not in first["d"]
            await ws.send_json({"op": 0, "t": "READY", "s": 1, "d": {"session_id": "sess-1", "user": {"id": "42"},
                                                                     "guilds": []}})
            await ws.send_json({"op": 0, "t": "MESSAGE_CREATE", "s": 2, "d": mc(2)})
            try:  # keep answering heartbeats for a while
                await asyncio.wait_for(self._recv(ws), timeout=0.4)
            except asyncio.TimeoutError:
                pass
            await ws.close(code=4000, message=b"Session drain requested; reconnect to continue")
        else:
            assert first["op"] == 6, first
            assert first["d"] == {"token": "TOKEN", "session_id": "sess-1", "seq": 2}
            await ws.send_json({"op": 0, "t": "MESSAGE_CREATE", "s": 3, "d": mc(3)})  # replayed
            await ws.send_json({"op": 0, "t": "RESUMED", "s": 3, "d": {}})
            self.done.set()
            await self._recv(ws)

    async def _invalid_script(self, ws, n):
        first = await self._recv(ws)
        assert first["op"] == 2
        if n == 1:
            await ws.send_json({"op": 9, "d": False})
            second = await self._recv(ws)  # Identify again on the same socket
            assert second["op"] == 2
            await ws.send_json({"op": 0, "t": "READY", "s": 1, "d": {"session_id": "sess-2", "guilds": []}})
            # server asks for a heartbeat right away
            await ws.send_json({"op": 1, "d": None})
            hb = await ws.receive_json()
            self.received.append(hb)
            assert hb == {"op": 1, "d": 1}
            await ws.send_json({"op": 11})
            self.done.set()
            await self._recv(ws)

    async def _timeout_script(self, ws, n):
        first = await self._recv(ws)
        if n == 1:
            assert first["op"] == 2
            await ws.send_json({"op": 0, "t": "READY", "s": 1, "d": {"session_id": "sess-3", "guilds": []}})
            await asyncio.sleep(0.05)
            await ws.close(code=4009, message=b"Heartbeat timeout")
        else:
            assert first["op"] == 2  # 4009 invalidates the session -> Identify, not Resume
            self.done.set()
            await self._recv(ws)


async def run_gateway(script: str, until=lambda fake, gw: fake.done.wait(), mode: str = "bot"):
    fake = FakeFluxer(script)
    app = web.Application()
    app.router.add_get("/", fake.handler)
    server = TestServer(app)
    await server.start_server()
    events: list[tuple[str, dict]] = []

    async def handler(t, d):
        events.append((t, d))

    async with aiohttp.ClientSession() as session:
        gw = FluxerGateway(session, str(server.make_url("/?v=1&encoding=json")), "TOKEN", mode, handler,
                           backoff_min=0.01, backoff_max=0.05)
        ready_calls = []

        async def on_ready(resumed):
            ready_calls.append(resumed)

        fatal = []

        async def on_fatal(e):
            fatal.append(e.code)

        gw.on_ready = on_ready
        gw.active_guilds = lambda: ["g1"]
        gw.on_fatal = on_fatal
        task = asyncio.create_task(gw.run())
        try:
            await asyncio.wait_for(until(fake, gw), timeout=5)
            await asyncio.sleep(0.05)
        finally:
            await gw.stop()
            await asyncio.wait_for(task, timeout=5)
    await server.close()
    return fake, gw, events, ready_calls, fatal


async def test_identify_drop_resume():
    fake, gw, events, ready, _ = await run_gateway("resume")
    assert fake.connections == 2
    assert [d["id"] for t, d in events if t == "MESSAGE_CREATE"] == ["2", "3"]
    assert ready == [False, True]           # READY, then RESUMED
    assert gw.seq == 3 and gw.session_id == "sess-1"
    assert any(m["op"] == 1 for m in fake.received)  # heartbeats were sent


async def test_invalid_session_reidentifies_and_answers_server_heartbeat():
    fake, gw, events, ready, _ = await run_gateway("invalid")
    assert gw.session_id == "sess-2" and fake.connections == 1
    assert ready == [False]


async def test_session_timeout_starts_new_session():
    fake, gw, *_ = await run_gateway("timeout")
    assert fake.connections == 2


async def test_fatal_auth_close_stops_reconnecting():
    async def until(fake, gw):
        while gw.fatal is None:
            await asyncio.sleep(0.01)

    fake, gw, _, _, fatal = await run_gateway("fatal", until)
    assert fatal == [4004]
    await asyncio.sleep(0.1)
    assert fake.connections == 1  # no retry storm on a bad token


async def test_user_mode_marks_enabled_guilds_active():
    fake, *_ = await run_gateway("user", mode="user")
    assert fake.done.is_set()
