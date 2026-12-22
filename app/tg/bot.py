"""aiogram Bot + Dispatcher wiring."""
from __future__ import annotations

from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault

from app.context import AppContext
from app.tg import user
from app.tg.admin import github, moderation, servers, system
from app.tg.admin.middleware import AdminCallbackGuard, AdminOnlyMiddleware, IsAdmin, IsEditor


def create_bot(token: str, proxy: str = "") -> Bot:
    """`proxy` (TG_PROXY): http://, socks5:// or socks4:// URL for all Bot API requests."""
    session = AiohttpSession(proxy=proxy) if proxy else None
    return Bot(token=token, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))


def create_dispatcher(ctx: AppContext) -> Dispatcher:
    admin_ids = list(ctx.settings.admin_ids)
    dp = Dispatcher(storage=MemoryStorage(), ctx=ctx)
    # Every callback passes through this guard: admin callback_data from a non-admin never reaches a handler.
    dp.callback_query.outer_middleware(AdminCallbackGuard(admin_ids))

    admin = Router(name="admin")
    admin.message.filter(IsAdmin(admin_ids))
    admin.callback_query.filter(IsAdmin(admin_ids))
    admin.message.middleware(AdminOnlyMiddleware(admin_ids))
    admin.callback_query.middleware(AdminOnlyMiddleware(admin_ids))
    admin.include_routers(system.router, servers.router)

    # Buttons under posts (+ the edit dialog): admins anywhere, everyone in an editor-mode chat.
    editor = Router(name="editor")
    editor.message.filter(IsEditor(admin_ids))
    editor.callback_query.filter(IsEditor(admin_ids))
    editor.include_router(moderation.router)

    # Release commands check per-group grants before doing any work.
    dp.include_routers(github.router, editor, admin, user.router)
    return dp


async def set_commands(bot: Bot, admin_ids: list[int]) -> None:
    await bot.set_my_commands([BotCommand(command="start", description="Меню")], scope=BotCommandScopeDefault())
    admin_cmds = [BotCommand(command=c, description=d) for c, d in (
        ("servers", "Серверы и каналы"), ("status", "Состояние"), ("usage", "Расход LLM"),
        ("users", "Подписчики"), ("invite", "Инвайт-код"), ("broadcast", "Рассылка"),
        ("settings", "Настройки"), ("editors", "Режим редакции группы"), ("github", "Релизы GitHub и GTAHub"),
        ("help", "Помощь"))]
    for aid in admin_ids:
        try:
            await bot.set_my_commands(admin_cmds, scope=BotCommandScopeChat(chat_id=aid))
        except Exception:  # noqa: BLE001 - admin never started the bot yet
            pass
