"""Router: each channel mode with a mock LLM and a mock Telegram."""
import time

from app.fluxer.models import Message
from tests.conftest import ADMIN, CH_ANN, CH_DIGEST, CH_GENERAL, CH_HASHES, CH_SUMMARY, CHANDLER, GROUP, GUILD, load


async def trust_all(app):
    await app.repo.set_author_trust(GUILD, CHANDLER, "chandler", True)
    for d in ("gofile.io", "mega.nz", "whiplash.example.com", "pixeldrain.com", "fluxerusercontent.com"):
        await app.repo.add_domain("*", d)


def fresh(name: str, **over) -> Message:
    d = load(name)
    d.update(over)
    return Message.from_dict(d)


async def test_off_channel_ignored(app):
    await app.router.on_message(fresh("general_junk.json"))
    await app.settle()
    assert app.sender.calls == []
    assert await app.repo.get_seen("1300000000000000020") is None


async def test_instant_push_then_summary_edit(app):
    await trust_all(app)
    t0 = time.perf_counter()
    await app.router.handle_dispatch("MESSAGE_CREATE", load("announcement_everyone.json"))
    await app.settle()
    group_sends = app.sender.sends(GROUP)
    assert len(group_sends) == 1
    first = group_sends[0]
    assert time.perf_counter() - t0 < 2.0
    assert "RELEASE" in first.text and "#announcements" in first.text and "chandler ✅" in first.text
    assert "https://gofile.io/d/AbCd12" in first.text and "v0.4.2" in first.text
    assert "⚠️" not in first.text
    assert not first.silent  # trusted author -> loud
    # LLM summary edited into the same post
    edits = app.sender.edits(GROUP)
    assert edits and edits[-1].message_id == first.message_id
    assert "Вышел билд 0.4.2." in edits[-1].text
    # hashes/links never sent to the LLM? links are in the source text, but the LLM is told not to rewrite them;
    # the rendered links come from regex, not from the LLM:
    assert "https://gofile.io/d/AbCd12" in edits[-1].text


async def test_instant_no_trigger_is_not_pushed(app):
    await app.router.on_message(fresh("general_junk.json", channel_id=CH_ANN, content="thanks everyone for 2000 members"))
    await app.settle()
    assert app.sender.calls == []


def chatter(text: str) -> Message:
    # trusted author (see trust_all) so moderation does not hold the post back
    return fresh("general_junk.json", channel_id=CH_ANN, content=text,
                 author={"id": CHANDLER, "username": "chandler"})


async def test_instant_keyword_only_not_news_is_not_pushed(app):
    app.llm.default = {"relevant": False, "items": []}
    await app.router.on_message(chatter("guys do you know how to do my own build?"))
    await app.settle()
    assert len(app.llm.prompts) == 1      # the LLM was asked before any push
    assert app.sender.calls == []


async def test_instant_keyword_only_news_is_pushed_with_summary(app):
    await trust_all(app)
    app.llm.default = {"relevant": True, "items": [{"type": "RELEASE", "text": "Новый билд от автора X."}]}
    await app.router.on_message(chatter("new build is up, grab it in the pins"))
    await app.settle()
    s = app.sender.sends(GROUP)
    assert len(s) == 1 and "Новый билд от автора X." in s[0].text
    assert "сводка готовится" not in s[0].text


async def test_instant_keyword_only_llm_fails_still_pushes(app):
    await trust_all(app)
    app.llm.fail = True                   # available, but the call fails -> fail open
    await app.router.on_message(chatter("new build is up, grab it in the pins"))
    await app.settle()
    s = app.sender.sends(GROUP)
    assert len(s) == 1 and "без сводки" in s[0].text and "grab it in the pins" in s[0].text


async def test_instant_keyword_only_pushes_at_once_when_llm_down(app):
    await trust_all(app)
    app.llm.available = False
    app.llm.fail = True
    await app.router.on_message(chatter("new build is up, grab it in the pins"))
    await app.settle()
    assert len(app.sender.sends(GROUP)) == 1
    assert app.llm.prompts == []


