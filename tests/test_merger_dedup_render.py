import asyncio

from app.core.dedup import Dedup
from app.core.merger import Merger
from app.db.repo import EventRow
from app.fluxer.models import Message
from app.tg.render import RenderCtx, chunk_plain, esc, render_event, split_html_lines


def m(mid: int, author: str, ts: str, text: str = "x", channel: str = "c1") -> Message:
    return Message.from_dict({"id": str(mid), "channel_id": channel, "guild_id": "g", "content": text,
                              "author": {"id": author, "username": author}, "timestamp": ts})


# ------------------------------------------------------------------ merger
def test_merger_groups_by_author_and_window():
    mg = Merger(90)
    b1, new1 = mg.add(m(1, "a", "2026-01-01T00:00:00+00:00", "part 1"), "summary")
    b2, new2 = mg.add(m(2, "a", "2026-01-01T00:01:00+00:00", "part 2"), "summary")
    b3, new3 = mg.add(m(3, "b", "2026-01-01T00:01:10+00:00"), "summary")
    assert new1 and not new2 and new3
    assert b1 is b2 and b1.text == "part 1\n\npart 2"
    b4, new4 = mg.add(m(4, "a", "2026-01-01T00:03:00+00:00"), "summary")  # 120 s after part 2
    assert new4 and b4 is not b1


async def test_merger_flushes_after_quiet_period():
    flushed = []

    async def on_flush(block):
        flushed.append([x.id for x in block.messages])

    mg = Merger(90, on_flush, flush_delay=0.05)
    mg.add(m(1, "a", "2026-01-01T00:00:00+00:00"), "summary")
    await asyncio.sleep(0.02)
    mg.add(m(2, "a", "2026-01-01T00:00:30+00:00"), "summary")  # resets the timer
    await asyncio.sleep(0.03)
    assert flushed == []
    await asyncio.sleep(0.08)
    assert flushed == [["1", "2"]]
    assert len(mg) == 0


def test_merger_edit_replaces_message():
    mg = Merger(90)
    b, _ = mg.add(m(1, "a", "2026-01-01T00:00:00+00:00", "old"), "instant")
    mg.add(m(1, "a", "2026-01-01T00:00:00+00:00", "new"), "instant")
    assert [x.full_text for x in b.messages] == ["new"]
    assert mg.find_by_message("1") is b


# ------------------------------------------------------------------ dedup
async def test_dedup_urls(app):
    d = Dedup(app.repo, days=7)
    new, old = await d.split_urls(["https://mega.nz/file/a", "https://www.mega.nz/file/a/", "https://x.io"])
    assert new == ["https://mega.nz/file/a", "https://x.io"] and old == []
    await d.remember(new, 1)
    new2, old2 = await d.split_urls(["https://MEGA.nz/file/a?utm_source=tw", "https://y.io"])
    assert new2 == ["https://y.io"] and old2 == ["https://MEGA.nz/file/a?utm_source=tw"]


async def test_dedup_window_expires(app):
    d = Dedup(app.repo, days=7)
    await d.remember(["https://a.io/x"], 1)
    await app.repo._exec("UPDATE sent_urls SET ts = ts - 8*86400")
    new, old = await d.split_urls(["https://a.io/x"])
    assert new == ["https://a.io/x"] and not old


# ------------------------------------------------------------------ render
def ev(**kw) -> EventRow:
    base = dict(id=1, guild_id="g", channel_id="c", message_id="m", category="RELEASE", status="sent", text="",
                links=[], hashes=[], ts=0, author_id="u", author_name="chandler", kind="instant", source={}, meta={})
    base.update(kw)
    return EventRow(**base)


def test_html_escaping():
    parts = render_event(ev(text="<b>bold</b> & co", author_name="<script>",
                            links=["https://a.com/?x=<1>&y=2"]),
                         RenderCtx("Guild & <Co>", "ann<1>", True, {"a.com"}), "group")
    t = parts[0]
    assert "&lt;b&gt;bold&lt;/b&gt; &amp; co" in t
    assert "<script>" not in t and "&lt;script&gt;" in t
    assert "Guild &amp; &lt;Co&gt;" in t and "#ann&lt;1&gt;" in t
    assert "https://a.com/?x=&lt;1&gt;&amp;y=2" in t
    assert esc("a<b>&") == "a&lt;b&gt;&amp;"


