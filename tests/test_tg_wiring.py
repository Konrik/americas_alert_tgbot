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
