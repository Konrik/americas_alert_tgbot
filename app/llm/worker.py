"""LLM job queue with per-key coalescing/debounce, plus the digest scheduler.

`submit(key, factory, delay)`: if a job with the same key is already waiting, it is replaced
(the newest state wins) - so a 3-part announcement produces one LLM call, not three.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable, Hashable

from app.db.repo import Repo

log = logging.getLogger(__name__)

Factory = Callable[[], Awaitable[None]]


class LLMWorker:
    def __init__(self, workers: int = 2) -> None:
        self.n_workers = max(1, workers)
        self._queue: asyncio.Queue[Hashable] = asyncio.Queue()
        self._pending: dict[Hashable, Factory] = {}
        self._queued: set[Hashable] = set()
        self._timers: dict[Hashable, asyncio.TimerHandle] = {}
        self._tasks: list[asyncio.Task] = []
        self.done = 0

    @property
    def size(self) -> int:
        return len(self._pending)

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._tasks = [loop.create_task(self._run(), name=f"llm-worker-{i}") for i in range(self.n_workers)]

    async def stop(self) -> None:
        for h in self._timers.values():
            h.cancel()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def submit(self, key: Hashable, factory: Factory, delay: float = 0.0) -> None:
        self._pending[key] = factory
        if (h := self._timers.pop(key, None)) is not None:
            h.cancel()
        if delay > 0:
            self._timers[key] = asyncio.get_running_loop().call_later(delay, self._enqueue, key)
        else:
            self._enqueue(key)

    def _enqueue(self, key: Hashable) -> None:
        self._timers.pop(key, None)
        if key in self._queued:
            return
        self._queued.add(key)
        self._queue.put_nowait(key)

    async def join(self, timeout: float = 30.0) -> None:
        """Wait until nothing is pending (tests / shutdown)."""
        deadline = time.monotonic() + timeout
        while (self._pending or self._queued or self._timers) and time.monotonic() < deadline:
            await asyncio.sleep(0.01)

    async def _run(self) -> None:
        while True:
            key = await self._queue.get()
            self._queued.discard(key)
            factory = self._pending.pop(key, None)
            if factory is None:
                continue
            try:
                await factory()
                self.done += 1
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("LLM job %s failed", key)


class DigestScheduler:
    """Runs `callback` every DIGEST_INTERVAL_HOURS (runtime-configurable), surviving restarts via kv."""

    def __init__(self, repo: Repo, default_hours: int, callback: Callable[[], Awaitable[None]],
                 check_every: float = 60.0) -> None:
        self.repo = repo
        self.default_hours = default_hours
        self.callback = callback
        self.check_every = check_every

    def interval_hours(self) -> int:
        try:
            return int(self.repo.get_kv("digest_interval_hours") or self.default_hours)
        except ValueError:
            return self.default_hours

    async def tick(self) -> bool:
        last = int(self.repo.get_kv("digest_last_run") or 0)
        now = int(time.time())
        if last == 0:
            await self.repo.set_kv("digest_last_run", str(now))
            return False
        if now - last < self.interval_hours() * 3600:
            return False
        await self.repo.set_kv("digest_last_run", str(now))
        await self.callback()
        return True

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("digest tick failed")
            await asyncio.sleep(self.check_every)