def test_untrusted_domain_marked_and_author_flag():
    t = render_event(ev(links=["https://github.com/x", "https://evil.biz/y"]),
                     RenderCtx("G", "c", False, {"github.com"}), "group")[0]
    lines = t.split("\n")
    assert any("evil.biz" in ln and "⚠️" in ln for ln in lines)
    assert not any("github.com" in ln and "⚠️" in ln for ln in lines)
    assert "непроверенный автор" in t


def test_split_long_messages():
    raw = ("word " * 3000)  # 15k chars
    parts = render_event(ev(kind="raw", category="RAW", meta={"raw": raw}), RenderCtx("G", "c", True), "group")
    assert len(parts) >= 4
    assert all(len(p) <= 4096 for p in parts)
    assert sum(p.count("word") for p in parts) == 3000
    # tags never split across messages
    for p in parts:
        assert p.count("<b>") == p.count("</b>")


def test_split_html_lines_and_chunk_plain():
    lines = [f"<b>line {i}</b> " + "x" * 100 for i in range(100)]
    parts = split_html_lines(lines, 1000)
    assert all(len(p) <= 1000 for p in parts)
    assert "\n".join(parts).count("<b>") == 100
    chunks = chunk_plain("a\n" * 10 + "b" * 50, 20)
    assert all(len(c) <= 20 for c in chunks) and "".join(chunks).replace("\n", "").count("b") == 50


def test_admin_footer_only_for_admin():
    e = ev(status="pending_moderation", links=["https://evil.biz"])
    ctx = RenderCtx("G", "c", False, set())
    assert "На модерации" in render_event(e, ctx, "admin")[0]
    assert "На модерации" not in render_event(e, ctx, "group")[0]
    assert "На модерации" not in render_event(e, ctx, "subscriber")[0]


def test_instant_without_summary_shows_source_excerpt():
    src = {"2": "second <part>", "1": "guys do you know how to do my own build?"}
    ctx = RenderCtx("G", "general", False)
    pending = render_event(ev(source=src, meta={"summary_state": "pending"}), ctx, "group")[0]
    assert "<blockquote>guys do you know how to do my own build?\nsecond &lt;part&gt;</blockquote>" in pending
    assert "сводка готовится" in pending
    none = render_event(ev(source=src, meta={"summary_state": "none"}), ctx, "admin")[0]
    assert "<blockquote>" in none and "не новость" in none
    done = render_event(ev(source=src, text="Release 1.2", meta={"summary_state": "done"}), ctx, "group")[0]
    assert done.index("<blockquote>") < done.index("📝 Release 1.2")   # original first, then the LLM
    long = render_event(ev(source={"1": "x" * 3000}), ctx, "group")[0]
    assert "<blockquote expandable>" in long and "x" * 1000 + "…" in long and "x" * 1001 not in long
    digest = render_event(ev(kind="digest", source=src, text="Сводка"), ctx, "group")[0]
    assert "<blockquote" not in digest


def test_image_attachments_not_listed_as_links():
    img = "https://fluxerusercontent.com/attachments/1/2/shot.png?ex=1&hm=2"
    e = ev(links=[img, "https://evil.biz/x"],
           meta={"images": [{"url": img, "name": "shot.png", "size": 10}],
                 "files": [{"name": "shot.png", "size": 10}, {"name": "build.zip", "size": 5}]})
    t = render_event(e, RenderCtx("G", "c", True, set()), "group")[0]
    assert "fluxerusercontent" not in t and "shot.png" not in t
    assert "evil.biz" in t and "build.zip" in t
    from app.tg.render import untrusted_links
    assert untrusted_links(e, set()) == ["https://evil.biz/x"]
