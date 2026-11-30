"""Entry point: wiring, start-up sequence, graceful shutdown.

    python -m app.main
"""
from __future__ import annotations

import asyncio
import logging
import re
import signal
import sys

import aiohttp

from app.config import Settings, get_settings
from app.context import AppContext
from app.core.github import GitHubWatcher
from app.core.health import Health
from app.core.router import Router
from app.db.repo import Repo
from app.fluxer.backfill import Backfiller
from app.fluxer.gateway import FluxerGateway, GatewayFatal
from app.fluxer.rest import FluxerAuthError, FluxerREST
from app.llm.client import DeepSeekClient
from app.llm.worker import DigestScheduler, LLMWorker
from app.tg.bot import create_bot, create_dispatcher, set_commands
from app.tg.delivery import Delivery
from app.tg.notify import AiogramSender, SendQueue

log = logging.getLogger("app")


def make_image_fetcher(session: aiohttp.ClientSession, max_bytes: int = 10 * 1024 * 1024):
    async def fetch(url: str) -> bytes | None:
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=60)) as resp:
                if resp.status != 200:
                    log.warning("image %s: HTTP %s", url.split("?")[0], resp.status)
                    return None
                if resp.content_length and resp.content_length > max_bytes:
                    return None
                data = bytearray()
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    data += chunk
                    if len(data) > max_bytes:
                        return None
                return bytes(data)
        except Exception as e:  # noqa: BLE001
            log.warning("image %s: %s", url.split("?")[0], e)
            return None
    return fetch


def create_fluxer_session(proxy: str = "") -> aiohttp.ClientSession:
    """Session for Fluxer REST + gateway; `proxy` (FLUXER_PROXY) is an http/socks4/socks5 URL."""
    if not proxy:
        return aiohttp.ClientSession()
    from aiohttp_socks import ProxyConnector
    return aiohttp.ClientSession(connector=ProxyConnector.from_url(proxy, rdns=True))


class RedactingFilter(logging.Filter):
    """Never let tokens reach the logs."""

    def __init__(self, secrets: list[str]) -> None:
        super().__init__()
        self.secrets = [s for s in secrets if s and len(s) >= 8]
        # Telegram bot tokens inside URLs (aiogram/aiohttp debug output)
        self.tg_url = re.compile(r"bot\d+:[A-Za-z0-9_-]{20,}")

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        new = msg
        for s in self.secrets:
            new = new.replace(s, "***")
        new = self.tg_url.sub("bot***", new)
        if new != msg:
            record.msg, record.args = new, None
        return True


def setup_logging(settings: Settings) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    handler.addFilter(RedactingFilter([settings.fluxer_token, settings.tg_bot_token, settings.deepseek_api_key,
                                             settings.github_token]))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(settings.log_level.upper())
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def _tg_get_me(bot) -> object:
    from aiogram.exceptions import TelegramUnauthorizedError
    delay = 2.0
    for attempt in range(1, 8):
        try:
            return await bot.get_me()
        except TelegramUnauthorizedError:
            raise SystemExit("TG_BOT_TOKEN was rejected by Telegram") from None
        except Exception as e:  # noqa: BLE001 - network: retry, then let the container restart us
            if attempt == 7:
                raise
            log.warning("Telegram unreachable (%s), retry in %.0fs", e, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)
    raise AssertionError("unreachable")