async def test_instant_everyone_chatter_asks_llm_first(app):
    await trust_all(app)
    app.llm.default = {"relevant": False, "items": []}
    await app.router.on_message(chatter("@everyone We're getting closer to 35,000 members, thank you!"))
    await app.settle()
    assert len(app.llm.prompts) == 1 and app.sender.calls == []


def shot(name: str) -> dict:
    return {"id": name, "filename": name, "url": f"https://fluxerusercontent.com/attachments/1/2/{name}?ex=1",
            "size": 1000}


async def test_instant_screenshot_or_txt_alone_is_not_pushed(app):
    await trust_all(app)
    for i, name in enumerate(("image.png", "clip.gif", "message.txt")):
        m = fresh("general_junk.json", id=f"13000000000000099{i}", channel_id=CH_ANN, content="W GOONERS 4K no DLSS",
                  author={"id": CHANDLER, "username": "chandler"}, attachments=[shot(name)])
        await app.router.on_message(m)
    await app.settle()
    assert app.sender.calls == [] and app.llm.prompts == []


async def test_instant_real_file_and_magnet_push_at_once(app):
    await trust_all(app)
    app.llm.default = {"relevant": False, "items": []}
    await app.router.on_message(fresh("general_junk.json", id="1300000000000000981", channel_id=CH_ANN,
                                      content="mod menu", author={"id": CHANDLER, "username": "chandler"},
                                      attachments=[shot("Z-ROX_Mod_Menu.zip")]))
    await app.router.on_message(chatter(
        "@everyone magnet:?xt=urn:btih:a46e75b9feff01bbf4cd6542c279d514f533cb4a&dn=Whiplash&xl=55902208"))
    await app.settle()
    assert len(app.sender.sends(GROUP)) == 2


async def test_instant_multipart_announcement_merges_into_anchor(app):
    await trust_all(app)
    app.llm.default = {"relevant": True, "items": [{"type": "RELEASE", "text": "Вышел 0.4.2"},
                                                   {"type": "IMPORTANT", "text": "Сейвы 0.3 несовместимы"}]}
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.router.on_message(fresh("announcement_part2.json"))  # 40 s later, same author, no own trigger
    await app.settle()
    assert len(app.sender.sends(GROUP)) == 1   # part 2 did not produce a second push
    last_prompt = app.llm.prompts[-1]
    assert "OUT NOW" in last_prompt and "NOT compatible" in last_prompt  # merged block went to the LLM
    assert "Сейвы 0.3 несовместимы" in app.sender.edits(GROUP)[-1].text


async def test_edit_with_new_link_sends_urgent_update(app):
    await trust_all(app)
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.router.on_message(fresh("announcement_part2.json"))
    await app.settle()
    n_before = len(app.sender.sends(GROUP))
    await app.router.handle_dispatch("MESSAGE_UPDATE", load("edit_added_link.json"))
    await app.settle()
    sends = app.sender.sends(GROUP)
    assert len(sends) == n_before + 1
    assert "Ссылка добавлена правкой" in sends[-1].text
    assert "https://pixeldrain.com/u/Qw3rTy" in sends[-1].text
    assert "gofile" not in sends[-1].text  # only the NEW link


async def test_text_only_edit_updates_summary(app):
    await trust_all(app)
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.settle()
    sends_before = len(app.sender.sends())
    app.llm.responses = [{"relevant": True, "items": [{"type": "RELEASE", "text": "Исправленная сводка"}]}]
    upd = load("announcement_everyone.json")
    upd["content"] = upd["content"].replace("movement system", "movement system and new maps")
    upd["edited_timestamp"] = "2026-11-28T18:10:00+00:00"
    await app.router.handle_dispatch("MESSAGE_UPDATE", upd)
    await app.settle()
    assert len(app.sender.sends()) == sends_before  # no new post
    assert "Исправленная сводка" in app.sender.edits(GROUP)[-1].text
    assert "new maps" in app.llm.prompts[-1]


