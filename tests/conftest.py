from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from app.config import Settings
from app.core.router import Router
from app.db.repo import Repo
from app.llm.client import LLMUnavailable
from app.llm.worker import LLMWorker
from app.tg.delivery import Delivery
from app.tg.notify import ChatForbidden, RetryAfter, SendQueue

FIXTURES = Path(__file__).parent / "fixtures"
GUILD = "100000000000000001"
CH_ANN = "200000000000000001"
CH_SUMMARY = "200000000000000002"
CH_HASHES = "200000000000000003"
CH_DIGEST = "200000000000000004"
CH_GENERAL = "200000000000000009"
CHANDLER = "500000000000000001"
ADMIN = 111
ADMIN2 = 112
GROUP = -100500


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def make_settings(**kw: Any) -> Settings:
    base = dict(admin_ids=[ADMIN, ADMIN2], tg_default_chat_id=GROUP, admin_copy="moderation_only",
                deepseek_api_key="", merge_window_sec=90, llm_debounce_sec=0.0, dedup_days=7,
                fluxer_web_base="https://web.fluxer.app", tg_chat_interval=0.0, tg_global_rate=10000)
    base.update(kw)
    return Settings(_env_file=None, **base)


@dataclass
class Sent:
    kind: str
    chat_id: int
    text: str
    markup: Any = None
    topic_id: int | None = None
    silent: bool = False
    message_id: int | None = None


class FakeSender:
    def __init__(self) -> None:
        self.calls: list[Sent] = []
        self._next_id = 1000
        self.forbidden: set[int] = set()
        self.retry_after: dict[int, int] = {}  # chat_id -> number of RetryAfter to raise first
        self.photo_calls: list[tuple[int, list, int | None]] = []

    async def send(self, chat_id: int, text: str, *, topic_id: int | None, markup: Any, silent: bool) -> int:
        if chat_id in self.forbidden:
            raise ChatForbidden("bot was blocked by the user")
        if self.retry_after.get(chat_id):
            self.retry_after[chat_id] -= 1
            raise RetryAfter(0.05)
        self._next_id += 1
        self.calls.append(Sent("send", chat_id, text, markup, topic_id, silent, self._next_id))
        return self._next_id

    async def edit(self, chat_id: int, message_id: int, text: str, *, markup: Any) -> None:
        if chat_id in self.forbidden:
            raise ChatForbidden("blocked")
        self.calls.append(Sent("edit", chat_id, text, markup, message_id=message_id))

    async def send_photos(self, chat_id: int, photos: list, *, topic_id: int | None, reply_to: int | None,
                          silent: bool) -> list[str]:
        if chat_id in self.forbidden:
            raise ChatForbidden("blocked")
        self.photo_calls.append((chat_id, list(photos), reply_to))
        return [p if isinstance(p, str) else f"fid-{p[0]}" for p in photos]

    def sends(self, chat_id: int | None = None) -> list[Sent]:
        return [c for c in self.calls if c.kind == "send" and (chat_id is None or c.chat_id == chat_id)]

    def edits(self, chat_id: int | None = None) -> list[Sent]:
        return [c for c in self.calls if c.kind == "edit" and (chat_id is None or c.chat_id == chat_id)]


class FakeLLM:
    """Stands in for DeepSeekClient."""

    def __init__(self) -> None:
        self.model = "fake"
        self.configured = True
        self.available = True
        self.prompts: list[str] = []
        self.responses: list[dict] = []
        self.default = {"relevant": True, "items": [{"type": "RELEASE", "text": "Вышел билд 0.4.2."}]}
        self.fail = False
        self.last_error = None

    async def filter(self, prompt: str) -> dict:
        self.prompts.append(prompt)
        if self.fail:
            raise LLMUnavailable("down")
        return self.responses.pop(0) if self.responses else self.default

    async def chat_json(self, system: str, user: str, **kw: Any) -> dict:
        self.prompts.append(user)
        if self.fail:
            raise LLMUnavailable("down")
        return self.responses.pop(0) if self.responses else {}


@dataclass
class App:
    settings: Settings
    repo: Repo
    sender: FakeSender
    queue: SendQueue
    delivery: Delivery
    llm: FakeLLM
    worker: LLMWorker
    router: Router
    extra: dict = field(default_factory=dict)

    async def settle(self, rounds: int = 5) -> None:
        """Let background tasks (dispatch, LLM jobs, edits) finish."""
        for _ in range(rounds):
            await asyncio.sleep(0.01)
            await self.worker.join(timeout=2)
            tasks = list(self.delivery._inflight.values()) + list(self.router._bg)
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await self.queue.drain(timeout=2)


async def build_app(tmp_path: Path, **settings_kw: Any) -> App:
    settings = make_settings(**settings_kw)
    repo = Repo(str(tmp_path / "test.db"))
    await repo.connect()
    sender = FakeSender()
    queue = SendQueue(sender, global_rate=10000, chat_interval=0.0, group_per_minute=0)
    delivery = Delivery(repo, queue, settings)
    queue.on_forbidden = delivery.on_forbidden
    llm = FakeLLM()
    worker = LLMWorker(1)
    worker.start()
    router = Router(repo, delivery, llm, worker, settings)  # type: ignore[arg-type]
    # standard guild layout
    await repo.upsert_guild(GUILD, "Whiplash")
    await repo.update_guild(GUILD, enabled=True)
    for cid, name, mode in ((CH_ANN, "announcements", "instant"), (CH_SUMMARY, "developers-public", "summary"),
                            (CH_HASHES, "file-hashes", "raw"), (CH_DIGEST, "testers", "digest"),
                            (CH_GENERAL, "general-en", "off")):
        await repo.upsert_channel(cid, GUILD, name)
        await repo.set_channel_mode(cid, mode)
    return App(settings, repo, sender, queue, delivery, llm, worker, router)


@pytest.fixture(autouse=True)
def _detach_tg_routers():
    """Module-level aiogram routers can be attached once; every test may build a fresh dispatcher."""
    from app.tg import user as user_mod
    from app.tg.admin import github, moderation, servers, system
    for r in (system.router, servers.router, github.router, moderation.router, user_mod.router):
        r._parent_router = None
    yield


@pytest_asyncio.fixture
async def app(tmp_path: Path):
    a = await build_app(tmp_path)
    yield a
    await a.worker.stop()
    await a.queue.close(timeout=1)
    await a.repo.close()


@pytest.fixture
def fixture():
    return load