async def run(settings: Settings) -> None:
    if not settings.tg_bot_token:
        raise SystemExit("TG_BOT_TOKEN is required")
    if not settings.admin_ids:
        raise SystemExit("ADMIN_IDS is required")
    if settings.fluxer_auth_mode == "user":
        log.warning("⚠️ FLUXER_AUTH_MODE=user: automating a user account may violate Fluxer's terms and get the "
                    "account banned. Use a separate account; it never joins servers by itself.")

    repo = Repo(settings.db_path)
    await repo.connect()

    bot = create_bot(settings.tg_bot_token, proxy=settings.tg_proxy)
    if settings.tg_proxy:
        log.info("Telegram via proxy %s", settings.tg_proxy.split("@")[-1])
    sender = AiogramSender(bot)
    queue = SendQueue(sender, global_rate=settings.tg_global_rate, chat_interval=settings.tg_chat_interval,
                      group_per_minute=settings.tg_group_per_minute)
    delivery = Delivery(repo, queue, settings)
    queue.on_forbidden = delivery.on_forbidden

    http = aiohttp.ClientSession()  # direct: AUTO_VERIFY downloads
    fluxer_http = create_fluxer_session(settings.fluxer_proxy)
    delivery.fetch_image = make_image_fetcher(fluxer_http)  # attachments live on Fluxer's CDN
    if settings.fluxer_proxy:
        log.info("Fluxer via proxy %s", settings.fluxer_proxy.split("@")[-1])
    llm = DeepSeekClient(settings, repo)
    worker = LLMWorker(settings.llm_workers)
    router = Router(repo, delivery, llm, worker, settings, http=http)
    ctx = AppContext(settings=settings, repo=repo, queue=queue, delivery=delivery, llm=llm, worker=worker,
                     router=router, bot=bot)
    ctx.github = GitHubWatcher(repo, delivery, llm, settings, session=http)  # GitHub is reachable directly

    tasks: list[asyncio.Task] = []
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass

    try:
        me_tg = await _tg_get_me(bot)
        ctx.bot_username = me_tg.username
        log.info("Telegram bot @%s", me_tg.username)
        await set_commands(bot, list(settings.admin_ids))

        if not settings.llm_enabled:
            log.warning("DEEPSEEK_API_KEY is empty: summaries, digests and auto-pick are disabled")

        if settings.fluxer_token:
            rest = FluxerREST(fluxer_http, settings.fluxer_api_base, settings.fluxer_token, settings.fluxer_auth_mode)
            ctx.rest = rest
            gateway = FluxerGateway(fluxer_http, settings.fluxer_gateway, settings.fluxer_token, settings.fluxer_auth_mode,
                                    router.handle_dispatch)
            ctx.gateway = gateway
            backfill = Backfiller(rest, repo, router, max_messages=settings.backfill_max_messages,
                                  burst_threshold=settings.backfill_burst_threshold)
            ctx.backfill = backfill
            health = Health(settings, repo, gateway, backfill, delivery)
            ctx.health = health
            rest.on_auth_error = health.on_auth_error

            async def on_fatal(e: GatewayFatal) -> None:
                if e.code == 4004:
                    await health.on_auth_error(e)
                else:
                    await delivery.notify_admins(f"🚨 Fluxer Gateway: <code>{e}</code>")

            async def on_ready(resumed: bool) -> None:
                # After (re)connect: catch up on anything the replay buffer could not cover.
                tasks.append(asyncio.create_task(backfill.backfill_all(), name="backfill"))

            router.on_channel_activity = backfill.backfill_channel
            gateway.on_fatal = on_fatal
            gateway.on_ready = on_ready
            gateway.active_guilds = lambda: [g.id for g in repo.enabled_guilds()]

            try:
                ctx.fluxer_user = await rest.get_me()
                router.self_user_id = str(ctx.fluxer_user.get("id"))
                log.info("Fluxer account: %s (%s mode)", ctx.fluxer_user.get("username"), settings.fluxer_auth_mode)
                n = await ctx.sync_from_rest()
                log.info("Fluxer: %d guilds", n)
            except FluxerAuthError as e:
                await health.on_auth_error(e)
            except Exception as e:  # noqa: BLE001 - REST down: the gateway/polling will catch up
                log.warning("Fluxer REST start-up sync failed: %s", e)

            tasks.append(asyncio.create_task(gateway.run(), name="gateway"))
            tasks.append(asyncio.create_task(health.run(), name="health"))
        else:
            log.error("FLUXER_TOKEN is empty: only the Telegram side is running")
            await delivery.notify_admins("⚠️ FLUXER_TOKEN не задан — мониторинг Fluxer не запущен.")

        worker.start()
        scheduler = DigestScheduler(repo, settings.digest_interval_hours, router.run_digests)
        tasks.append(asyncio.create_task(scheduler.run(), name="digest"))
        tasks.append(asyncio.create_task(ctx.github.run(), name="github"))

        dp = create_dispatcher(ctx)
        tasks.append(asyncio.create_task(
            dp.start_polling(bot, handle_signals=False, allowed_updates=dp.resolve_used_update_types()),
            name="tg-polling"))
        log.info("Service started")
        await stop.wait()
    finally:
        log.info("Shutting down…")
        if ctx.gateway:
            await ctx.gateway.stop()
        for t in tasks:
            if t.get_name() == "tg-polling":
                t.cancel()  # stop taking new Telegram updates first
        await router.shutdown()        # flush merge buffers (summary blocks get sent)
        await worker.join(timeout=15)
        await queue.close(timeout=15)  # deliver what is queued
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await worker.stop()
        await http.close()
        await fluxer_http.close()
        await bot.session.close()
        await repo.close()
        log.info("Bye")


def main() -> None:
    settings = get_settings()
    setup_logging(settings)
    asyncio.run(run(settings))


if __name__ == "__main__":
    main()