async def test_duplicate_message_and_reposted_link(app):
    await trust_all(app)
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.router.on_message(fresh("announcement_everyone.json"))  # gateway replay / backfill overlap
    await app.settle()
    assert len(app.sender.sends(GROUP)) == 1
    # somebody re-posts the same link a day later -> not sent again
    repost = fresh("general_junk.json", id="1300000000000000500", channel_id=CH_ANN,
                   author={"id": CHANDLER, "username": "chandler"}, content="https://gofile.io/d/AbCd12")
    await app.router.on_message(repost)
    await app.settle()
    assert len(app.sender.sends(GROUP)) == 1


async def test_summary_mode_relevant_and_none(app):
    await trust_all(app)
    app.router.merger.flush_delay = 0.05
    app.llm.responses = [{"relevant": False, "items": []}]
    await app.router.on_message(fresh("general_junk.json", channel_id=CH_SUMMARY, content="who wants pizza"))
    await app.settle()
    import asyncio
    await asyncio.sleep(0.1)
    await app.settle()
    assert app.sender.calls == []  # NONE -> nothing
    app.llm.responses = [{"relevant": True, "items": [{"type": "LEAK", "text": "Утёк скрин нового уровня"}]}]
    await app.router.on_message(fresh("general_junk.json", id="1300000000000000600", channel_id=CH_SUMMARY,
                                      author={"id": CHANDLER, "username": "chandler"},
                                      content="new level screenshot leaked: https://whiplash.example.com/img"))
    await asyncio.sleep(0.1)
    await app.settle()
    sends = app.sender.sends(GROUP)
    assert len(sends) == 1 and "LEAK" in sends[0].text and "Утёк скрин" in sends[0].text
    assert sends[0].silent  # summary posts are quiet


async def test_summary_mode_llm_down_sends_raw(app):
    import asyncio
    await trust_all(app)
    app.llm.fail = True
    app.router.merger.flush_delay = 0.05
    await app.router.on_message(fresh("general_junk.json", channel_id=CH_SUMMARY,
                                      author={"id": CHANDLER, "username": "chandler"}, content="dev note: X"))
    await asyncio.sleep(0.1)
    await app.settle()
    s = app.sender.sends(GROUP)
    assert len(s) == 1 and "без сводки" in s[0].text and "dev note: X" in s[0].text


async def test_instant_works_when_llm_down(app):
    await trust_all(app)
    app.llm.fail = True
    app.llm.available = False
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.settle()
    s = app.sender.sends(GROUP)
    assert len(s) == 1 and "gofile" in s[0].text


async def test_raw_mode_forwards_verbatim_and_stores_hashes(app):
    await trust_all(app)
    await app.router.on_message(fresh("hashes_post.json"))
    await app.settle()
    s = app.sender.sends(GROUP)
    assert len(s) == 1
    assert "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08" in s[0].text
    assert app.llm.prompts == []  # raw never touches the LLM
    found = await app.repo.find_hashes(GUILD, ["whiplash_v0.4.2.zip"])
    assert {h["algo"] for h in found} == {"SHA256", "MD5"}


async def test_known_hash_shown_next_to_file(app):
    await trust_all(app)
    await app.repo.set_author_trust(GUILD, "500000000000000077", "New Dev", True)
    await app.router.on_message(fresh("hashes_post.json"))
    await app.router.on_message(fresh("attachment_post.json"))  # attachment Whiplash_v0.4.2.zip
    await app.settle()
    post = app.sender.sends(GROUP)[-1].text
    assert "Whiplash_v0.4.2.zip" in post
    assert "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08" in post
    assert "из #file-hashes" in post


