"""Fluxer Gateway client (one WebSocket for all guilds).

Protocol (fluxer_docs/src/content/docs/gateway/*.md):
* connect `?v=1&encoding=json` (no compression); server sends op 10 Hello {heartbeat_interval}
* op 2 Identify {token (raw, no "Bot " prefix), properties{os,browser,device}, ignored_events?}
  -- Fluxer has NO intents (an `intents` field is ignored)
* op 1 Heartbeat d=<last processed seq|null>, op 11 ACK; server may send op 1 -> answer at once
* op 6 Resume {token, session_id, seq} within 60 s of a disconnect; RESUMED dispatch after replay
* op 7 Reconnect -> reconnect & resume; op 9 Invalid Session (always d=false) -> Identify again
* user sessions are *passive* in guilds with >250 members until op 14 Lazy Request {active: true}
* close codes: 4004 auth failed, 4010 invalid shard, 4011 sharding required, 4012 bad version -> don't
  retry blindly; 4009 session timeout -> new session; other codes -> resume.
"""
from __future__ import annotations

import asyncio
import json
import logging
import platform
import random
import time
from typing import Any, Awaitable, Callable

import aiohttp

log = logging.getLogger(__name__)

OP_DISPATCH, OP_HEARTBEAT, OP_IDENTIFY, OP_RESUME = 0, 1, 2, 6
OP_RECONNECT, OP_INVALID_SESSION, OP_HELLO, OP_HEARTBEAT_ACK, OP_LAZY_REQUEST = 7, 9, 10, 11, 14

FATAL_CLOSE_CODES = {4004, 4010, 4011, 4012}
NEW_SESSION_CLOSE_CODES = {4009}
IGNORED_EVENTS = ["TYPING_START", "PRESENCE_UPDATE", "MESSAGE_REACTION_ADD", "MESSAGE_REACTION_REMOVE"]

DispatchHandler = Callable[[str, Any], Awaitable[None]]


class GatewayFatal(Exception):
    def __init__(self, code: int, reason: str) -> None:
        super().__init__(f"gateway closed with {code}: {reason}")
        self.code = code
        self.reason = reason


class _Reconnect(Exception):
    def __init__(self, resume: bool, why: str) -> None:
        super().__init__(why)
        self.resume = resume


