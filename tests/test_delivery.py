"""Audiences, moderation, keyboards, subscriber filters, 403, edits of every delivery."""
from types import SimpleNamespace

from app.db.repo import DEFAULT_CATEGORIES
from app.tg.admin.middleware import AdminCallbackGuard, AdminOnlyMiddleware
from app.tg.callbacks import ADMIN_PREFIXES, EvCb, GCb, SCb
from app.tg.keyboards import notification_kb
from tests.conftest import ADMIN, ADMIN2, CHANDLER, GROUP, GUILD, load
from tests.test_router import fresh, trust_all

SUB1, SUB2, SUB3 = 1001, 1002, 1003


def callback_datas(markup) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]


async def add_subs(app):
    for uid in (SUB1, SUB2, SUB3):
        await app.repo.upsert_user(uid, f"user{uid}")
    await app.repo.set_subscription(SUB1, GUILD, DEFAULT_CATEGORIES, False)
    await app.repo.set_subscription(SUB2, GUILD, {"LEAK"}, True)      # only leaks, silent
    await app.repo.set_subscription(SUB3, GUILD, DEFAULT_CATEGORIES, False)
    await app.repo.update_user(SUB3, banned=True)


async def test_trusted_goes_to_group_and_subscribers(app):
    await trust_all(app)
    await add_subs(app)
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.settle()
    assert len(app.sender.sends(GROUP)) == 1
    assert len(app.sender.sends(SUB1)) == 1
    assert app.sender.sends(SUB2) == []      # RELEASE not in SUB2's categories
    assert app.sender.sends(SUB3) == []      # banned
    assert app.sender.sends(ADMIN) == []     # ADMIN_COPY=moderation_only -> nothing to moderate
    # summary edit reached every recipient
    assert app.sender.edits(GROUP) and app.sender.edits(SUB1)
    deliveries = await app.repo.deliveries(1)
    assert {d.audience for d in deliveries} == {"group", "subscriber"}


async def test_untrusted_strict_only_admins_until_approved(app):
    await add_subs(app)
    await app.repo.add_domain("*", "fluxerusercontent.com")
    await app.router.on_message(fresh("attachment_post.json"))  # author "newdev" is not trusted
    await app.settle()
    assert app.sender.sends(GROUP) == [] and app.sender.sends(SUB1) == []
    for admin in (ADMIN, ADMIN2):
        s = app.sender.sends(admin)
        assert len(s) == 1 and "На модерации" in s[0].text
        assert EvCb(a="ok", e=1).pack() in callback_datas(s[0].markup)
    ev = await app.repo.get_event(1)
    assert ev.status == "pending_moderation"

    await app.delivery.approve(1)
    await app.settle()
    assert len(app.sender.sends(GROUP)) == 1 and len(app.sender.sends(SUB1)) == 1
    assert app.sender.sends(GROUP)[0].silent  # unverified author -> quiet push
    assert "непроверенный автор" in app.sender.sends(GROUP)[0].text
    assert (await app.repo.get_event(1)).status == "sent"
    # admin copies were edited to show the result, approve buttons gone
    last_admin_edit = app.sender.edits(ADMIN)[-1]
    assert "Разослано после модерации" in last_admin_edit.text
    assert EvCb(a="ok", e=1).pack() not in callback_datas(last_admin_edit.markup)


async def test_trusted_author_untrusted_domain_is_moderated(app):
    await app.repo.set_author_trust(GUILD, CHANDLER, "chandler", True)
    await app.router.on_message(fresh("announcement_everyone.json"))  # gofile/mega not whitelisted
    await app.settle()
    assert app.sender.sends(GROUP) == []
    assert "домены вне белого списка" in app.sender.sends(ADMIN)[0].text


async def test_reject(app):
    await app.router.on_message(fresh("attachment_post.json"))
    await app.settle()
    await app.delivery.reject(1)
    await app.settle()
    assert app.sender.sends(GROUP) == []
    assert (await app.repo.get_event(1)).status == "rejected"
    assert "Отклонено" in app.sender.edits(ADMIN)[-1].text


async def test_relaxed_sends_unverified_with_marks(app):
    await app.repo.update_guild(GUILD, moderation="relaxed")
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.settle()
    s = app.sender.sends(GROUP)
    assert len(s) == 1 and "⚠️" in s[0].text and "непроверенный автор" in s[0].text and s[0].silent


