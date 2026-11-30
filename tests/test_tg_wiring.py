"""Smoke test: the aiogram dispatcher builds and admin handlers are not reachable by non-admins."""
from aiogram.types import Chat, Message, Update, User

from app.context import AppContext
from app.tg.bot import create_bot, create_dispatcher
from tests.conftest import ADMIN


def update(user_id: int, text: str) -> Update:
    return Update(update_id=1, message=Message(
        message_id=1, date=0, chat=Chat(id=user_id, type="private"),
        from_user=User(id=user_id, is_bot=False, first_name="x"), text=text))


async def test_dispatcher_routes(app, monkeypatch):
    ctx = AppContext(settings=app.settings, repo=app.repo, queue=app.queue, delivery=app.delivery,
                     llm=app.llm, worker=app.worker, router=app.router)  # type: ignore[arg-type]
    dp = create_dispatcher(ctx)
    bot = create_bot("123456:" + "A" * 35)
    answers = []

    async def fake_answer(self, text, **kw):
        answers.append((self.chat.id, text))
    monkeypatch.setattr(Message, "answer", fake_answer)
    # non-admin: /servers is not an admin command for them -> unhandled; /start -> subscriber flow
    await dp.feed_update(bot, update(999, "/servers"))
    assert answers == []
    await dp.feed_update(bot, update(999, "/start"))
    assert answers and answers[-1][0] == 999 and "Заявка" in answers[-1][1]  # SUBSCRIBE_MODE=approve
    # admin
    await dp.feed_update(bot, update(ADMIN, "/servers"))
    assert answers[-1][0] == ADMIN and "Серверы" in answers[-1][1]
    await dp.feed_update(bot, update(ADMIN, "/status"))
    assert "Статус" in answers[-1][1]
    await dp.feed_update(bot, update(ADMIN, "/usage"))
    assert "LLM" in answers[-1][1]
    await app.settle()
    # approval request went to admins only
    assert any("Заявка на подписку" in c.text for c in app.sender.sends(ADMIN))
    await bot.session.close()


async def test_create_bot_proxy():
    token = "123456:" + "A" * 35
    plain = create_bot(token)
    assert plain.session.proxy is None
    proxied = create_bot(token, proxy="socks5://127.0.0.1:10808")
    assert proxied.session.proxy == "socks5://127.0.0.1:10808"
    await plain.session.close()
    await proxied.session.close()


async def test_create_fluxer_session_proxy():
    from aiohttp_socks import ProxyConnector

    from app.main import create_fluxer_session
    plain = create_fluxer_session("")
    assert not isinstance(plain.connector, ProxyConnector)
    proxied = create_fluxer_session("socks5://127.0.0.1:10808")
    assert isinstance(proxied.connector, ProxyConnector)
    await plain.close()
    await proxied.close()


async def test_editor_group_member_button_through_dispatcher(app, monkeypatch):
    from aiogram.types import CallbackQuery

    from app.tg.callbacks import EvCb
    from tests.conftest import GROUP
    from tests.test_router import fresh, trust_all
    await trust_all(app)
    await app.repo.set_editor_chat(GROUP, True)
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.settle()
    ev = await app.repo.get_event(1)
    ctx = AppContext(settings=app.settings, repo=app.repo, queue=app.queue, delivery=app.delivery,
                     llm=app.llm, worker=app.worker, router=app.router)  # type: ignore[arg-type]
    from app.tg import user as user_mod
    from app.tg.admin import github, moderation, servers, system
    for r in (system.router, servers.router, github.router, moderation.router, user_mod.router):
        r._parent_router = None  # module-level routers: detach from the dispatcher of the previous test
    dp = create_dispatcher(ctx)
    bot = create_bot("123456:" + "A" * 35)
    answers, posted = [], []

    async def fake_cb_answer(self, text=None, **kw):
        answers.append(text)

    async def fake_msg_answer(self, text, **kw):
        posted.append((self.chat.id, text))
    monkeypatch.setattr(CallbackQuery, "answer", fake_cb_answer)
    monkeypatch.setattr(Message, "answer", fake_msg_answer)

    def press(chat_id: int, a: str) -> Update:
        msg = Message(message_id=5, date=1764400000, chat=Chat(id=chat_id, type="supergroup", title="t"),
                      from_user=User(id=1, is_bot=True, first_name="bot"), text="post")
        return Update(update_id=2, callback_query=CallbackQuery(
            id="1", chat_instance="x", from_user=User(id=777, is_bot=False, first_name="Member"),
            message=msg, data=EvCb(a=a, e=1).pack()))

    await dp.feed_update(bot, press(-999, "mu"))       # not an editor chat -> rejected by the guard
    assert answers[-1] and "Только для админов" in answers[-1]
    assert app.repo.channel_mode(ev.channel_id) != "off"
    await dp.feed_update(bot, press(GROUP, "mu"))      # editor chat -> works
    assert app.repo.channel_mode(ev.channel_id) == "off"
    assert posted and posted[-1][0] == GROUP and "заглушил" in posted[-1][1]
    await bot.session.close()


async def test_image_fetcher_reads_whole_body():
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from app.main import make_image_fetcher
    big = bytes([0x89]) + b"PNG" + b"x" * (3 * 1024 * 1024)

    async def img(request):
        resp = web.StreamResponse()
        await resp.prepare(request)
        for i in range(0, len(big), 100_000):  # arrives in many pieces
            await resp.write(big[i:i + 100_000])
        return resp
    app = web.Application()
    app.router.add_get("/img.png", img)
    server = TestServer(app)
    await server.start_server()
    import aiohttp
    async with aiohttp.ClientSession() as s:
        assert await make_image_fetcher(s)(str(server.make_url("/img.png"))) == big
        assert await make_image_fetcher(s, max_bytes=1024)(str(server.make_url("/img.png"))) is None
    await server.close()
