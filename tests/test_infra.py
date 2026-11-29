"""Backfill, REST rate limits, TG queue limits, LLM client, restart safety."""
import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from app.fluxer.backfill import Backfiller
from app.fluxer.rest import FluxerAuthError, FluxerREST
from app.llm.client import DeepSeekClient, LLMUnavailable, calc_cost, is_peak, parse_json, validate_filter
from app.tg.notify import SendQueue
from tests.conftest import CH_ANN, CHANDLER, GROUP, GUILD, FakeSender, build_app, make_settings
from tests.test_router import trust_all


def mk(mid: int, text: str = "hello", author: str = CHANDLER) -> dict:
    return {"id": str(mid), "channel_id": CH_ANN, "content": text, "type": 0,
            "author": {"id": author, "username": "chandler"}, "timestamp": "2026-11-28T18:00:00+00:00"}


class FakeREST:
    """Serves GET /channels/{id}/messages newest-first, honouring `before` and `limit`."""

    def __init__(self, messages: list[dict]) -> None:
        self.messages = sorted(messages, key=lambda m: int(m["id"]), reverse=True)
        self.calls: list[dict] = []

    async def get_messages(self, channel_id, *, limit=50, before=None, after=None, around=None):
        self.calls.append({"limit": limit, "before": before})
        ms = [m for m in self.messages if before is None or int(m["id"]) < int(before)]
        return ms[:limit]


# ------------------------------------------------------------------ backfill
async def test_backfill_pages_and_processes_in_order(app):
    await trust_all(app)
    await app.repo.set_last_message_id(CH_ANN, "1000")
    msgs = [mk(i, f"build {i} https://gofile.io/d/{i}") for i in range(990, 1006)]  # 1001..1005 are new
    rest = FakeREST(msgs)
    bf = Backfiller(rest, app.repo, app.router, burst_threshold=20)  # type: ignore[arg-type]
    n = await bf.backfill_channel(CH_ANN)
    await app.settle()
    assert n == 5
    texts = [c.text for c in app.sender.sends(GROUP)]
    assert len(texts) == 5
    assert [t.split("gofile.io/d/")[1][:4] for t in texts] == ["1001", "1002", "1003", "1004", "1005"]
    assert app.repo.channels[CH_ANN].last_message_id == "1005"
    # second run: nothing new
    assert await bf.backfill_channel(CH_ANN) == 0


async def test_backfill_many_pages_burst_summary(app):
    await trust_all(app)
    await app.repo.set_last_message_id(CH_ANN, "10000")
    rest = FakeREST([mk(i, f"patch {i}") for i in range(10001, 10251)])  # 250 missed
    bf = Backfiller(rest, app.repo, app.router, burst_threshold=20)  # type: ignore[arg-type]
    assert await bf.backfill_channel(CH_ANN) == 250
    await app.settle()
    assert len(rest.calls) == 3 and rest.calls[1]["before"] == "10151"
    s = app.sender.sends(GROUP)
    assert len(s) == 1 and "Пропущено сообщений: 250" in s[0].text


async def test_backfill_first_time_sets_baseline_only(app):
    await app.repo.clear_last_message_id(CH_ANN)
    rest = FakeREST([mk(i, "build 1") for i in range(1, 50)])
    bf = Backfiller(rest, app.repo, app.router)  # type: ignore[arg-type]
    assert await bf.backfill_channel(CH_ANN) == 0
    assert app.repo.channels[CH_ANN].last_message_id == "49"
    assert app.sender.calls == []


async def test_restart_does_not_resend(tmp_path):
    a = await build_app(tmp_path)
    await trust_all(a)
    await a.repo.set_last_message_id(CH_ANN, "1000")
    rest = FakeREST([mk(1001, "v1.0 https://gofile.io/d/x")])
    await Backfiller(rest, a.repo, a.router).backfill_channel(CH_ANN)  # type: ignore[arg-type]
    await a.settle()
    assert len(a.sender.sends(GROUP)) == 1
    await a.worker.stop()
    await a.repo.close()
    # "restart": same DB, fresh process state; last_message_id was persisted
    from app.db.repo import Repo
    repo2 = Repo(str(tmp_path / "test.db"))
    await repo2.connect()
    assert repo2.channels[CH_ANN].last_message_id == "1001"
    # even if the API replays the message (gateway resume / overlap), `seen` blocks the duplicate
    from app.core.router import Router
    from app.fluxer.models import Message
    from app.tg.delivery import Delivery
    sender = FakeSender()
    q = SendQueue(sender, chat_interval=0, global_rate=1000)
    r2 = Router(repo2, Delivery(repo2, q, a.settings), a.llm, a.worker, a.settings)  # type: ignore[arg-type]
    await r2.on_message(Message.from_dict({**mk(1001, "v1.0 https://gofile.io/d/x"), "guild_id": GUILD}))
    await asyncio.sleep(0.05)
    assert sender.calls == []
    await repo2.close()