async def test_admin_copy_all(app):
    await trust_all(app)
    await app.repo.set_kv("admin_copy", "all")
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.settle()
    a = app.sender.sends(ADMIN)
    assert len(a) == 1 and EvCb(a="tr", e=1).pack() in callback_datas(a[0].markup)


async def test_no_admin_buttons_for_group_or_subscribers(app):
    await trust_all(app)
    await add_subs(app)
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.settle()
    for c in app.sender.sends(GROUP) + app.sender.sends(SUB1) + app.sender.edits(GROUP) + app.sender.edits(SUB1):
        for data in callback_datas(c.markup):
            assert data.split(":")[0] not in ADMIN_PREFIXES
    ev = await app.repo.get_event(1)
    ev.status = "pending_moderation"
    assert callback_datas(notification_kb(ev, "group", "https://w")) == []
    sub = callback_datas(notification_kb(ev, "subscriber", "https://w"))
    assert sub == [SCb(a="unsub", g=GUILD).pack()]
    admin = callback_datas(notification_kb(ev, "admin", "https://w"))
    assert {d.split(":")[0] for d in admin} == {"ev"}
    url = notification_kb(ev, "group", "https://w").inline_keyboard[0][0].url
    assert url == f"https://w/channels/{GUILD}/{ev.channel_id}/{ev.message_id}"


async def test_service_messages_never_to_group(app):
    await app.delivery.notify_admins("boom")
    await app.settle()
    assert app.sender.sends(GROUP) == []
    assert len(app.sender.sends(ADMIN)) == 1 and len(app.sender.sends(ADMIN2)) == 1


async def test_subscriber_category_filter_leak(app):
    await trust_all(app)
    await add_subs(app)
    app.llm.default = {"relevant": True, "items": [{"type": "LEAK", "text": "Слили карту"}]}
    m = fresh("announcement_everyone.json", content="leaked map: https://gofile.io/d/zzz")
    await app.router.on_message(m)
    await app.settle()
    assert len(app.sender.sends(SUB2)) == 1 and app.sender.sends(SUB2)[0].silent  # SUB2 is silent
    assert len(app.sender.sends(SUB1)) == 1


async def test_paused_subscriber_skipped(app):
    import time
    await trust_all(app)
    await add_subs(app)
    await app.repo.update_user(SUB1, paused_until=int(time.time()) + 3600)
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.settle()
    assert app.sender.sends(SUB1) == []


async def test_403_deactivates_user(app):
    await trust_all(app)
    await add_subs(app)
    app.sender.forbidden.add(SUB1)
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.settle()
    assert (await app.repo.get_user(SUB1)).active is False
    # never sent again
    await app.router.on_message(fresh("announcement_everyone.json", id="1300000000000009999",
                                      content="v0.4.3 https://gofile.io/d/new"))
    await app.settle()
    assert app.sender.sends(SUB1) == []
    assert len(app.sender.sends(GROUP)) == 2


async def test_no_group_configured_only_admins_and_subs(tmp_path):
    from tests.conftest import build_app
    a = await build_app(tmp_path, tg_default_chat_id=None)
    try:
        await trust_all(a)
        await add_subs(a)
        await a.router.on_message(fresh("announcement_everyone.json"))
        await a.settle()
        assert {c.chat_id for c in a.sender.sends()} == {SUB1}
    finally:
        await a.worker.stop()
        await a.repo.close()


async def test_guild_bound_to_topic(app):
    await trust_all(app)
    await app.repo.update_guild(GUILD, tg_chat_id=-200, tg_topic_id=55)
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.settle()
    s = app.sender.sends(-200)
    assert len(s) == 1 and s[0].topic_id == 55 and app.sender.sends(GROUP) == []


async def test_edit_reaches_all_deliveries(app):
    await trust_all(app)
    await add_subs(app)
    await app.repo.set_kv("admin_copy", "all")
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.settle()
    app.sender.calls.clear()
    ev = await app.repo.get_event(1)
    ev.text = "новая сводка"
    await app.repo.save_event(ev)
    n = await app.delivery.refresh(1)
    assert n == 4  # admin x2 + group + SUB1
    assert {c.chat_id for c in app.sender.edits()} == {ADMIN, ADMIN2, GROUP, SUB1}
    assert all("новая сводка" in c.text for c in app.sender.edits())


