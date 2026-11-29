"""End-to-end: app.main.run() wired against a fake Fluxer (REST + Gateway) and a fake Telegram bot."""
import asyncio
import os
import signal
import time
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestServer

import app.main as main_mod
from app.config import Settings
from app.db.repo import Repo
from tests.conftest import CH_ANN, CHANDLER, GUILD, load

GROUP = -100777


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str, dict]] = []
        self.edits: list[dict] = []
        self.first_send = asyncio.Event()
        self.session = SimpleNamespace(close=self._close)

    async def _close(self) -> None:
        return None

    async def get_me(self):
        return SimpleNamespace(username="testbot")

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text, kw))
        if chat_id == GROUP:
            self.first_send.set()
        return SimpleNamespace(message_id=len(self.sent))

    async def edit_message_text(self, **kw):
        self.edits.append(kw)


class FakeDispatcher:
    def resolve_used_update_types(self):
        return []

    async def start_polling(self, *a, **kw):
        await asyncio.Event().wait()


class FakeFluxer:
    def __init__(self) -> None:
        self.go = asyncio.Event()
        self.identified = asyncio.Event()
        self.sent_at = 0.0

    async def me(self, request):
        return web.json_response({"id": "42", "username": "monitor-bot", "bot": True})

    async def guilds(self, request):
        return web.json_response([{"id": GUILD, "name": "Whiplash"}])

    async def channels(self, request):
        return web.json_response([{"id": CH_ANN, "type": 0, "name": "announcements", "position": 0,
                                   "last_message_id": "1"}])

    async def messages(self, request):
        return web.json_response([])

    async def ws(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"op": 10, "d": {"heartbeat_interval": 41250}})
        ident = await ws.receive_json()
        assert ident["op"] == 2
        self.identified.set()
        await ws.send_json({"op": 0, "t": "READY", "s": 1, "d": {"session_id": "s", "user": {"id": "42"},
                                                                 "guilds": [{"id": GUILD, "unavailable": True}]}})
        await ws.send_json({"op": 0, "t": "GUILD_CREATE", "s": 2, "d": {
            "id": GUILD, "properties": {"id": GUILD, "name": "Whiplash"},
            "channels": [{"id": CH_ANN, "type": 0, "name": "announcements"}]}})
        await self.go.wait()
        self.sent_at = time.monotonic()
        await ws.send_json({"op": 0, "t": "MESSAGE_CREATE", "s": 3, "d": load("announcement_everyone.json")})
        try:
            async for _ in ws:
                pass
        except Exception:  # noqa: BLE001
            pass
        return ws


async def test_full_service(tmp_path, monkeypatch):
    fake = FakeFluxer()
    app = web.Application()
    app.router.add_get("/v1/users/@me", fake.me)
    app.router.add_get("/v1/users/@me/guilds", fake.guilds)
    app.router.add_get("/v1/guilds/{gid}/channels", fake.channels)
    app.router.add_get("/v1/channels/{cid}/messages", fake.messages)
    app.router.add_get("/gw", fake.ws)
    server = TestServer(app)
    await server.start_server()

    db = str(tmp_path / "bot.db")
    # pre-configure as an admin would via Telegram
    repo = Repo(db)
    await repo.connect()
    await repo.upsert_guild(GUILD, "Whiplash")
    await repo.update_guild(GUILD, enabled=True)
    await repo.upsert_channel(CH_ANN, GUILD, "announcements", last_message_id="1")
    await repo.set_channel_mode(CH_ANN, "instant")
    await repo.set_author_trust(GUILD, CHANDLER, "chandler", True)
    for d in ("gofile.io", "mega.nz", "whiplash.example.com"):
        await repo.add_domain("*", d)
    await repo.close()

    bot = FakeBot()
    monkeypatch.setattr(main_mod, "create_bot", lambda token, **kw: bot)
    monkeypatch.setattr(main_mod, "create_dispatcher", lambda ctx: FakeDispatcher())

    async def no_commands(*a, **k):
        return None
    monkeypatch.setattr(main_mod, "set_commands", no_commands)

    settings = Settings(_env_file=None, tg_bot_token="1:x", admin_ids=[7], fluxer_token="T", fluxer_auth_mode="bot",
                        fluxer_api_base=str(server.make_url("/v1")),
                        fluxer_gateway=str(server.make_url("/gw?v=1&encoding=json")),
                        tg_default_chat_id=GROUP, db_path=db, deepseek_api_key="")
    task = asyncio.create_task(main_mod.run(settings))
    await asyncio.wait_for(fake.identified.wait(), 10)
    await asyncio.sleep(0.3)  # READY + GUILD_CREATE processed
    fake.go.set()
    await asyncio.wait_for(bot.first_send.wait(), 5)
    latency = time.monotonic() - fake.sent_at
    assert latency < 2.0, latency
    chat, text, kw = [s for s in bot.sent if s[0] == GROUP][0]
    assert "RELEASE" in text and "gofile.io/d/AbCd12" in text and kw["disable_notification"] is False
    os.kill(os.getpid(), signal.SIGTERM)   # graceful shutdown path
    await asyncio.wait_for(task, 20)
    await server.close()
    # restart safety: the message is recorded as seen and delivered
    repo = Repo(db)
    await repo.connect()
    assert await repo.get_seen("1300000000000000001") is not None
    assert len(await repo.deliveries(1)) == 1
    await repo.close()