async def test_digest_mode(app):
    await trust_all(app)
    for i in range(3):
        await app.router.on_message(fresh("general_junk.json", id=f"13000000000000007{i}", channel_id=CH_DIGEST,
                                          content=f"tester note {i}"))
    await app.settle()
    assert app.sender.calls == [] and await app.repo.digest_size() == 3
    app.llm.responses = [{"relevant": True, "items": [{"type": "IMPORTANT", "text": "Тестеры жалуются на краши"}]}]
    assert await app.router.run_digests() == 1
    await app.settle()
    s = app.sender.sends(GROUP)
    assert len(s) == 1 and "Дайджест: 3" in s[0].text and "краши" in s[0].text
    assert await app.repo.digest_size() == 0


async def test_new_channel_and_guild_notifications_go_to_admins_only(app):
    await app.router.handle_dispatch("CHANNEL_CREATE", {"id": "200000000000000077", "guild_id": GUILD, "type": 0,
                                                        "name": "leaks"})
    await app.router.handle_dispatch("GUILD_CREATE", {"id": "100000000000000002",
                                                      "properties": {"id": "100000000000000002", "name": "Other"},
                                                      "channels": [{"id": "3", "type": 0, "name": "news"}]})
    await app.settle()
    assert app.sender.sends(GROUP) == []
    texts = [c.text for c in app.sender.sends(ADMIN)]
    assert any("Новый канал" in t and "#leaks" in t for t in texts)
    assert any("Новый сервер" in t and "Other" in t for t in texts)


async def test_bad_feedback_examples_reach_prompt(app):
    await trust_all(app)
    await app.router.on_message(fresh("announcement_everyone.json"))
    await app.settle()
    await app.repo.add_feedback("1300000000000000001", "bad")
    await app.router.on_message(fresh("attachment_post.json"))
    await app.settle()
    assert "Такое присылать не нужно" in app.llm.prompts[-1]
    assert "Уже отправлено" in app.llm.prompts[-1]  # sent_items from the first summary


async def test_backlog_burst_becomes_one_summary(app):
    await trust_all(app)
    msgs = [fresh("general_junk.json", id=str(1300000000000001000 + i), channel_id=CH_ANN,
                  author={"id": CHANDLER, "username": "chandler"}, content=f"update {i} build {i}")
            for i in range(25)]
    await app.router.on_backlog(CH_ANN, msgs)
    await app.settle()
    s = app.sender.sends(GROUP)
    assert len(s) == 1 and "Пропущено сообщений: 25" in s[0].text
    assert app.repo.channels[CH_ANN].last_message_id == "1300000000000001024"


async def test_general_channel_set_last_id_not_touched_when_off(app):
    await app.router.on_message(fresh("general_junk.json"))
    assert app.repo.channels[CH_GENERAL].last_message_id is None


async def test_hashes_channel_edit_updates_post(app):
    await trust_all(app)
    await app.router.on_message(fresh("hashes_post.json"))
    await app.settle()
    upd = load("hashes_post.json")
    upd["content"] += "\nSHA1: da39a3ee5e6b4b0d3255bfef95601890afd80709"
    await app.router.handle_dispatch("MESSAGE_UPDATE", upd)
    await app.settle()
    assert "da39a3ee5e6b4b0d3255bfef95601890afd80709" in app.sender.edits(GROUP)[-1].text
    _ = CH_HASHES


async def test_passive_updates_trigger_fetch(app):
    await app.repo.set_last_message_id(CH_ANN, "100")
    called = []

    async def fetch(cid):
        called.append(cid)
    app.router.on_channel_activity = fetch
    await app.router.handle_dispatch("PASSIVE_UPDATES", {"guild_id": GUILD, "channels": {
        CH_ANN: "150", CH_GENERAL: "999", CH_SUMMARY: "5"}})
    await app.settle()
    assert called == [CH_ANN, CH_SUMMARY]  # off channel ignored; summary had no baseline yet
