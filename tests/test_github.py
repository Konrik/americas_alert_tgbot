"""GitHub release monitor: parsing, rendering, add / check / delete, /github through the dispatcher."""
from __future__ import annotations

from typing import Any

from aiogram.types import Chat, Message, Update, User

from app.context import AppContext
from app.core.github import GitHubError, GitHubWatcher, RepoNotFound, clean_markdown, parse_spec, render_release
from tests.conftest import ADMIN, ADMIN2, GROUP

REPO = "trustno1-coder/VIctory-NVIDIA"


def rel(rid: int, tag: str, day: int, body: str = "", **kw: Any) -> dict:
    return {"id": rid, "tag_name": tag, "name": tag, "draft": False, "prerelease": False,
            "published_at": f"2026-11-{day:02d}T12:00:00Z", "html_url": f"https://github.com/{REPO}/releases/tag/{tag}",
            "author": {"login": "trustno1-coder"}, "body": body,
            "assets": [{"name": "victory.exe", "size": 16_762_368,
                        "browser_download_url": f"https://github.com/{REPO}/releases/download/{tag}/victory.exe"}],
            **kw}


class FakeGitHub(GitHubWatcher):
    """GitHub API replaced by an in-memory list of releases (newest first, like the real API)."""

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.releases_data: list[dict] = []
        self.calls: list[tuple[str, str | None]] = []
        self.error: Exception | None = None

    async def api_get(self, path: str, etag: str | None = None):
        self.calls.append((path, etag))
        if self.error:
            raise self.error
        if path == f"/repos/{REPO.lower()}" or path == f"/repos/{REPO}":
            return 200, {"full_name": REPO}, None
        if path.startswith("/repos/nobody/"):
            raise RepoNotFound("репозиторий не найден")
        cur = f'W/"{len(self.releases_data)}"'
        if etag == cur:
            return 304, None, etag
        return 200, list(self.releases_data), cur


def watcher(app) -> FakeGitHub:
    return FakeGitHub(app.repo, app.delivery, app.llm, app.settings)


def test_parse_spec():
    assert parse_spec("https://github.com/trustno1-coder/VIctory-NVIDIA/releases/") == REPO
    assert parse_spec("github.com/a-b/c.d.git") == "a-b/c.d"
    assert parse_spec("owner/repo") == "owner/repo"
    assert parse_spec("http://www.github.com/o/r?tab=x") == "o/r"
    assert parse_spec("https://gitlab.com/o/r") is None
    assert parse_spec("just-text") is None


def test_render_quote_first_then_summary():
    body = "## Fixed\n\n- **Broken heads:** a `copy-back` setting\n- [PR](https://x.y/1) merged\n![img](https://i.png)"
    assert clean_markdown(body) == "Fixed\n\n• Broken heads: a copy-back setting\n• PR merged"
    parts = render_release(REPO, rel(1, "v2026.11.30.02", 30, body, prerelease=True), ["Починили головы."], "done")
    text = parts[0]
    assert text.index("<blockquote>") < text.index("📝 Починили головы.")
    assert "🧪 pre-release" in text and "v2026.11.30.02" in text and "30.11.2026 15:00 МСК" in text
    assert '<a href="https://github.com/trustno1-coder/VIctory-NVIDIA/releases/download/v2026.11.30.02/victory.exe">' \
           'victory.exe</a> (16.0 MB)' in text
    long = render_release(REPO, rel(1, "v1", 30, "x " * 2000), [], "unavailable")[0]
    assert "<blockquote expandable>" in long and "без сводки" in long and len(long) < 4096


async def test_add_marks_existing_then_posts_only_new(app):
    gh = watcher(app)
    gh.releases_data = [rel(2, "v2", 29), rel(1, "v1", 28)]
    full, latest, existed = await gh.add(f"https://github.com/{REPO.lower()}/releases/", chat_id=GROUP,
                                         topic_id=None, chat_title="Group", user_id=ADMIN)
    assert (full, latest["tag_name"], existed) == (REPO, "v2", False)
    assert await gh.check(REPO) == []
    await app.queue.drain(timeout=2)
    assert app.sender.sends() == []                        # old releases are never posted
    assert gh.calls[-1][1] is not None                     # conditional request with the stored ETag

    app.llm.responses = [{"summary": ["Исправлены головы.", "Новый флаг VICTORY_NATIVE_WIDE."]}]
    gh.releases_data.insert(0, rel(3, "v3", 30, "A hotfix. **Fixed** heads."))
    posted = await gh.check(REPO)
    await app.queue.drain(timeout=2)
    assert [r["tag_name"] for r in posted] == ["v3"]
    sent = app.sender.sends(GROUP)
    assert len(sent) == 1 and "v3" in sent[0].text
    assert sent[0].text.index("A hotfix. Fixed heads.") < sent[0].text.index("📝 Исправлены головы.")
    assert "• Новый флаг" in sent[0].text
    assert sent[0].markup.inline_keyboard[0][0].url.endswith("/releases/tag/v3")
    assert app.sender.sends(ADMIN) == []                   # admin_copy=moderation_only: group only
    row = await app.repo.gh_get(REPO.lower())
    assert row.last_tag == "v3" and row.last_error is None

    assert await gh.check(REPO) == []                      # no duplicates
    await app.queue.drain(timeout=2)
    assert len(app.sender.sends(GROUP)) == 1