class FluxerGateway:
    def __init__(self, session: aiohttp.ClientSession, url: str, token: str, auth_mode: str,
                 handler: DispatchHandler, *, backoff_min: float = 1.0, backoff_max: float = 60.0) -> None:
        self.session = session
        self.url = url
        self.token = token
        self.auth_mode = auth_mode
        self.handler = handler
        self.backoff_min = backoff_min
        self.backoff_max = backoff_max

        self.session_id: str | None = None
        self.seq: int | None = None
        self.connected = False            # True between READY/RESUMED and disconnect
        self.down_since: float | None = time.monotonic()
        self.last_dispatch_at: float | None = None
        self.latency: float | None = None
        self.reconnects = 0
        self.fatal: GatewayFatal | None = None

        # hooks
        self.on_ready: Callable[[bool], Awaitable[None]] | None = None    # arg: resumed?
        self.on_disconnect: Callable[[int | None, str], Awaitable[None]] | None = None
        self.on_fatal: Callable[[GatewayFatal], Awaitable[None]] | None = None
        self.active_guilds: Callable[[], list[str]] | None = None          # for user-mode Lazy Request

        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._hb_task: asyncio.Task | None = None
        self._ack = True
        self._hb_sent_at = 0.0
        self._stop = asyncio.Event()
        self._side_tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ public
    async def run(self) -> None:
        """Connect forever with exponential backoff until `stop()` or a fatal close."""
        delay = self.backoff_min
        while not self._stop.is_set():
            resumed_ok = False
            try:
                resumed_ok = await self._connect_once()
            except GatewayFatal as e:
                self.fatal = e
                log.error("Gateway fatal: %s", e)
                if self.on_fatal:
                    await self._safe(self.on_fatal(e))
                if e.code == 4004:
                    return  # bad token: retrying gets the IP banned
                delay = self.backoff_max
            except _Reconnect as e:
                log.info("Gateway reconnect requested: %s (resume=%s)", e, e.resume)
                if not e.resume:
                    self._reset_session()
                resumed_ok = True  # server-initiated, reconnect quickly
            except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError, OSError) as e:
                log.warning("Gateway connection error: %s", e)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Gateway crashed")
            finally:
                await self._teardown()
            if self._stop.is_set():
                break
            self.reconnects += 1
            if resumed_ok:
                delay = self.backoff_min
            sleep = delay * (0.8 + 0.4 * random.random())
            log.info("Gateway reconnecting in %.1fs", sleep)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=sleep)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, self.backoff_max)

    async def stop(self) -> None:
        self._stop.set()
        if self._ws and not self._ws.closed:
            # 4000 (not 1000) keeps the session resumable for a quick restart.
            await self._ws.close(code=4000, message=b"restart")

    async def lazy_request(self, guild_ids: list[str]) -> None:
        """User mode: mark guilds active so MESSAGE_CREATE arrives in guilds > 250 members."""
        if self.auth_mode != "user" or not guild_ids or not self._ws or self._ws.closed:
            return
        for i in range(0, len(guild_ids), 100):  # keep each payload well under 16 KiB
            subs = {gid: {"active": True, "typing": False} for gid in guild_ids[i:i + 100]}
            await self._send({"op": OP_LAZY_REQUEST, "d": {"subscriptions": subs}})

    # ------------------------------------------------------------------ connection
    def _reset_session(self) -> None:
        self.session_id = None
        self.seq = None

    async def _connect_once(self) -> bool:
        """Returns True if the session became READY/RESUMED before the socket ended."""
        log.info("Gateway connecting to %s", self.url)
        self._ws = await self.session.ws_connect(self.url, heartbeat=None, autoping=True, max_msg_size=0,
                                                 timeout=aiohttp.ClientWSTimeout(ws_close=10))
        became_ready = False
        hello = await self._recv(timeout=30)
        if hello is None or hello.get("op") != OP_HELLO:
            raise _Reconnect(True, f"expected Hello, got {hello!r:.200}")
        interval = float(hello["d"]["heartbeat_interval"]) / 1000.0
        self._ack = True
        self._hb_task = asyncio.get_running_loop().create_task(self._heartbeat(interval))
        await self._authenticate()

        while True:
            payload = await self._recv(timeout=interval * 3)
            if payload is None:
                raise _Reconnect(True, "socket closed")
            op = payload.get("op")
            if op == OP_DISPATCH:
                t, d = payload.get("t"), payload.get("d")
                if t == "READY":
                    self.session_id = d.get("session_id")
                    became_ready = True
                    self._mark_up()
                    log.info("Gateway READY (session %s, %d guilds)", self.session_id, len(d.get("guilds") or []))
                elif t == "RESUMED":
                    became_ready = True
                    self._mark_up()
                    log.info("Gateway RESUMED at seq %s", self.seq)
                self.last_dispatch_at = time.monotonic()
                try:
                    await self.handler(t, d)
                except Exception:  # noqa: BLE001
                    log.exception("dispatch handler failed for %s", t)
                # Only acknowledge a sequence after it was processed (gateway/overview.md#heartbeats).
                if isinstance(payload.get("s"), int):
                    self.seq = payload["s"]
                if t in ("READY", "RESUMED"):
                    if self.active_guilds and self.auth_mode == "user":
                        await self.lazy_request(self.active_guilds())
                    if self.on_ready:
                        await self._safe(self.on_ready(t == "RESUMED"))
            elif op == OP_HEARTBEAT:
                await self._send_heartbeat()
            elif op == OP_HEARTBEAT_ACK:
                self._ack = True
                self.latency = time.monotonic() - self._hb_sent_at
            elif op == OP_RECONNECT:
                raise _Reconnect(True, "server requested reconnect (op 7)")
            elif op == OP_INVALID_SESSION:
                log.warning("Gateway: invalid session, identifying again")
                self._reset_session()
                # Small jittered pause, but keep reading (heartbeat ACKs) meanwhile.
                self._delayed(0.5 + random.random(), self._authenticate())
            # other opcodes are ignored per docs

    def _delayed(self, delay: float, coro: Awaitable[Any]) -> None:
        async def later() -> None:
            await asyncio.sleep(delay)
            await coro
        task = asyncio.get_running_loop().create_task(self._safe(later()))
        self._side_tasks.add(task)
        task.add_done_callback(self._side_tasks.discard)

    async def _authenticate(self) -> None:
        if self.session_id and self.seq is not None:
            log.info("Gateway resuming session %s at seq %s", self.session_id, self.seq)
            await self._send({"op": OP_RESUME, "d": {"token": self.token, "session_id": self.session_id,
                                                      "seq": self.seq}})
        else:
            await self._send({"op": OP_IDENTIFY, "d": self._identify_payload()})

    def _identify_payload(self) -> dict:
        d: dict[str, Any] = {
            "token": self.token,
            "properties": {"os": platform.system() or "Linux", "browser": "fluxer-tg-monitor",
                           "device": "fluxer-tg-monitor"},
        }
        if self.auth_mode == "bot":
            d["ignored_events"] = IGNORED_EVENTS
        return d

    async def _recv(self, timeout: float) -> dict | None:
        assert self._ws
        while True:
            try:
                msg = await self._ws.receive(timeout=timeout)
            except asyncio.TimeoutError:
                raise _Reconnect(True, "receive timeout") from None
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    return json.loads(msg.data)
                except json.JSONDecodeError:
                    log.warning("Gateway: undecodable frame")
                    continue
            if msg.type == aiohttp.WSMsgType.BINARY:
                log.warning("Gateway: unexpected binary frame (compression is not requested)")
                continue
            if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.ERROR):
                code = self._ws.close_code
                reason = str(msg.extra or "") if msg.type == aiohttp.WSMsgType.CLOSE else str(msg.data or "")
                self._handle_close(code, reason)
                return None

    def _handle_close(self, code: int | None, reason: str) -> None:
        log.warning("Gateway closed: code=%s reason=%s", code, reason)
        self._mark_down()
        if self.on_disconnect:
            asyncio.get_running_loop().create_task(self._safe(self.on_disconnect(code, reason)))
        if code in FATAL_CLOSE_CODES:
            raise GatewayFatal(code, reason)
        if code in NEW_SESSION_CLOSE_CODES:
            self._reset_session()

    async def _heartbeat(self, interval: float) -> None:
        try:
            await asyncio.sleep(interval * random.random())  # jitter the first beat
            while True:
                if not self._ack:
                    log.warning("Gateway: heartbeat not acknowledged, reconnecting")
                    if self._ws and not self._ws.closed:
                        await self._ws.close(code=4000, message=b"heartbeat timeout")
                    return
                await self._send_heartbeat()
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("heartbeat loop failed")

    async def _send_heartbeat(self) -> None:
        self._ack = False
        self._hb_sent_at = time.monotonic()
        await self._send({"op": OP_HEARTBEAT, "d": self.seq})

    async def _send(self, payload: dict) -> None:
        if self._ws and not self._ws.closed:
            await self._ws.send_str(json.dumps(payload, separators=(",", ":")))

    async def _teardown(self) -> None:
        for t in list(self._side_tasks):
            t.cancel()
        if self._hb_task:
            self._hb_task.cancel()
            await asyncio.gather(self._hb_task, return_exceptions=True)
            self._hb_task = None
        if self._ws and not self._ws.closed:
            await self._ws.close(code=4000)
        self._ws = None
        self._mark_down()

    def _mark_up(self) -> None:
        self.connected = True
        self.down_since = None

    def _mark_down(self) -> None:
        if self.connected or self.down_since is None:
            self.down_since = time.monotonic()
        self.connected = False

    @staticmethod
    async def _safe(coro: Awaitable[Any]) -> None:
        try:
            await coro
        except Exception:  # noqa: BLE001
            log.exception("gateway hook failed")

    # ------------------------------------------------------------------ status
    def status(self) -> dict[str, Any]:
        now = time.monotonic()
        return {
            "connected": self.connected,
            "session": bool(self.session_id),
            "seq": self.seq,
            "down_for": (now - self.down_since) if self.down_since else 0.0,
            "since_last_dispatch": (now - self.last_dispatch_at) if self.last_dispatch_at else None,
            "latency": self.latency,
            "reconnects": self.reconnects,
            "fatal": str(self.fatal) if self.fatal else None,
        }