# ------------------------------------------------------------------ REST rate limits
async def test_rest_429_retry_after_and_auth():
    hits = {"n": 0}

    async def messages(request):
        hits["n"] += 1
        assert request.headers["Authorization"] == "Bot TKN"
        if hits["n"] == 1:
            return web.json_response({"code": "RATE_LIMITED", "message": "slow", "global": False,
                                      "retry_after": 0.2}, status=429, headers={"Retry-After": "1"})
        return web.json_response([{"id": "1"}], headers={"X-RateLimit-Remaining": "5",
                                                         "X-RateLimit-Reset-After": "1"})

    async def me(request):
        return web.json_response({"code": "UNAUTHORIZED", "message": "Unauthorized."}, status=401)

    app = web.Application()
    app.router.add_get("/v1/channels/{cid}/messages", messages)
    app.router.add_get("/v1/users/@me", me)
    server = TestServer(app)
    await server.start_server()
    async with ClientSession() as s:
        rest = FluxerREST(s, str(server.make_url("/v1")), "TKN", "bot")
        auth_errors = []

        async def on_auth(e):
            auth_errors.append(e)
        rest.on_auth_error = on_auth
        t0 = time.monotonic()
        assert await rest.get_messages("123") == [{"id": "1"}]
        assert 0.18 <= time.monotonic() - t0 < 0.9  # body retry_after (0.2), not the rounded header (1)
        assert hits["n"] == 2
        try:
            await rest.get_me()
            raise AssertionError("expected 401")
        except FluxerAuthError as e:
            assert e.status == 401
        await asyncio.sleep(0.01)
        assert auth_errors
        user = FluxerREST(s, str(server.make_url("/v1")), "flx_user", "user")
        assert user._auth == "flx_user"  # user session tokens are sent raw
    await server.close()


# ------------------------------------------------------------------ TG queue
async def test_queue_retry_after_and_per_chat_interval():
    sender = FakeSender()
    sender.retry_after[5] = 1
    q = SendQueue(sender, global_rate=1000, chat_interval=0.1, group_per_minute=0)
    t0 = time.monotonic()
    ids = await asyncio.gather(*(q.send(5, f"m{i}") for i in range(3)), q.send(6, "other"))
    elapsed = time.monotonic() - t0
    assert all(ids)
    assert [c.text for c in sender.sends(5)] == ["m0", "m1", "m2"]  # order kept after RetryAfter
    assert elapsed >= 0.2   # >= 2 intervals between 3 messages in one chat
    assert sender.sends(6)[0].text == "other"


async def test_queue_group_per_minute_limit():
    sender = FakeSender()
    q = SendQueue(sender, global_rate=1000, chat_interval=0, group_per_minute=3)
    tasks = [asyncio.create_task(q.send(-1, str(i))) for i in range(4)]
    await asyncio.sleep(0.2)
    assert len(sender.sends(-1)) == 3  # 4th waits for the minute window
    for t in tasks:
        t.cancel()
    await q.close(timeout=0.1)


async def test_queue_forbidden_callback():
    sender = FakeSender()
    sender.forbidden.add(7)
    seen = []

    async def on_forbidden(cid):
        seen.append(cid)
    q = SendQueue(sender, chat_interval=0, on_forbidden=on_forbidden)
    assert await q.send(7, "x") is None
    assert seen == [7]


# ------------------------------------------------------------------ LLM client
def test_peak_and_cost():
    mon_peak = datetime(2026, 11, 30, 2, 30, tzinfo=timezone.utc)   # Monday 02:30
    mon_off = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    sat = datetime(2026, 11, 28, 2, 30, tzinfo=timezone.utc)
    assert is_peak(mon_peak) and not is_peak(mon_off) and not is_peak(sat)
    assert is_peak(datetime(2026, 11, 30, 9, 59, tzinfo=timezone.utc))
    assert not is_peak(datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc))
    s = make_settings()
    off = calc_cost(s, 1_000_000, 1_000_000, 1_000_000, mon_off)
    assert abs(off - (0.003 + 0.15 + 0.6)) < 1e-9
    assert abs(calc_cost(s, 1_000_000, 1_000_000, 1_000_000, mon_peak) - 2 * off) < 1e-9


def test_parse_and_validate():
    assert parse_json('```json\n{"relevant": true, "items": []}\n```') == {"relevant": True, "items": []}
    assert parse_json("   ") is None and parse_json("nope") is None
    v = validate_filter({"relevant": True, "items": [{"type": "release", "text": "ok"}, {"type": "X", "text": "y"},
                                                     {"type": "LEAK", "text": ""}]})
    assert v == {"relevant": True, "items": [{"type": "RELEASE", "text": "ok"}]}
    assert validate_filter({"relevant": True, "items": []}) == {"relevant": False, "items": []}


class FakeCompletions:
    def __init__(self, contents):
        self.contents = list(contents)
        self.kwargs = []

    async def create(self, **kw):
        self.kwargs.append(kw)
        c = self.contents.pop(0)
        if isinstance(c, Exception):
            raise c
        usage = SimpleNamespace(prompt_tokens=1000, completion_tokens=50, prompt_cache_hit_tokens=800,
                                prompt_cache_miss_tokens=200, model_extra={})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=c))], usage=usage)


async def test_llm_client_params_usage_and_retries(app):
    comp = FakeCompletions(["", '{"relevant": true, "items": [{"type": "LEAK", "text": "a"}]}'])
    fake = SimpleNamespace(chat=SimpleNamespace(completions=comp))
    s = make_settings(deepseek_api_key="k", llm_retries=2)
    client = DeepSeekClient(s, app.repo, client=fake)
    res = await client.filter("msg json")
    assert res["items"][0]["type"] == "LEAK"
    kw = comp.kwargs[0]
    assert kw["model"] == "deepseek-flash" and kw["temperature"] == 0.2 and kw["max_tokens"] == 400
    assert kw["response_format"] == {"type": "json_object"}
    assert kw["extra_body"] == {"thinking": {"type": "disabled"}}
    assert kw["messages"][0]["role"] == "system"  # static system prompt first (prefix cache)
    assert len(comp.kwargs) == 2  # blank content was retried
    u = await app.repo.usage_since(0)
    assert u["calls"] == 2 and u["cached"] == 1600 and u["cost"] > 0

    down = DeepSeekClient(s, app.repo, client=SimpleNamespace(chat=SimpleNamespace(
        completions=FakeCompletions([RuntimeError("x")] * 3))))
    try:
        await down.filter("json")
        raise AssertionError
    except LLMUnavailable:
        pass
    assert not down.available  # circuit breaker