async def test_dm_add_goes_to_admins_and_llm_down(app):
    gh = watcher(app)
    await gh.add(REPO, chat_id=None, topic_id=None, chat_title=None, user_id=ADMIN)
    app.llm.fail = True
    gh.releases_data = [rel(5, "v5", 30, "notes")]
    await gh.check(REPO)
    await app.queue.drain(timeout=2)
    assert app.sender.sends(GROUP) == []
    for a in (ADMIN, ADMIN2):
        assert len(app.sender.sends(a)) == 1 and "без сводки" in app.sender.sends(a)[0].text


async def test_admin_copy_all_and_burst_cap(app):
    await app.repo.set_kv("admin_copy", "all")
    gh = watcher(app)
    await gh.add(REPO, chat_id=GROUP, topic_id=7, chat_title="G", user_id=ADMIN)
    gh.releases_data = [rel(100 + i, f"v{i}", 1 + i) for i in range(8)][::-1]
    posted = await gh.check(REPO)
    await app.queue.drain(timeout=2)
    assert [r["tag_name"] for r in posted] == ["v3", "v4", "v5", "v6", "v7"]   # newest 5, oldest first
    assert len(app.sender.sends(GROUP)) == 5 and app.sender.sends(GROUP)[0].topic_id == 7
    assert len(app.sender.sends(ADMIN)) == 5


async def test_errors_are_stored_and_delete(app):
    gh = watcher(app)
    await gh.add(REPO, chat_id=GROUP, topic_id=None, chat_title="G", user_id=ADMIN)
    gh.error = GitHubError("лимит запросов GitHub API исчерпан")
    assert await gh.check(REPO) == []
    assert "лимит" in (await app.repo.gh_get(REPO)).last_error
    gh.error = None
    try:
        await gh.add("nobody/none", chat_id=None, topic_id=None, chat_title=None, user_id=ADMIN)
        raise AssertionError("expected RepoNotFound")
    except RepoNotFound:
        pass
    assert await app.repo.gh_delete(REPO.upper()) is True
    assert await app.repo.gh_repos() == [] and await app.repo.gh_seen(REPO) == set()