# ------------------------------------------------------------------ callback access control
class FakeCallback:
    def __init__(self, user_id: int, data: str) -> None:
        self.from_user = SimpleNamespace(id=user_id)
        self.data = data
        self.answered = None

    async def answer(self, text=None, show_alert=False):
        self.answered = text


async def test_callback_guard_rejects_non_admin():
    guard = AdminCallbackGuard([ADMIN])
    called = []

    async def handler(event, data):
        called.append(event.data)
        return "ok"

    for data in (EvCb(a="ok", e=1).pack(), GCb(a="tog", g="1").pack(), "u:ban:5:0", "st:copy"):
        cb = FakeCallback(999, data)
        assert await guard(handler, cb, {}) is None
        assert "Только для админов" in cb.answered
    assert called == []
    assert await guard(handler, FakeCallback(ADMIN, EvCb(a="ok", e=1).pack()), {}) == "ok"
    assert await guard(handler, FakeCallback(999, SCb(a="menu").pack()), {}) == "ok"  # subscriber buttons pass


async def test_admin_only_inner_middleware():
    from aiogram.types import CallbackQuery, User
    mw = AdminOnlyMiddleware([ADMIN])

    async def handler(event, data):
        return "ok"

    cb = CallbackQuery(id="1", from_user=User(id=5, is_bot=False, first_name="x"), chat_instance="c", data="g:card:1:0")
    answered = {}

    async def fake_answer(*a, **k):
        answered["x"] = a or k
    object.__setattr__(cb, "answer", fake_answer)
    assert await mw(handler, cb, {}) is None and answered
    _ = load


# ------------------------------------------------------------------ editor-mode group (/editors)
class FakeChatCallback(FakeCallback):
    def __init__(self, user_id: int, data: str, chat_id: int) -> None:
        super().__init__(user_id, data)
        self.message = SimpleNamespace(chat=SimpleNamespace(id=chat_id, type="supergroup"))


async def test_editor_group_gets_admin_buttons(app):
    await trust_all(app)
    await app.repo.set_editor_chat(GROUP, True)
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.settle()
    s = app.sender.sends(GROUP)
    assert len(s) == 1
    datas = callback_datas(s[0].markup)
    for a in ("tr", "mu", "ed", "bad"):
        assert EvCb(a=a, e=1).pack() in datas
    assert {d.audience for d in await app.repo.deliveries(1)} >= {"editors"}
    assert all(EvCb(a="ed", e=1).pack() in callback_datas(c.markup) for c in app.sender.edits(GROUP))
    await app.repo.set_editor_chat(GROUP, False)
    assert GROUP not in app.repo.editor_chats()


async def test_editor_group_moderates_pending(app):
    await app.repo.set_editor_chat(GROUP, True)
    await app.repo.add_domain("*", "fluxerusercontent.com")
    await app.router.on_message(fresh("attachment_post.json"))  # untrusted author, strict
    await app.settle()
    s = app.sender.sends(GROUP)
    assert len(s) == 1 and EvCb(a="ok", e=1).pack() in callback_datas(s[0].markup)
    await app.delivery.approve(1)
    await app.settle()
    assert len(app.sender.sends(GROUP)) == 1          # edited in place, not sent twice
    assert EvCb(a="ok", e=1).pack() not in callback_datas(app.sender.edits(GROUP)[-1].markup)


async def test_callback_guard_allows_post_buttons_in_editor_chat():
    guard = AdminCallbackGuard([ADMIN])
    ctx = SimpleNamespace(repo=SimpleNamespace(editor_chats=lambda: {GROUP}))

    async def handler(event, data):
        return "ok"

    assert await guard(handler, FakeChatCallback(999, EvCb(a="mu", e=1).pack(), GROUP), {"ctx": ctx}) == "ok"
    cb = FakeChatCallback(999, EvCb(a="mu", e=1).pack(), -555)
    assert await guard(handler, cb, {"ctx": ctx}) is None and "Только для админов" in cb.answered
    cb = FakeChatCallback(999, GCb(a="tog", g="1").pack(), GROUP)   # other admin buttons stay admin-only
    assert await guard(handler, cb, {"ctx": ctx}) is None


