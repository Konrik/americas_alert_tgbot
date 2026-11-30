"""Service container shared by Telegram handlers and background tasks."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.fluxer.models import Channel, Guild

if TYPE_CHECKING:
    from app.config import Settings
    from app.core.github import GitHubWatcher
    from app.core.health import Health
    from app.core.router import Router
    from app.db.repo import Repo
    from app.fluxer.backfill import Backfiller
    from app.fluxer.gateway import FluxerGateway
    from app.fluxer.rest import FluxerREST
    from app.llm.client import DeepSeekClient
    from app.llm.worker import LLMWorker
    from app.tg.delivery import Delivery
    from app.tg.notify import SendQueue

log = logging.getLogger(__name__)


@dataclass
class AppContext:
    settings: "Settings"
    repo: "Repo"
    queue: "SendQueue"
    delivery: "Delivery"
    llm: "DeepSeekClient"
    worker: "LLMWorker"
    router: "Router"
    rest: "FluxerREST | None" = None
    gateway: "FluxerGateway | None" = None
    backfill: "Backfiller | None" = None
    health: "Health | None" = None
    github: "GitHubWatcher | None" = None
    bot: Any = None
    bot_username: str | None = None
    fluxer_user: dict | None = None
    started_at: float = field(default_factory=time.time)
    broadcast_drafts: dict[int, str] = field(default_factory=dict)
    autopick: dict[str, dict[str, str]] = field(default_factory=dict)

    async def sync_from_rest(self) -> int:
        """Refresh guilds and channels via REST (used at start-up and by the 🔄 button)."""
        if not self.rest:
            return 0
        guilds = await self.rest.get_guilds()
        for g in guilds:
            try:
                chans = [Channel.from_dict(c, str(g["id"])) for c in await self.rest.get_guild_channels(str(g["id"]))]
            except Exception as e:  # noqa: BLE001
                log.warning("cannot list channels of guild %s: %s", g.get("id"), e)
                chans = []
            await self.router.on_guild(Guild(id=str(g["id"]), name=g.get("name") or "", channels=chans),
                                       notify_new=True)
        known = {str(g["id"]) for g in guilds}
        for gid, row in list(self.repo.guilds.items()):
            if gid not in known and row.available:
                await self.repo.update_guild(gid, available=False)
        return len(guilds)

    async def activate_channels(self, channel_ids: list[str]) -> None:
        """A channel was switched on: start from 'now', never replay its history."""
        for cid in channel_ids:
            await self.repo.clear_last_message_id(cid)
            if self.backfill:
                await self.backfill.backfill_channel(cid)  # establishes the baseline

    async def on_guild_enabled(self, guild_id: str) -> None:
        if self.gateway:
            await self.gateway.lazy_request([guild_id])
        await self.activate_channels([c.id for c in self.repo.guild_channels(guild_id) if c.mode != "off"])