async def test_github_command_through_dispatcher(app, monkeypatch):
    from app.tg import user as user_mod
    from app.tg.admin import github, moderation, servers, system
    from app.tg.bot import create_bot, create_dispatcher
    for r in (system.router, servers.router, github.router, moderation.router, user_mod.router):
        r._parent_router = None
    gh = watcher(app)
    gh.releases_data = [rel(2, "v2026.11.30.02", 30, "notes")]
    ctx = AppContext(settings=app.settings, repo=app.repo, queue=app.queue, delivery=app.delivery,
                     llm=app.llm, worker=app.worker, router=app.router, github=gh)  # type: ignore[arg-type]
    dp = create_dispatcher(ctx)
    bot = create_bot("123456:" + "A" * 35)
    answers: list[tuple[int, str]] = []

    async def fake_answer(self, text, **kw):
        answers.append((self.chat.id, text))
    monkeypatch.setattr(Message, "answer", fake_answer)

    def cmd(user_id: int, chat_id: int, text: str) -> Update:
        chat = Chat(id=chat_id, type="private") if chat_id > 0 else Chat(id=chat_id, type="group", title="Leaks")
        return Update(update_id=3, message=Message(message_id=9, date=1764400000, chat=chat, text=text,
                                                   from_user=User(id=user_id, is_bot=False, first_name="x")))

    await dp.feed_update(bot, cmd(999, GROUP, f"/github add {REPO}"))     # not an admin: ignored
    assert answers == [] and await app.repo.gh_repos() == []
    await dp.feed_update(bot, cmd(ADMIN, GROUP, f"/github add https://github.com/{REPO}/releases/"))
    assert "Слежу за <b>trustno1-coder/VIctory-NVIDIA</b>" in answers[-1][1] and "v2026.11.30.02" in answers[-1][1]
    assert (await app.repo.gh_get(REPO)).chat_id == GROUP
    await dp.feed_update(bot, cmd(ADMIN, GROUP, "/github status"))
    assert "1. <a" in answers[-1][1] and "сюда" in answers[-1][1] and "30.11.2026" in answers[-1][1]
    await dp.feed_update(bot, cmd(ADMIN, ADMIN, "/github show 1"))
    await app.queue.drain(timeout=2)
    assert len(app.sender.sends(ADMIN)) == 1 and "v2026.11.30.02" in app.sender.sends(ADMIN)[0].text
    await dp.feed_update(bot, cmd(ADMIN, ADMIN, "/github del 1"))
    assert "Больше не слежу" in answers[-1][1] and await app.repo.gh_repos() == []
    await dp.feed_update(bot, cmd(ADMIN, GROUP, "/editors add 999"))
    assert GROUP not in app.repo.editor_chats()
    for other in (GROUP - 1, 999):
        await dp.feed_update(bot, cmd(999, other, f"/github add {REPO}"))
    assert not await app.repo.gh_repos()
    await dp.feed_update(bot, cmd(999, GROUP, f"/github add {REPO}"))
    assert await app.repo.gh_subscribed(REPO, GROUP, None)
    await dp.feed_update(bot, cmd(999, GROUP, "/github del 1"))
    assert await app.repo.gh_get(REPO)
    await dp.feed_update(bot, cmd(ADMIN, GROUP, "/editors remove 999"))
    await dp.feed_update(bot, cmd(ADMIN, GROUP, "/github del 1"))
    await dp.feed_update(bot, cmd(999, GROUP, f"/github add {REPO}"))
    assert not await app.repo.gh_repos()
    await bot.session.close()



async def test_gtahub_groups_and_451(app):
    from app.core.github import RestrictedRelease, release_kb
    gh = watcher(app)
    name = "git.gtahub.st/skuza/vodka"
    assert parse_spec("https://" + name + "/releases") == name
    assert parse_spec("https://" + name) == name
    assert parse_spec("https://git.gtahub.st/larp-more-better/larp-more-better")
    assert parse_spec("https://git.gtahub.st.evil.com/skuza/vodka") is None
    assert parse_spec("https://git.gtahub.st/skuza/..") is None
    url = "https://" + name + "/releases/tag/v2"
    items = [rel(1, "v1", 1)]

    async def get(repo, *, releases=False, etag=None):
        assert repo == name
        return 200, items if releases else {"full_name": "skuza/vodka"}, None

    gh.hub_get = get
    for group in (GROUP, GROUP-1, GROUP):
        await gh.add(name, chat_id=group, topic_id=7, chat_title="g", user_id=ADMIN)
    assert len(await app.repo.gh_destinations(name)) == 2
    assert not await gh.check(name)
    items.append(rel(2, "v2", 2, html_url=url))
    assert len(await gh.check(name)) == 1
    await app.queue.drain(timeout=2)
    for group in (GROUP, GROUP-1):
        assert len(app.sender.sends(group)) == 1
        assert app.sender.sends(group)[0].topic_id == 7
    assert "GTAHub" in release_kb(items[-1]).inline_keyboard[0][0].text
    await app.repo.gh_unsubscribe((await app.repo.gh_destinations(name))[0])
    assert len(await app.repo.gh_destinations(name)) == 1
    await gh.add(REPO, chat_id=GROUP, topic_id=None, chat_title="g", user_id=ADMIN)
    gh.error = RestrictedRelease("HTTP 451")
    await gh.check(REPO)
    count = len(gh.calls)
    await gh.check_all()
    assert len(gh.calls) == count
    await app.repo.gh_update(REPO, checked_at=1)
    gh.error = None
    await gh.check(REPO)
    assert len(gh.calls) == count + 1
    assert (await app.repo.gh_get(REPO)).last_error is None


async def test_hub_uses_separate_client_without_github_credentials(app):
    class Response:
        status = 200
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def json(self):
            return [{"id": 42}]

    class Hub:
        def get(self, url, **kw):
            assert url == "https://git.gtahub.st/api/v1/repos/skuza/vodka/releases?limit=5"
            assert "Authorization" not in kw["headers"]
            assert kw["allow_redirects"] is False
            return Response()

    gh = GitHubWatcher(app.repo, app.delivery, app.llm, app.settings, hub_session=Hub())
    assert await gh.releases("git.gtahub.st/skuza/vodka") == (200, [{"id": 42}], None)