async def test_editor_member_buttons_only_for_events_in_that_chat(app):
    from app.tg.admin import moderation
    await trust_all(app)
    await app.repo.set_editor_chat(GROUP, True)
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.settle()
    ev = await app.repo.get_event(1)
    posted = []

    async def answer(text=None, show_alert=False, **kw):
        cb.answered = text

    async def post(text, **kw):
        posted.append(text)

    ctx = SimpleNamespace(repo=app.repo, settings=app.settings, delivery=app.delivery)
    member = SimpleNamespace(id=4242, full_name="Member")
    # a chat where the event was not posted -> refused
    cb = SimpleNamespace(from_user=member, answer=answer, answered=None,
                         message=SimpleNamespace(chat=SimpleNamespace(id=-777, type="supergroup"), answer=post))
    await moderation.cb_event(cb, EvCb(a="mu", e=1), None, ctx)
    assert "не из этого чата" in cb.answered and app.repo.channel_mode(ev.channel_id) != "off"
    # the editors' group -> works and is announced in the group
    cb = SimpleNamespace(from_user=member, answer=answer, answered=None,
                         message=SimpleNamespace(chat=SimpleNamespace(id=GROUP, type="supergroup"), answer=post))
    await moderation.cb_event(cb, EvCb(a="mu", e=1), None, ctx)
    assert app.repo.channel_mode(ev.channel_id) == "off"
    assert posted and "Member" in posted[-1] and "заглушил" in posted[-1]


def test_admin_keyboard_edit_and_moderation_buttons():
    from app.db.repo import EventRow
    base = dict(id=7, guild_id="g", channel_id="c", message_id="m", category="RELEASE", text="", links=[],
                hashes=[], ts=0, author_id="u", author_name="a", kind="instant", source={}, meta={})
    for status, has_ed, has_ok in (("sent", True, False), ("pending_moderation", True, True), ("rejected", False, False)):
        d = callback_datas(notification_kb(EventRow(status=status, **base), "admin", "https://w"))
        assert (EvCb(a="ed", e=7).pack() in d) is has_ed, status
        assert (EvCb(a="ok", e=7).pack() in d) is has_ok, status
        assert EvCb(a="bad", e=7).pack() in d


# ------------------------------------------------------------------ image attachments -> album under the post
async def test_images_sent_as_album_once_uploaded(app):
    from app.core.router import image_attachments
    await trust_all(app)
    await app.repo.set_kv("admin_copy", "all")
    fetched = []

    async def fetch(url):
        fetched.append(url)
        return b"PNGDATA"
    app.delivery.fetch_image = fetch
    att = [{"id": "a1", "filename": "shot.png", "url": "https://fluxerusercontent.com/a/shot.png?ex=1",
            "size": 1000, "content_type": "image/png"},
           {"id": "a2", "filename": "huge.jpg", "url": "https://fluxerusercontent.com/a/huge.jpg",
            "size": 50 * 1024 * 1024, "content_type": "image/jpeg"},
           {"id": "a3", "filename": "tool.zip", "url": "https://fluxerusercontent.com/a/tool.zip", "size": 10}]
    msg = fresh("announcement_everyone.json", attachments=att)
    assert [i["name"] for i in image_attachments([msg])] == ["shot.png"]   # too big / not an image -> skipped
    await app.router.on_message(msg)
    await app.settle()
    calls = app.sender.photo_calls
    chats = {c[0] for c in calls}
    assert GROUP in chats and ADMIN in chats
    assert fetched == ["https://fluxerusercontent.com/a/shot.png?ex=1"]          # downloaded once
    uploads = [c for c in calls if not isinstance(c[1][0], str)]
    assert len(uploads) == 1 and uploads[0][1] == [("shot.png", b"PNGDATA")]    # uploaded once
    assert all(c[1] == ["fid-shot.png"] for c in calls if c is not uploads[0])  # then file_id
    post = app.sender.sends(GROUP)[0]
    assert next(c for c in calls if c[0] == GROUP)[2] == post.message_id         # reply to the post
    assert "shot.png" not in post.text and "tool.zip" in post.text
