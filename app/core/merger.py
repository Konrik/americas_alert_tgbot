"""Merges consecutive messages of one author in one channel into a block for the LLM.

A block stays open while the gap between messages is <= window seconds (message timestamps).
When nothing new arrives for `window` seconds the block is flushed through `on_flush`.
The fast-path push never waits for the merger: the router pushes first and only then adds.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from app.fluxer.models import Message

log = logging.getLogger(__name__)

BlockKey = tuple[str, str]  # (channel_id, author_id)


@dataclass
class Block:
    key: BlockKey
    guild_id: str
    mode: str
    messages: list[Message] = field(default_factory=list)
    anchor_event_id: int | None = None   # instant: TG post whose summary this block feeds
    event_ids: list[int] = field(default_factory=list)

    @property
    def last_ts(self) -> float:
        return self.messages[-1].timestamp

    @property
    def first_id(self) -> str:
        return self.messages[0].id

    @property
    def text(self) -> str:
        return "\n\n".join(m.full_text for m in self.messages if m.full_text)

    def source(self) -> dict[str, str]:
        return {m.id: m.full_text for m in self.messages}

    def replace(self, msg: Message) -> bool:
        for i, m in enumerate(self.messages):
            if m.id == msg.id:
                self.messages[i] = msg
                return True
        return False


FlushCb = Callable[[Block], Awaitable[None]]


class Merger:
    def __init__(self, window_sec: float, on_flush: FlushCb | None = None, *, flush_delay: float | None = None) -> None:
        self.window = window_sec
        self.flush_delay = window_sec if flush_delay is None else flush_delay
        self.on_flush = on_flush
        self.blocks: dict[BlockKey, Block] = {}
        self._timers: dict[BlockKey, asyncio.TimerHandle] = {}
        self._tasks: set[asyncio.Task] = set()

    def __len__(self) -> int:
        return len(self.blocks)

    def add(self, msg: Message, mode: str) -> tuple[Block, bool]:
        """Add a message; returns (block, is_new_block). Schedules a flush after the quiet period."""
        key: BlockKey = (msg.channel_id, msg.author.id)
        block = self.blocks.get(key)
        is_new = (block is None or block.mode != mode or msg.timestamp - block.last_ts > self.window
                  or msg.timestamp < block.messages[0].timestamp - self.window)
        if is_new:
            if block is not None:
                self._flush_now(key)
            block = Block(key=key, guild_id=msg.guild_id or "", mode=mode, messages=[msg])
            self.blocks[key] = block
        else:
            assert block is not None
            if not block.replace(msg):
                block.messages.append(msg)
                block.messages.sort(key=lambda m: int(m.id))
        self._schedule(key)
        return block, is_new

    def find_by_message(self, message_id: str) -> Block | None:
        for b in self.blocks.values():
            if any(m.id == message_id for m in b.messages):
                return b
        return None

    def _schedule(self, key: BlockKey) -> None:
        if self.on_flush is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if (h := self._timers.pop(key, None)) is not None:
            h.cancel()
        self._timers[key] = loop.call_later(self.flush_delay, self._flush_now, key)

    def _flush_now(self, key: BlockKey) -> None:
        if (h := self._timers.pop(key, None)) is not None:
            h.cancel()
        block = self.blocks.pop(key, None)
        if block is None or self.on_flush is None:
            return
        task = asyncio.get_running_loop().create_task(self._run_flush(block))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run_flush(self, block: Block) -> None:
        try:
            assert self.on_flush
            await self.on_flush(block)
        except Exception:  # noqa: BLE001 - one bad block must not kill the service
            log.exception("merger flush failed for %s", block.key)

    async def flush_all(self) -> None:
        for key in list(self.blocks):
            self._flush_now(key)
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
