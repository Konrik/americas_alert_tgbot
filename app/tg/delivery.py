"""Audience routing and moderation.

* admin      - ADMIN_IDS DMs: moderation queue, optional copies, service messages; admin keyboard.
* group      - guild.tg_chat_id/topic or TG_DEFAULT_CHAT_ID: verified feed; only "open" button.
* subscriber - DMs of subscribers filtered by subscription (guild x categories); open + unsubscribe.

One event -> one `deliveries` row per recipient, so later edits reach every copy.
"""
from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from typing import Any, Awaitable, Callable

from app.config import Settings
from app.db.repo import EventRow, Repo
from app.tg.keyboards import notification_kb
from app.tg.notify import SendQueue
from app.tg.render import RenderCtx, render_event, untrusted_links

log = logging.getLogger(__name__)

CATEGORY_ALIASES = {"RAW": "RELEASE"}


class Delivery:
    def __init__(self, repo: Repo, queue: SendQueue, settings: Settings) -> None:
        self.repo = repo
        self.queue = queue
        self.settings = settings
        self._inflight: dict[int, asyncio.Task] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        # Downloads an attachment (Fluxer session, maybe via proxy); None = failed / too big.
        self.fetch_image: Callable[[str], Awaitable[bytes | None]] | None = None
        self._photo_ids: OrderedDict[int, list[str]] = OrderedDict()   # event_id -> uploaded file_ids
        self._photo_locks: dict[int, asyncio.Lock] = {}

    # ------------------------------------------------------------------ settings
    @property
    def admin_ids(self) -> list[int]:
        return list(self.settings.admin_ids)

    def admin_copy(self) -> str:
        return self.repo.get_kv("admin_copy") or self.settings.admin_copy

    def group_target(self, guild_id: str) -> tuple[int, int | None] | None:
        g = self.repo.guilds.get(guild_id)
        if g and g.tg_chat_id:
            return g.tg_chat_id, g.tg_topic_id
        if self.settings.tg_default_chat_id:
            return self.settings.tg_default_chat_id, self.settings.tg_default_topic_id
        return None

    # ------------------------------------------------------------------ rendering
    def render_ctx(self, ev: EventRow) -> RenderCtx:
        g = self.repo.guilds.get(ev.guild_id)
        ch = self.repo.channels.get(ev.channel_id)
        hash_chans = {h["channel_id"]: self.repo.channels[h["channel_id"]].name
                      for h in ev.hashes if h.get("channel_id") in self.repo.channels}
        return RenderCtx(
            guild_name=g.name if g else ev.guild_id,
            channel_name=ch.name if ch else ev.channel_id,
            author_trusted=self.repo.is_trusted(ev.guild_id, ev.author_id),
            trusted_domains=self.repo.trusted_domains(ev.guild_id),
            hash_channel_names=hash_chans,
        )

    # "editors" = the bound group is in editor mode: same text and buttons as admins get.
    def render(self, ev: EventRow, audience: str) -> list[str]:
        return render_event(ev, self.render_ctx(ev), "admin" if audience == "editors" else audience)

    def keyboard(self, ev: EventRow, audience: str) -> Any:
        return notification_kb(ev, "admin" if audience == "editors" else audience, self.settings.fluxer_web_base)

    def group_audience(self, chat_id: int) -> str:
        return "editors" if chat_id in self.repo.editor_chats() else "group"

    def is_clean(self, ev: EventRow) -> bool:
        """Trusted author and every link on a trusted domain."""
        trusted = self.repo.is_trusted(ev.guild_id, ev.author_id) or ev.kind in ("digest", "backlog")
        return trusted and not untrusted_links(ev, self.repo.trusted_domains(ev.guild_id))

    def is_silent(self, ev: EventRow) -> bool:
        if ev.kind in ("digest", "backlog", "summary"):
            return True
        return not self.repo.is_trusted(ev.guild_id, ev.author_id)

    def event_categories(self, ev: EventRow) -> set[str]:
        cats = set(ev.meta.get("categories") or []) | {ev.category}
        return {CATEGORY_ALIASES.get(c, c) for c in cats}

    # ------------------------------------------------------------------ dispatch
    def dispatch_nowait(self, ev: EventRow) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(self.dispatch(ev))
        self._inflight[ev.id] = task
        task.add_done_callback(lambda _t, eid=ev.id: self._inflight.pop(eid, None))
        return task

    async def dispatch(self, ev: EventRow) -> str:
        """Route a fresh event. Returns the resulting status."""
        async with self._lock(ev.id):
            g = self.repo.guilds.get(ev.guild_id)
            moderation = g.moderation if g else "strict"
            if self.is_clean(ev) or moderation in ("relaxed", "off"):
                ev.status = "approved"
                await self.repo.set_event_status(ev.id, ev.status)
                await self._broadcast(ev, include_admin_copy=self.admin_copy() == "all")
                return ev.status
            ev.status = "pending_moderation"
            await self.repo.set_event_status(ev.id, ev.status)
            await self._send_admins(ev)
            target = self.group_target(ev.guild_id)
            if target and self.group_audience(target[0]) == "editors":
                # The editors' group moderates too; after approval this copy is edited, not re-sent.
                await self._deliver(ev, target[0], target[1], "editors", self.render(ev, "editors"),
                                    self.keyboard(ev, "editors"), silent=False)
            return ev.status

    async def approve(self, event_id: int) -> EventRow | None:
        async with self._lock(event_id):
            ev = await self.repo.get_event(event_id)
            if not ev or ev.status != "pending_moderation":
                return ev
            async with self.repo.event_lock(event_id):
                fresh = await self.repo.get_event(event_id) or ev
                fresh.meta["moderated"] = True
                await self.repo.save_event(fresh)
            ev = fresh
            ev.status = "approved"
            await self.repo.set_event_status(event_id, "approved")
            await self._broadcast(ev, include_admin_copy=False)
        await self.refresh(event_id)
        return ev

    async def reject(self, event_id: int) -> EventRow | None:
        async with self._lock(event_id):
            ev = await self.repo.get_event(event_id)
            if not ev or ev.status != "pending_moderation":
                return ev
            ev.status = "rejected"
            await self.repo.set_event_status(event_id, "rejected")
        await self.refresh(event_id)
        return ev

    async def refresh(self, event_id: int) -> int:
        """Re-render an event and edit every delivered copy. Returns number of edits sent."""
        task = self._inflight.get(event_id)
        if task and not task.done():
            await asyncio.wait([task])
        async with self._lock(event_id):
            ev = await self.repo.get_event(event_id)
            if not ev:
                return 0
            rendered: dict[str, str] = {}
            coros = []
            for d in await self.repo.deliveries(event_id):
                if d.audience not in rendered:
                    rendered[d.audience] = self.render(ev, d.audience)[0]
                coros.append(self.queue.edit(d.chat_id, d.tg_message_id, rendered[d.audience],
                                             markup=self.keyboard(ev, d.audience)))
            results = await asyncio.gather(*coros)
            return sum(1 for r in results if r)

    # ------------------------------------------------------------------ internals
    def _lock(self, event_id: int) -> asyncio.Lock:
        return self._locks.setdefault(event_id, asyncio.Lock())

    async def _send_admins(self, ev: EventRow, *, skip: set[int] | None = None) -> set[int]:
        parts = self.render(ev, "admin")
        kb = self.keyboard(ev, "admin")
        targets = [a for a in self.admin_ids if not skip or a not in skip]
        await asyncio.gather(*(self._deliver(ev, a, None, "admin", parts, kb, silent=False) for a in targets))
        return set(targets)

    async def _broadcast(self, ev: EventRow, *, include_admin_copy: bool) -> None:
        silent = self.is_silent(ev)
        jobs = []
        got: set[int] = set()
        if include_admin_copy:
            got = {a for a in self.admin_ids if not await self.repo.has_delivery(ev.id, a)}
            parts_a, kb_a = self.render(ev, "admin"), self.keyboard(ev, "admin")
            jobs += [self._deliver(ev, a, None, "admin", parts_a, kb_a, silent=silent) for a in got]
        # Admins that already hold an admin copy (moderation) don't need a subscriber copy too.
        for a in self.admin_ids:
            if await self.repo.has_delivery(ev.id, a):
                got.add(a)
        target = self.group_target(ev.guild_id)
        if target:
            aud = self.group_audience(target[0])
            jobs.append(self._deliver(ev, target[0], target[1], aud, self.render(ev, aud),
                                      self.keyboard(ev, aud), silent=silent))
        subs = await self.repo.subscribers_for(ev.guild_id, self.event_categories(ev))
        if subs:
            parts_s, kb_s = self.render(ev, "subscriber"), self.keyboard(ev, "subscriber")
            for s in subs:
                if s.tg_id in got or (target and s.tg_id == target[0]):
                    continue
                jobs.append(self._deliver(ev, s.tg_id, None, "subscriber", parts_s, kb_s, silent=silent or s.silent))
        await asyncio.gather(*jobs)
        ev.status = "sent"
        await self.repo.set_event_status(ev.id, "sent")

    async def _deliver(self, ev: EventRow, chat_id: int, topic_id: int | None, audience: str, parts: list[str],
                       kb: Any, *, silent: bool) -> int | None:
        if await self.repo.has_delivery(ev.id, chat_id):
            return None
        first = await self.queue.send(chat_id, parts[0], topic_id=topic_id, markup=kb, silent=silent)
        if first is None:
            return None
        await self.repo.add_delivery(ev.id, chat_id, topic_id, first, audience)
        for p in parts[1:]:
            await self.queue.send(chat_id, p, topic_id=topic_id, silent=True)
        if ev.meta.get("images") and self.fetch_image:
            try:
                await self._send_images(ev, chat_id, topic_id, first)
            except Exception:  # noqa: BLE001 - photos are a bonus; the post is already out
                log.exception("images for event %s to %s failed", ev.id, chat_id)
        return first

    async def _send_images(self, ev: EventRow, chat_id: int, topic_id: int | None, reply_to: int) -> None:
        """Album as a reply to the post. Uploaded once, then re-used by file_id for the other chats."""
        lock = self._photo_locks.setdefault(ev.id, asyncio.Lock())
        async with lock:
            ids = self._photo_ids.get(ev.id)
            if ids:
                await self.queue.send_photos(chat_id, list(ids), topic_id=topic_id, reply_to=reply_to)
                return
            assert self.fetch_image is not None
            images = ev.meta.get("images") or []
            blobs = await asyncio.gather(*(self.fetch_image(i["url"]) for i in images))
            photos = [(i.get("name") or "image.png", b) for i, b in zip(images, blobs) if b]
            if not photos:
                log.warning("event %s: no image could be downloaded", ev.id)
                return
            res = await self.queue.send_photos(chat_id, photos, topic_id=topic_id, reply_to=reply_to)
            if res and len(res) == len(photos):
                self._photo_ids[ev.id] = res
                while len(self._photo_ids) > 200:
                    old_id, _ = self._photo_ids.popitem(last=False)
                    self._photo_locks.pop(old_id, None)

    async def notify_admins(self, text: str, markup: Any = None) -> None:
        """Service messages: ONLY admins, never the group."""
        await asyncio.gather(*(self.queue.send(a, text, markup=markup) for a in self.admin_ids))

    async def on_forbidden(self, chat_id: int) -> None:
        if chat_id > 0 and chat_id not in self.admin_ids:
            await self.repo.update_user(chat_id, active=False)
            log.info("user %s blocked the bot -> deactivated", chat_id)
