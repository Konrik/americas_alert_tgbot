"""Decides the fate of every Fluxer message according to its channel mode.

instant : fast path -> immediate push; LLM summary is written into the same post later (edit).
summary : LLM only (after merge window); NONE -> nothing is sent.
raw     : verbatim forward, no LLM; hashes are parsed into the `hashes` table.
digest  : buffered in `digest_buf`, one LLM digest every N hours.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.config import Settings
from app.core import fastpath
from app.core.dedup import Dedup
from app.core.fastpath import FastResult, analyze, extract_hashes, links_hash, normalize_url
from app.core.merger import Block, Merger
from app.db.repo import EventRow, Repo
from app.fluxer.models import Channel, Guild, Message
from app.llm.client import DeepSeekClient, LLMUnavailable
from app.llm.prompts import filter_user
from app.llm.worker import LLMWorker
from app.tg.delivery import Delivery
from app.tg.render import esc

log = logging.getLogger(__name__)

# Not enough on their own for an instant push: the LLM decides first (real files, file hosts and magnets
# push at once).
WEAK_TRIGGERS = frozenset({"keyword", "version", "everyone"})
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp")
IMAGE_MAX_BYTES = 10 * 1024 * 1024   # Telegram photo upload limit
IMAGE_MAX_COUNT = 10                 # one album


def image_attachments(messages: list[Message]) -> list[dict]:
    """Image attachments to re-send to Telegram as photos (album under the post)."""
    out: list[dict] = []
    for m in messages:
        for a in m.attachments:
            name = (a.filename or "").lower()
            ctype = (a.content_type or "").lower()
            if not a.url or not (ctype in IMAGE_TYPES or name.endswith(IMAGE_EXTS)):
                continue
            if a.size and a.size > IMAGE_MAX_BYTES:
                continue
            out.append({"url": a.url, "name": a.filename or "image.png", "size": a.size})
    return out[:IMAGE_MAX_COUNT]

ACCEPTED_MESSAGE_TYPES = {0, 19, 21}  # DEFAULT, REPLY, THREAD_STARTER_MESSAGE
MAX_LLM_CHARS = 12000


class Router:
    def __init__(self, repo: Repo, delivery: Delivery, llm: DeepSeekClient, worker: LLMWorker,
                 settings: Settings, http: Any = None) -> None:
        self.repo = repo
        self.delivery = delivery
        self.llm = llm
        self.worker = worker
        self.settings = settings
        self.http = http  # aiohttp session for AUTO_VERIFY
        self.dedup = Dedup(repo, settings.dedup_days)
        self.merger = Merger(self.merge_window(), on_flush=self._on_block_flush)
        self.self_user_id: str | None = None
        self.last_message_at: float = 0.0     # wall clock of the last processed message (its timestamp)
        self.last_latency: float | None = None  # seconds from Fluxer timestamp to our processing
        self.processed = 0
        self._bg: set[asyncio.Task] = set()
        self.on_channel_activity: Any = None  # async (channel_id) -> fetch missed messages (set in main)

    def merge_window(self) -> int:
        try:
            return int(self.repo.get_kv("merge_window_sec") or self.settings.merge_window_sec)
        except ValueError:
            return self.settings.merge_window_sec

    def apply_runtime_settings(self) -> None:
        w = self.merge_window()
        self.merger.window = w
        self.merger.flush_delay = w

    # ================================================================== gateway dispatch entry
    async def handle_dispatch(self, t: str, d: Any) -> None:
        """Called by the gateway for every Dispatch. Never raises."""
        try:
            if t == "MESSAGE_CREATE":
                await self.on_message(Message.from_dict(d))
            elif t == "MESSAGE_UPDATE":
                await self.on_message_update(d)
            elif t in ("GUILD_CREATE", "GUILD_SYNC"):
                if not d.get("unavailable"):
                    await self.on_guild(Guild.from_gateway(d), notify_new=True)
            elif t == "GUILD_UPDATE":
                gid = str(d.get("id") or d.get("guild_id") or "")
                if gid and d.get("name"):
                    await self.repo.upsert_guild(gid, d["name"])
            elif t == "GUILD_DELETE":
                await self.on_guild_delete(str(d.get("id")), bool(d.get("unavailable")))
            elif t in ("CHANNEL_CREATE", "CHANNEL_UPDATE"):
                await self.on_channel(Channel.from_dict(d), created=(t == "CHANNEL_CREATE"))
            elif t == "CHANNEL_UPDATE_BULK":
                for c in d.get("channels") or []:
                    await self.on_channel(Channel.from_dict(c, str(d.get("guild_id"))), created=False)
            elif t == "CHANNEL_DELETE":
                await self.on_channel_delete(Channel.from_dict(d))
            elif t == "PASSIVE_UPDATES":
                # User session still passive in a big guild: Fluxer only reports new last_message_ids.
                for cid, last_id in (d.get("channels") or {}).items():
                    ch = self.repo.channels.get(str(cid))
                    if (ch and self.on_channel_activity and self.repo.channel_mode(ch.id) != "off"
                            and (not ch.last_message_id or int(last_id) > int(ch.last_message_id))):
                        self._bg_task(self.on_channel_activity(ch.id))
            elif t == "READY":
                user = d.get("user") or {}
                self.self_user_id = str(user.get("id")) if user.get("id") else None
                for g in d.get("guilds") or []:
                    if not g.get("unavailable"):
                        await self.on_guild(Guild.from_gateway(g), notify_new=True)
        except Exception:  # noqa: BLE001 - one bad event must not kill the service
            log.exception("failed to handle %s", t)

    # ================================================================== guilds / channels
    async def on_guild(self, guild: Guild, *, notify_new: bool) -> None:
        if not guild.id:
            return
        row, is_new = await self.repo.upsert_guild(guild.id, guild.name)
        new_channels = []
        for ch in guild.channels:
            if ch.type == 4 or ch.is_text:
                _, ch_new = await self.repo.upsert_channel(
                    ch.id, guild.id, ch.name, type_=ch.type, topic=ch.topic, parent_id=ch.parent_id,
                    position=ch.position, last_message_id=ch.last_message_id)
                if ch_new and ch.is_text:
                    new_channels.append(ch)
        if is_new and notify_new and not row.ignored:
            from app.tg.keyboards import new_guild_kb
            n = sum(1 for c in guild.channels if c.is_text)
            await self.delivery.notify_admins(
                f"🆕 Новый сервер <b>{esc(guild.name or guild.id)}</b> ({n} текстовых каналов)",
                new_guild_kb(guild.id))
        elif row.enabled and not is_new:
            for ch in new_channels:
                await self._notify_new_channel(row.name, ch)

    async def on_channel(self, ch: Channel, *, created: bool) -> None:
        if not ch.guild_id or not (ch.is_text or ch.type == 4):
            return
        _, is_new = await self.repo.upsert_channel(ch.id, ch.guild_id, ch.name, type_=ch.type, topic=ch.topic,
                                                   parent_id=ch.parent_id, position=ch.position,
                                                   last_message_id=ch.last_message_id)
        g = self.repo.guilds.get(ch.guild_id)
        if is_new and ch.is_text and g and g.enabled:
            await self._notify_new_channel(g.name, ch)

    async def _notify_new_channel(self, guild_name: str, ch: Channel) -> None:
        from app.tg.keyboards import new_channel_kb
        topic = f"\n<i>{esc(ch.topic[:200])}</i>" if ch.topic else ""
        await self.delivery.notify_admins(f"➕ Новый канал <b>#{esc(ch.name)}</b> на {esc(guild_name)}{topic}",
                                          new_channel_kb(ch.id))

    async def on_channel_delete(self, ch: Channel) -> None:
        row = self.repo.channels.get(ch.id)
        if not row:
            return
        was_watched = row.mode != "off"
        await self.repo.mark_channel_deleted(ch.id)
        g = self.repo.guilds.get(row.guild_id)
        if was_watched and g:
            await self.delivery.notify_admins(
                f"🗑 Канал <b>#{esc(row.name)}</b> на {esc(g.name)} удалён или стал недоступен (был режим {row.mode}).")

    async def on_guild_delete(self, guild_id: str, unavailable: bool) -> None:
        g = self.repo.guilds.get(guild_id)
        if not g or unavailable:
            return
        await self.repo.update_guild(guild_id, available=False)
        if g.enabled:
            await self.delivery.notify_admins(f"⚠️ Потерян доступ к серверу <b>{esc(g.name)}</b> (вышли / кикнули / удалён).")

    # ================================================================== messages
    async def on_message(self, msg: Message, source: str = "live") -> None:
        try:
            await self._on_message(msg, source)
        except Exception:  # noqa: BLE001
            log.exception("failed to process message %s", msg.id)

    async def _on_message(self, msg: Message, source: str) -> None:
        if not msg.guild_id:
            ch = self.repo.channels.get(msg.channel_id)
            if not ch:
                return
            msg.guild_id = ch.guild_id
        mode = self.repo.channel_mode(msg.channel_id)
        if mode == "off":
            return
        await self.repo.set_last_message_id(msg.channel_id, msg.id)
        if msg.type not in ACCEPTED_MESSAGE_TYPES:
            return
        if self.self_user_id and msg.author.id == self.self_user_id:
            return
        fast = analyze(msg, self.repo.keywords_of(msg.guild_id))
        norm = [normalize_url(u) for u in fast.urls]
        if not await self.repo.mark_seen(msg.id, channel_id=msg.channel_id, edited_at=msg.edited_timestamp,
                                         links=norm, links_hash=links_hash(fast.urls)):
            return  # duplicate (gateway replay, backfill overlap, polling)
        self.processed += 1
        self.last_message_at = time.time()
        if source == "live":
            self.last_latency = max(0.0, time.time() - msg.timestamp)

        if mode == "instant":
            await self._instant(msg, fast)
        elif mode == "summary":
            self.merger.add(msg, "summary")
        elif mode == "raw":
            await self._raw(msg, fast)
        elif mode == "digest":
            await self.repo.add_digest(msg.channel_id, msg.id, msg.full_text, msg.author.display)

    # ------------------------------------------------------------------ instant
    async def _instant(self, msg: Message, fast: FastResult) -> None:
        block, is_new_block = self.merger.add(msg, "instant")
        if fast.triggered:
            new_urls, dup = await self.dedup.split_urls(fast.urls)
            only_link_triggers = fast.triggers <= {"file", "filehost", "magnet"}
            worth_push = bool(new_urls) or not only_link_triggers or not dup
            if worth_push and not is_new_block and block.anchor_event_id is not None and not new_urls:
                # Part 2/3 of the same announcement: keywords alone don't justify a second push,
                # only new links, a new version number or another @everyone do.
                anchor = await self.repo.get_event(block.anchor_event_id)
                known_versions = {v.lower() for v in (anchor.meta.get("versions") or [])} if anchor else set()
                new_versions = [v for v in fast.versions if v.lower() not in known_versions]
                worth_push = "everyone" in fast.triggers or bool(new_versions)
            if worth_push and fast.triggers <= WEAK_TRIGGERS and self.llm.available:
                # Keywords, version numbers and @everyone are weak evidence ("how do I make my own build?",
                # "@everyone 35K members!"): ask the LLM first and push only if it is news.
                # Real files, file hosts and magnet links still push instantly.
                self.worker.submit(("kw-gate", msg.id), lambda: self._keyword_gate(msg, block))
                return
            if worth_push:
                ev = await self._create_event(
                    msg.guild_id or "", msg.channel_id, msg, fast, kind="instant", urls=new_urls, dup=len(dup),
                    category=fast.guess_category(msg.full_text), source={msg.id: msg.full_text},
                    summary_state="pending" if self.llm.available else ("unavailable" if self.llm.configured else None))
                if block.anchor_event_id is None:
                    block.anchor_event_id = ev.id
                block.event_ids.append(ev.id)
                if self.llm.available:
                    self._schedule_summary(ev.id, self.settings.llm_debounce_sec)
                return
            else:
                log.info("message %s: continuation / already sent links -> no separate push", msg.id)
        # Not urgent on its own: a continuation of an announcement -> enrich the anchor's summary.
        if block.anchor_event_id is not None:
            async with self.repo.event_lock(block.anchor_event_id):
                ev = await self.repo.get_event(block.anchor_event_id)
                if ev:
                    ev.source[msg.id] = msg.full_text
                    await self._merge_extra(ev, fast)
                    await self.repo.save_event(ev)
                    await self.repo.update_seen(msg.id, event_id=ev.id)
            if ev:
                if self.llm.available:
                    self._schedule_summary(ev.id, self.settings.llm_debounce_sec)
                else:
                    self._bg_task(self.delivery.refresh(ev.id))

    async def _keyword_gate(self, msg: Message, block: Block) -> None:
        ev = await self._summarize_messages(msg.guild_id or "", msg.channel_id, [msg], kind="instant",
                                            extra_meta={"keyword_gated": True})
        if ev is None:
            log.info("message %s: weak triggers only, LLM says not news -> no push", msg.id)
            return
        if block.anchor_event_id is None:
            block.anchor_event_id = ev.id
        block.event_ids.append(ev.id)

    async def _merge_extra(self, ev: EventRow, fast: FastResult) -> None:
        """A continuation may carry hashes / versions / files that belong in the anchor post."""
        known = {h["value"].lower() for h in ev.hashes}
        for h in fast.hashes:
            if h.value.lower() not in known:
                ev.hashes.append(h.as_dict())
        vers = ev.meta.setdefault("versions", [])
        for v in fast.versions:
            if v not in vers:
                vers.append(v)

    # ------------------------------------------------------------------ raw
    async def _raw(self, msg: Message, fast: FastResult) -> None:
        hashes = extract_hashes(msg.full_text)
        if hashes:
            await self.repo.add_hashes(msg.guild_id or "", msg.channel_id, msg.id, [h.as_dict() for h in hashes])
        new_urls, dup = await self.dedup.split_urls(fast.urls)
        await self._create_event(msg.guild_id or "", msg.channel_id, msg, fast, kind="raw", urls=new_urls,
                                 dup=len(dup), category="RAW", source={msg.id: msg.full_text},
                                 raw=msg.full_text, include_hashes=False)

    # ------------------------------------------------------------------ event creation
    async def _create_event(self, guild_id: str, channel_id: str, msg: Message | None, fast: FastResult, *,
                            kind: str, urls: list[str], dup: int, category: str, source: dict[str, str],
                            summary_state: str | None = None, raw: str | None = None, text: str = "",
                            include_hashes: bool = True, extra_meta: dict | None = None,
                            message_ids: list[str] | None = None,
                            images: list[dict] | None = None) -> EventRow:
        hashes = [h.as_dict() for h in fast.hashes] if include_hashes else []
        if include_hashes and fast.files:
            known = {h["value"].lower() for h in hashes}
            for h in await self.repo.find_hashes(guild_id, fast.files):
                if h["value"].lower() not in known:
                    hashes.append(h)
        files = []
        if msg:
            files = [{"name": a.filename, "size": a.size} for a in msg.attachments if a.filename]
        meta: dict[str, Any] = {"versions": fast.versions, "files": files, "dup_links": dup,
                                "triggers": sorted(fast.triggers)}
        if summary_state:
            meta["summary_state"] = summary_state
        if raw is not None:
            meta["raw"] = raw
        if images is None:
            images = image_attachments([msg]) if msg else []
        if images:
            meta["images"] = images
        if extra_meta:
            meta.update(extra_meta)
        ev = await self.repo.create_event(
            guild_id=guild_id, channel_id=channel_id, message_id=msg.id if msg else (message_ids or ["0"])[0],
            category=category, status="new", text=text, links=urls, hashes=hashes,
            author_id=msg.author.id if msg else None, author_name=msg.author.display if msg else None,
            kind=kind, source=source, meta=meta)
        for mid in message_ids or ([msg.id] if msg else []):
            await self.repo.update_seen(mid, event_id=ev.id)
        await self.dedup.remember(urls, ev.id)
        self.delivery.dispatch_nowait(ev)
        if self.settings.auto_verify and self.http is not None:
            self._bg_task(self._verify(ev.id, fast))
        return ev

    # ------------------------------------------------------------------ LLM summaries
    def _schedule_summary(self, event_id: int, delay: float) -> None:
        self.worker.submit(("sum", event_id), lambda: self._summarize_event(event_id), delay=delay)

    async def _llm_filter(self, guild_id: str, channel_id: str, messages: list[dict],
                          exclude_items: list[str] | None = None, note: str | None = None) -> dict:
        g = self.repo.guilds.get(guild_id)
        ch = self.repo.channels.get(channel_id)
        already = await self.repo.last_sent_items(guild_id, self.settings.sent_items_keep)
        if exclude_items:
            already = [a for a in already if a not in set(exclude_items)]
        bad = await self.repo.bad_examples(5)
        total, trimmed = 0, []
        for m in messages:
            text = (m.get("text") or "")[:4000]
            if total + len(text) > MAX_LLM_CHARS:
                text = text[:max(0, MAX_LLM_CHARS - total)]
            if text:
                trimmed.append({"author": m.get("author"), "text": text})
                total += len(text)
            if total >= MAX_LLM_CHARS:
                break
        prompt = filter_user(trimmed, guild=g.name if g else guild_id, channel=ch.name if ch else channel_id,
                             already_sent=already, bad_examples=bad, note=note)
        return await self.llm.filter(prompt)

    @staticmethod
    def _items_text(items: list[dict]) -> str:
        if len(items) == 1:
            return items[0]["text"]
        return "\n".join(f"• {it['text']}" for it in items)

    async def _apply_items(self, ev: EventRow, res: dict) -> None:
        old_items = ev.meta.get("items") or []
        if res["relevant"]:
            ev.text = self._items_text(res["items"])
            ev.category = res["items"][0]["type"] if ev.kind != "raw" else ev.category
            ev.meta["categories"] = sorted({it["type"] for it in res["items"]})
            ev.meta["items"] = [it["text"] for it in res["items"]]
            ev.meta["summary_state"] = "done"
            new = [t for t in ev.meta["items"] if t not in old_items]
            await self.repo.add_sent_items(ev.guild_id, new)
        else:
            ev.text = ""
            ev.meta["items"] = []
            ev.meta["summary_state"] = "none"

    async def _summarize_event(self, event_id: int) -> None:
        ev = await self.repo.get_event(event_id)
        if not ev or ev.meta.get("edited_by_admin"):
            return
        authors = ev.author_name
        msgs = [{"author": authors, "text": ev.source[k]} for k in sorted(ev.source, key=int)]
        try:
            res = await self._llm_filter(ev.guild_id, ev.channel_id, msgs, exclude_items=ev.meta.get("items"))
        except LLMUnavailable:
            async with self.repo.event_lock(event_id):
                ev = await self.repo.get_event(event_id) or ev
                if ev.text:
                    return
                ev.meta["summary_state"] = "unavailable"
                await self.repo.save_event(ev)
            await self.delivery.refresh(event_id)
            return
        async with self.repo.event_lock(event_id):
            ev = await self.repo.get_event(event_id) or ev  # re-read: may have changed while waiting
            if ev.meta.get("edited_by_admin"):
                return
            await self._apply_items(ev, res)
            await self.repo.save_event(ev)
        await self.delivery.refresh(event_id)

    # ------------------------------------------------------------------ summary-mode blocks
    async def _on_block_flush(self, block: Block) -> None:
        if block.mode != "summary":
            return
        await self._summarize_messages(block.guild_id, block.key[0], block.messages, kind="summary")

    async def _summarize_messages(self, guild_id: str, channel_id: str, messages: list[Message], *, kind: str,
                                  extra_meta: dict | None = None, note: str | None = None) -> EventRow | None:
        if not messages:
            return None
        fasts = [analyze(m, self.repo.keywords_of(guild_id)) for m in messages]
        agg = FastResult()
        for f in fasts:
            agg.triggers |= f.triggers
            for attr in ("urls", "file_urls", "files", "versions", "keywords"):
                lst = getattr(agg, attr)
                lst.extend(x for x in getattr(f, attr) if x not in lst)
            seen_h = {h.value.lower() for h in agg.hashes}
            agg.hashes.extend(h for h in f.hashes if h.value.lower() not in seen_h)
        payload = [{"author": m.author.display, "text": m.full_text} for m in messages]
        single_author = len({m.author.id for m in messages}) == 1
        anchor = messages[0]
        try:
            res = await self._llm_filter(guild_id, channel_id, payload, note=note)
        except LLMUnavailable:
            res = None
        if res is not None and not res["relevant"]:
            return None  # NONE -> nothing is sent
        new_urls, dup = await self.dedup.split_urls(agg.urls)
        raw_text = "\n\n".join(f"{m.author.display}: {m.full_text}" if not single_author else m.full_text
                               for m in messages)
        meta = dict(extra_meta or {})
        ev = await self._create_event(
            guild_id, channel_id, anchor if single_author else None, agg, kind=kind, urls=new_urls, dup=len(dup),
            category=(res["items"][0]["type"] if res else agg.guess_category(raw_text)),
            source={m.id: m.full_text for m in messages},
            summary_state=None if res else "unavailable",
            raw=None if res else raw_text[:1500] + ("…" if len(raw_text) > 1500 else ""),
            text=self._items_text(res["items"]) if res else "",
            extra_meta={**meta, **({"categories": sorted({i["type"] for i in res["items"]}),
                                    "items": [i["text"] for i in res["items"]]} if res else {})},
            message_ids=[m.id for m in messages], images=image_attachments(messages))
        if res:
            await self.repo.add_sent_items(guild_id, [i["text"] for i in res["items"]])
        return ev

    # ------------------------------------------------------------------ edits
    async def on_message_update(self, d: dict) -> None:
        try:
            await self._on_message_update(d)
        except Exception:  # noqa: BLE001
            log.exception("failed to process message update %s", d.get("id"))

    async def _on_message_update(self, d: dict) -> None:
        if "id" not in d or "content" not in d:
            return  # partial update (e.g. embeds unfurled) without content: nothing to compare
        msg = Message.from_dict(d)
        if not msg.guild_id:
            ch = self.repo.channels.get(msg.channel_id)
            msg.guild_id = ch.guild_id if ch else None
        mode = self.repo.channel_mode(msg.channel_id)
        if mode == "off" or not msg.guild_id:
            return
        seen = await self.repo.get_seen(msg.id)
        if seen is None:
            # Never processed (e.g. arrived before the channel was enabled). Only fresh ones count as new.
            if time.time() - msg.timestamp < 3600:
                await self.on_message(msg, source="edit")
            return
        fast = analyze(msg, self.repo.keywords_of(msg.guild_id))
        old = set(seen.links)
        added = [u for u in fast.urls if normalize_url(u) not in old]
        await self.repo.update_seen(msg.id, edited_at=msg.edited_timestamp,
                                    links=sorted(old | {normalize_url(u) for u in fast.urls}),
                                    links_hash=links_hash(fast.urls))
        if added and mode in ("instant", "summary"):
            new_urls, _ = await self.dedup.split_urls(added)
            if new_urls:
                base = await self.repo.get_event(seen.event_id) if seen.event_id else None
                sub = FastResult(triggers=fast.triggers, urls=new_urls, files=fast.files, versions=[])
                await self._create_event(
                    msg.guild_id, msg.channel_id, msg, sub, kind="edit_links", urls=new_urls, dup=0, images=[],
                    category=base.category if base else fast.guess_category(msg.full_text),
                    source={msg.id: msg.full_text}, text=base.text if base else "",
                    extra_meta={"edited_links": True, "base_event": base.id if base else None})
        if not seen.event_id:
            return
        async with self.repo.event_lock(seen.event_id):
            ev = await self.repo.get_event(seen.event_id)
            if not ev or ev.kind == "edit_links":
                return
            if ev.source.get(msg.id) == msg.full_text:
                return
            ev.source[msg.id] = msg.full_text
            if ev.kind == "raw":
                ev.meta["raw"] = msg.full_text
                hashes = extract_hashes(msg.full_text)
                if hashes:
                    await self.repo.add_hashes(msg.guild_id, msg.channel_id, msg.id, [h.as_dict() for h in hashes])
            else:
                await self._merge_extra(ev, fast)
            await self.repo.save_event(ev)
        if ev.kind == "raw":
            self._bg_task(self.delivery.refresh(ev.id))
            return
        if ev.status in ("rejected",):
            return
        if self.llm.available and ev.kind in ("instant", "summary"):
            self._schedule_summary(ev.id, 1.0)
        else:
            self._bg_task(self.delivery.refresh(ev.id))

    # ------------------------------------------------------------------ backfill / digest
    async def on_backlog(self, channel_id: str, messages: list[Message]) -> None:
        """> threshold missed messages: one summary instead of a burst of pushes."""
        ch = self.repo.channels.get(channel_id)
        mode = self.repo.channel_mode(channel_id)
        if not ch or mode == "off":
            return
        fresh: list[Message] = []
        for m in sorted(messages, key=lambda x: int(x.id)):
            m.guild_id = m.guild_id or ch.guild_id
            if m.type not in ACCEPTED_MESSAGE_TYPES or (self.self_user_id and m.author.id == self.self_user_id):
                continue
            f = analyze(m)
            if await self.repo.mark_seen(m.id, channel_id=channel_id, edited_at=m.edited_timestamp,
                                         links=[normalize_url(u) for u in f.urls], links_hash=links_hash(f.urls)):
                fresh.append(m)
                if mode == "raw" and (hs := extract_hashes(m.full_text)):
                    await self.repo.add_hashes(ch.guild_id, channel_id, m.id, [h.as_dict() for h in hs])
        if messages:
            await self.repo.set_last_message_id(channel_id, max(messages, key=lambda x: int(x.id)).id)
        if not fresh:
            return
        if mode == "digest":
            for m in fresh:
                await self.repo.add_digest(channel_id, m.id, m.full_text, m.author.display)
            return
        log.info("backlog: %d missed messages in #%s -> one summary", len(fresh), ch.name)
        await self._summarize_messages(ch.guild_id, channel_id, fresh, kind="backlog",
                                       extra_meta={"count": len(fresh)},
                                       note=f"Это {len(fresh)} сообщений, пропущенных за время простоя. Сожми в общую сводку.")

    async def run_digests(self) -> int:
        made = 0
        for channel_id in await self.repo.digest_channels():
            rows = await self.repo.take_digest(channel_id)
            if not rows:
                continue
            ch = self.repo.channels.get(channel_id)
            if not ch or self.repo.channel_mode(channel_id) != "digest":
                await self.repo.clear_digest(channel_id, rows[-1]["ts"])
                continue
            msgs = [{"author": r["author"], "text": r["content"]} for r in rows]
            try:
                res = await self._llm_filter(ch.guild_id, channel_id, msgs,
                                             note=f"Это дайджест канала за последние часы ({len(rows)} сообщений).")
            except LLMUnavailable:
                log.warning("digest for #%s postponed: LLM unavailable", ch.name)
                continue
            await self.repo.clear_digest(channel_id, rows[-1]["ts"])
            if not res["relevant"]:
                continue
            text = "\n".join(r["content"] for r in rows)
            agg = FastResult(urls=fastpath.extract_urls(text), hashes=fastpath.extract_hashes(text),
                             versions=fastpath.extract_versions(text))
            agg.files = fastpath.FILENAME_RE.findall(text)
            new_urls, dup = await self.dedup.split_urls(agg.urls)
            await self._create_event(
                ch.guild_id, channel_id, None, agg, kind="digest", urls=new_urls, dup=len(dup),
                category=res["items"][0]["type"], source={}, text=self._items_text(res["items"]),
                extra_meta={"count": len(rows), "categories": sorted({i["type"] for i in res["items"]}),
                            "items": [i["text"] for i in res["items"]]},
                message_ids=[rows[-1]["message_id"]])
            await self.repo.add_sent_items(ch.guild_id, [i["text"] for i in res["items"]])
            made += 1
        return made

    # ------------------------------------------------------------------ misc
    async def _verify(self, event_id: int, fast: FastResult) -> None:
        from app.core.verify import sha256_of_url
        ev = await self.repo.get_event(event_id)
        if not ev:
            return
        expected = {(h.get("filename") or "").lower(): h["value"].lower() for h in ev.hashes if h["algo"] == "SHA256"}
        if not expected:
            return
        results = {}
        for url in ev.links:
            if not fastpath.is_file_url(url):
                continue
            name = (fastpath.url_basename(url) or "").lower()
            exp = expected.get(name) or (next(iter(expected.values())) if len(expected) == 1 else None)
            if not exp:
                continue
            got = await sha256_of_url(self.http, url, self.settings.auto_verify_max_mb * 1024 * 1024)
            if got:
                results[url] = "ok" if got == exp else "mismatch"
        if results:
            async with self.repo.event_lock(event_id):
                ev = await self.repo.get_event(event_id)
                if not ev:
                    return
                ev.meta["verify"] = results
                await self.repo.save_event(ev)
            await self.delivery.refresh(event_id)

    def _bg_task(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    async def shutdown(self) -> None:
        await self.merger.flush_all()
        if self._bg:
            await asyncio.gather(*list(self._bg), return_exceptions=True)
