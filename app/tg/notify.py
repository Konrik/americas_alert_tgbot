"""Telegram send queue with rate limits.

Limits: <= `global_rate` msg/s overall, >= `chat_interval` s between messages to one chat,
<= `group_per_minute` msg/min to a group/channel (negative chat id). RetryAfter -> wait and retry.
403 / blocked -> `on_forbidden(chat_id)` and the job is dropped.

The queue is transport-agnostic: it talks to a `Sender` (AiogramSender in production, fakes in tests).
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

log = logging.getLogger(__name__)


class ChatForbidden(Exception):
    """Bot blocked / kicked / chat not found. Never retry."""


class RetryAfter(Exception):
    def __init__(self, seconds: float) -> None:
        super().__init__(f"retry after {seconds}s")
        self.seconds = seconds


class PermanentError(Exception):
    """Bad request that will not succeed on retry."""


class Sender(Protocol):
    async def send(self, chat_id: int, text: str, *, topic_id: int | None, markup: Any, silent: bool) -> int: ...

    async def edit(self, chat_id: int, message_id: int, text: str, *, markup: Any) -> None: ...

    async def send_photos(self, chat_id: int, photos: list[Any], *, topic_id: int | None, reply_to: int | None,
                          silent: bool) -> list[str]: ...


# A photo is either a Telegram file_id (str) or (filename, bytes) to upload.
Photo = str | tuple[str, bytes]


class AiogramSender:
    def __init__(self, bot: Any) -> None:
        self.bot = bot

    async def send(self, chat_id: int, text: str, *, topic_id: int | None, markup: Any, silent: bool) -> int:
        from aiogram.types import LinkPreviewOptions
        async with self._translate():
            msg = await self.bot.send_message(
                chat_id, text, message_thread_id=topic_id, reply_markup=markup, disable_notification=silent,
                link_preview_options=LinkPreviewOptions(is_disabled=True))
            return msg.message_id
        raise AssertionError("unreachable")

    async def edit(self, chat_id: int, message_id: int, text: str, *, markup: Any) -> None:
        from aiogram.types import LinkPreviewOptions
        async with self._translate(edit=True):
            await self.bot.edit_message_text(text=text, chat_id=chat_id, message_id=message_id, reply_markup=markup,
                                             link_preview_options=LinkPreviewOptions(is_disabled=True))

    async def send_photos(self, chat_id: int, photos: list[Photo], *, topic_id: int | None, reply_to: int | None,
                          silent: bool) -> list[str]:
        """One photo or an album, as a reply to the post. Returns file_ids to reuse for other chats.
        Telegram refuses some images as photos (odd dimensions): those go as documents instead."""
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.types import BufferedInputFile, InputMediaDocument, InputMediaPhoto, ReplyParameters

        def media(p: Photo) -> Any:
            return p if isinstance(p, str) else BufferedInputFile(p[1], filename=p[0])
        kw = dict(message_thread_id=topic_id, disable_notification=silent,
                  reply_parameters=ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
                  if reply_to else None)
        async with self._translate():
            try:
                if len(photos) == 1:
                    m = await self.bot.send_photo(chat_id, media(photos[0]), **kw)
                    return [m.photo[-1].file_id] if m.photo else []
                msgs = await self.bot.send_media_group(chat_id, [InputMediaPhoto(media=media(p)) for p in photos], **kw)
                return [m.photo[-1].file_id for m in msgs if m.photo]
            except TelegramBadRequest as e:
                if any(isinstance(p, str) for p in photos):
                    raise  # cached photo file_ids: nothing to fall back to
                log.info("photos rejected (%s), sending as documents", e)
                if len(photos) == 1:
                    await self.bot.send_document(chat_id, media(photos[0]), **kw)
                else:
                    await self.bot.send_media_group(chat_id, [InputMediaDocument(media=media(p)) for p in photos], **kw)
                return []
        raise AssertionError("unreachable")

    class _translate:
        def __init__(self, edit: bool = False) -> None:
            self.edit = edit

        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, et: Any, exc: BaseException | None, tb: Any) -> bool:
            if exc is None:
                return False
            from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound,
                                            TelegramRetryAfter)
            if isinstance(exc, TelegramRetryAfter):
                raise RetryAfter(float(exc.retry_after)) from exc
            if isinstance(exc, TelegramForbiddenError):
                raise ChatForbidden(str(exc)) from exc
            if isinstance(exc, (TelegramBadRequest, TelegramNotFound)):
                msg = str(exc).lower()
                if self.edit and "not modified" in msg:
                    return True  # swallow: nothing changed
                if "chat not found" in msg or "user is deactivated" in msg or "bot was blocked" in msg:
                    raise ChatForbidden(str(exc)) from exc
                raise PermanentError(str(exc)) from exc
            return False


@dataclass
class Job:
    kind: str                      # send | edit | photos
    chat_id: int
    text: str
    topic_id: int | None = None
    markup: Any = None
    silent: bool = False
    message_id: int | None = None
    photos: list[Any] | None = None       # kind == "photos"
    future: asyncio.Future = field(default=None)  # type: ignore[assignment]
    attempts: int = 0


class _Lane:
    def __init__(self) -> None:
        self.sends: deque[Job] = deque()
        self.edits: deque[Job] = deque()
        self.task: asyncio.Task | None = None
        self.last_sent = 0.0
        self.minute: deque[float] = deque()

    def pop(self) -> Job | None:
        if self.sends:
            return self.sends.popleft()
        if self.edits:
            return self.edits.popleft()
        return None

    def __len__(self) -> int:
        return len(self.sends) + len(self.edits)


class _GlobalLimiter:
    def __init__(self, rate: float) -> None:
        self.interval = 1.0 / rate if rate > 0 else 0.0
        self._next = 0.0
        self._lock = asyncio.Lock()
        self.paused_until = 0.0

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            t = max(self._next, self.paused_until)
            if t > now:
                await asyncio.sleep(t - now)
                now = time.monotonic()
            self._next = now + self.interval


class SendQueue:
    def __init__(self, sender: Sender, *, global_rate: float = 25.0, chat_interval: float = 1.0,
                 group_per_minute: int = 20, max_attempts: int = 4,
                 on_forbidden: Callable[[int], Awaitable[None]] | None = None) -> None:
        self.sender = sender
        self.chat_interval = chat_interval
        self.group_per_minute = group_per_minute
        self.max_attempts = max_attempts
        self.on_forbidden = on_forbidden
        self._limiter = _GlobalLimiter(global_rate)
        self._lanes: dict[int, _Lane] = {}
        self._closed = False
        self.sent_count = 0
        self.failed_count = 0

    @property
    def size(self) -> int:
        return sum(len(lane) for lane in self._lanes.values())

    # ------------------------------------------------------------------ public API
    def submit(self, job: Job) -> asyncio.Future:
        loop = asyncio.get_running_loop()
        job.future = loop.create_future()
        if self._closed:
            job.future.set_result(None)
            return job.future
        lane = self._lanes.setdefault(job.chat_id, _Lane())
        (lane.edits if job.kind == "edit" else lane.sends).append(job)
        if lane.task is None or lane.task.done():
            lane.task = loop.create_task(self._run_lane(job.chat_id, lane))
        return job.future

    async def send(self, chat_id: int, text: str, *, topic_id: int | None = None, markup: Any = None,
                   silent: bool = False) -> int | None:
        """Returns Telegram message_id or None on failure."""
        return await self.submit(Job("send", chat_id, text, topic_id=topic_id, markup=markup, silent=silent))

    async def edit(self, chat_id: int, message_id: int, text: str, *, markup: Any = None) -> bool:
        res = await self.submit(Job("edit", chat_id, text, markup=markup, message_id=message_id))
        return bool(res)

    async def send_photos(self, chat_id: int, photos: list[Any], *, topic_id: int | None = None,
                          reply_to: int | None = None, silent: bool = True) -> list[str] | None:
        """Album under a post. Returns file_ids ([] if sent as documents) or None on failure."""
        return await self.submit(Job("photos", chat_id, "", topic_id=topic_id, silent=silent, message_id=reply_to,
                                     photos=photos))

    async def drain(self, timeout: float = 10.0) -> None:
        tasks = [lane.task for lane in self._lanes.values() if lane.task and not lane.task.done()]
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)

    async def close(self, timeout: float = 10.0) -> None:
        await self.drain(timeout)
        self._closed = True
        for lane in self._lanes.values():
            if lane.task and not lane.task.done():
                lane.task.cancel()
            for j in [*lane.sends, *lane.edits]:
                if not j.future.done():
                    j.future.set_result(None)

    # ------------------------------------------------------------------ internals
    async def _pace(self, chat_id: int, lane: _Lane) -> None:
        now = time.monotonic()
        wait = lane.last_sent + self.chat_interval - now
        if chat_id < 0 and self.group_per_minute > 0:
            while lane.minute and now - lane.minute[0] > 60:
                lane.minute.popleft()
            if len(lane.minute) >= self.group_per_minute:
                wait = max(wait, lane.minute[0] + 60 - now)
        if wait > 0:
            await asyncio.sleep(wait)
        await self._limiter.wait()

    async def _run_lane(self, chat_id: int, lane: _Lane) -> None:
        while (job := lane.pop()) is not None:
            await self._pace(chat_id, lane)
            try:
                if job.kind == "send":
                    res: Any = await self.sender.send(job.chat_id, job.text, topic_id=job.topic_id,
                                                      markup=job.markup, silent=job.silent)
                elif job.kind == "photos":
                    res = await self.sender.send_photos(job.chat_id, job.photos or [], topic_id=job.topic_id,
                                                        reply_to=job.message_id, silent=job.silent)
                else:
                    assert job.message_id is not None
                    await self.sender.edit(job.chat_id, job.message_id, job.text, markup=job.markup)
                    res = True
                t = time.monotonic()
                lane.last_sent = t
                lane.minute.append(t)
                self.sent_count += 1
                if not job.future.done():
                    job.future.set_result(res)
            except RetryAfter as e:
                log.warning("TG RetryAfter %.1fs for chat %s", e.seconds, chat_id)
                lane.last_sent = time.monotonic() + e.seconds
                (lane.edits if job.kind == "edit" else lane.sends).appendleft(job)
            except ChatForbidden as e:
                log.info("TG chat %s forbidden: %s", chat_id, e)
                self.failed_count += 1
                self._fail_lane(lane, job)
                if self.on_forbidden:
                    try:
                        await self.on_forbidden(chat_id)
                    except Exception:  # noqa: BLE001
                        log.exception("on_forbidden failed")
                return
            except PermanentError as e:
                log.warning("TG %s to %s failed permanently: %s", job.kind, chat_id, e)
                self.failed_count += 1
                if not job.future.done():
                    job.future.set_result(None)
            except asyncio.CancelledError:
                if not job.future.done():
                    job.future.set_result(None)
                raise
            except Exception as e:  # network etc.
                job.attempts += 1
                if job.attempts >= self.max_attempts:
                    log.error("TG %s to %s failed after %d attempts: %s", job.kind, chat_id, job.attempts, e)
                    self.failed_count += 1
                    if not job.future.done():
                        job.future.set_result(None)
                else:
                    log.warning("TG %s to %s error (%s), retrying", job.kind, chat_id, e)
                    lane.last_sent = time.monotonic() + min(2 ** job.attempts, 30)
                    (lane.edits if job.kind == "edit" else lane.sends).appendleft(job)

    @staticmethod
    def _fail_lane(lane: _Lane, job: Job) -> None:
        for j in [job, *lane.sends, *lane.edits]:
            if not j.future.done():
                j.future.set_result(None)
        lane.sends.clear()
        lane.edits.clear()
