"""Watchdog: polling fallback when the WebSocket is down, admin alerts, periodic DB pruning."""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.config import Settings
    from app.db.repo import Repo
    from app.fluxer.backfill import Backfiller
    from app.fluxer.gateway import FluxerGateway
    from app.tg.delivery import Delivery

log = logging.getLogger(__name__)


class Health:
    def __init__(self, settings: "Settings", repo: "Repo", gateway: "FluxerGateway", backfill: "Backfiller",
                 delivery: "Delivery", tick: float = 5.0) -> None:
        self.settings = settings
        self.repo = repo
        self.gateway = gateway
        self.backfill = backfill
        self.delivery = delivery
        self.tick = tick
        self.polling = False
        self._last_poll = 0.0
        self._ws_alerted = False
        self._last_prune = 0.0
        self._auth_alert_at = 0.0
        self.started_at = time.time()

    async def step(self) -> None:
        st = self.gateway.status()
        now = time.monotonic()
        down_for = st["down_for"] if not st["connected"] else 0.0

        if down_for > self.settings.polling_fallback_after_sec:
            if not self.polling:
                log.warning("WS down for %.0fs -> polling fallback every %ss", down_for,
                            self.settings.polling_interval_sec)
                self.polling = True
            if now - self._last_poll >= self.settings.polling_interval_sec:
                self._last_poll = now
                await self.backfill.backfill_all()
        elif self.polling and st["connected"]:
            log.info("WS is back -> polling fallback off")
            self.polling = False

        if down_for > self.settings.alert_ws_down_sec and not self._ws_alerted:
            self._ws_alerted = True
            extra = f"\nПричина: <code>{st['fatal']}</code>" if st.get("fatal") else ""
            await self.delivery.notify_admins(
                f"🚨 Fluxer WebSocket не поднимается уже {int(down_for // 60)} мин. Работает polling раз в "
                f"{self.settings.polling_interval_sec} с.{extra}")
        elif st["connected"] and self._ws_alerted:
            self._ws_alerted = False
            await self.delivery.notify_admins("✅ Fluxer WebSocket снова подключён.")

        self._touch_heartbeat()

        if now - self._last_prune > 6 * 3600:
            self._last_prune = now
            await self.repo.prune(self.settings.dedup_days)

    def _touch_heartbeat(self) -> None:
        """Docker HEALTHCHECK reads this file's mtime (see Dockerfile)."""
        try:
            path = Path(self.settings.db_path).parent / "heartbeat"
            path.write_text(str(int(time.time())))
        except OSError:
            pass

    async def run(self) -> None:
        while True:
            try:
                await self.step()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("health step failed")
            await asyncio.sleep(self.tick)

    async def on_auth_error(self, exc: Exception) -> None:
        now = time.monotonic()
        if now - self._auth_alert_at < 3600 and self._auth_alert_at:
            return
        self._auth_alert_at = now
        log.error("Fluxer authentication failed: %s", exc)
        await self.delivery.notify_admins(
            f"🚨 Fluxer отклонил токен (401/4004): <code>{exc}</code>\nПроверьте FLUXER_TOKEN и FLUXER_AUTH_MODE.")
