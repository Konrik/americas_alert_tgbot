"""Catch up on messages missed while disconnected (and the polling fallback).

`GET /channels/{id}/messages` returns newest first; we page backwards with `before` until we pass the
stored `last_message_id`, then process chronologically. Documented behaviour only (no reliance on how
`after` orders results). Dedup (`seen`) makes overlap with live events harmless.
"""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from app.fluxer.models import Message
from app.fluxer.rest import FluxerHTTPError, FluxerREST

if TYPE_CHECKING:
    from app.core.router import Router
    from app.db.repo import Repo

log = logging.getLogger(__name__)


class Backfiller:
    def __init__(self, rest: FluxerREST, repo: "Repo", router: "Router", *, max_messages: int = 500,
                 burst_threshold: int = 20, concurrency: int = 3) -> None:
        self.rest = rest
        self.repo = repo
        self.router = router
        self.max_messages = max_messages
        self.burst_threshold = burst_threshold
        self._sem = asyncio.Semaphore(concurrency)
        self._running: set[str] = set()
        self.runs = 0

    async def fetch_since(self, channel_id: str, last_id: str) -> list[Message]:
        """All messages with id > last_id (capped), oldest first."""
        out: list[dict] = []
        before: str | None = None
        while len(out) < self.max_messages:
            page = await self.rest.get_messages(channel_id, limit=100, before=before)
            if not page:
                break
            newer = [m for m in page if int(m["id"]) > int(last_id)]
            out.extend(newer)
            if len(newer) < len(page) or len(page) < 100:
                break
            before = min(page, key=lambda m: int(m["id"]))["id"]
        msgs = [Message.from_dict(m) for m in out]
        msgs.sort(key=lambda m: int(m.id))
        return msgs[-self.max_messages:]

    async def backfill_channel(self, channel_id: str) -> int:
        if channel_id in self._running:
            return 0
        ch = self.repo.channels.get(channel_id)
        if not ch or self.repo.channel_mode(channel_id) == "off":
            return 0
        self._running.add(channel_id)
        try:
            async with self._sem:
                if not ch.last_message_id:
                    # first time: establish a baseline, don't replay history
                    latest = await self.rest.get_messages(channel_id, limit=1)
                    if latest:
                        await self.repo.set_last_message_id(channel_id, str(latest[0]["id"]))
                    return 0
                msgs = await self.fetch_since(channel_id, ch.last_message_id)
                for m in msgs:
                    m.guild_id = m.guild_id or ch.guild_id
                if not msgs:
                    return 0
                if len(msgs) > self.burst_threshold:
                    await self.router.on_backlog(channel_id, msgs)
                else:
                    for m in msgs:
                        await self.router.on_message(m, source="backfill")
                return len(msgs)
        except FluxerHTTPError as e:
            if e.status in (403, 404):
                log.warning("backfill: no access to channel %s (%s)", channel_id, e.status)
            else:
                log.warning("backfill of %s failed: %s", channel_id, e)
            return 0
        except Exception:  # noqa: BLE001
            log.exception("backfill of %s failed", channel_id)
            return 0
        finally:
            self._running.discard(channel_id)

    async def backfill_all(self) -> int:
        self.runs += 1
        chans = [c.id for c in self.repo.active_channels()]
        results = await asyncio.gather(*(self.backfill_channel(c) for c in chans))
        total = sum(results)
        if total:
            log.info("backfill: %d messages across %d channels", total, len(chans))
        return total
