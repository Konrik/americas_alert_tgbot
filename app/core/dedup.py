"""Deduplication by message id and by normalized URL (sliding window)."""
from __future__ import annotations

from typing import Iterable

from app.core.fastpath import normalize_url
from app.db.repo import Repo


class Dedup:
    def __init__(self, repo: Repo, days: int = 7) -> None:
        self.repo = repo
        self.days = days

    async def is_seen(self, message_id: str) -> bool:
        return await self.repo.get_seen(message_id) is not None

    async def split_urls(self, urls: Iterable[str]) -> tuple[list[str], list[str]]:
        """-> (new_urls, already_sent_urls), original spelling, order kept, duplicates removed."""
        urls = list(dict.fromkeys(urls))
        norm = {u: normalize_url(u) for u in urls}
        sent = await self.repo.urls_sent_recently(set(norm.values()), self.days)
        new, old, used = [], [], set()
        for u in urls:
            n = norm[u]
            if n in used:
                continue
            used.add(n)
            (old if n in sent else new).append(u)
        return new, old

    async def remember(self, urls: Iterable[str], event_id: int | None) -> None:
        await self.repo.remember_urls({normalize_url(u) for u in urls}, event_id)
