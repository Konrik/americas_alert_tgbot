"""Subscriber side: /start (open | invite | approve), subscriptions, pause, unsubscribe."""
from __future__ import annotations

import time

from aiogram import F, Router
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import CallbackQuery, Message

from app.context import AppContext
from app.db.repo import DEFAULT_CATEGORIES
from app.tg import keyboards as kb
from app.tg.admin.common import safe_edit
from app.tg.callbacks import SCb
from app.tg.render import esc

router = Router(name="subscriber")
router.message.filter(F.chat.type == "private")

MENU_TEXT = "📡 Уведомления о релизах, билдах и сливах с серверов Fluxer.\nВыберите действие:"


def subscribe_mode(ctx: AppContext) -> str:
    return ctx.repo.get_kv("subscribe_mode") or ctx.settings.subscribe_mode


async def _activate(ctx: AppContext, tg_id: int, username: str | None) -> None:
    await ctx.repo.upsert_user(tg_id, username, role="subscriber", active=True)
    if not await ctx.repo.get_subscriptions(tg_id):
        for g in ctx.repo.enabled_guilds():
            await ctx.repo.set_subscription(tg_id, g.id, DEFAULT_CATEGORIES, False)


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, ctx: AppContext) -> None:
    user = message.from_user
    if not user:
        return
    existing = await ctx.repo.get_user(user.id)
    if existing and existing.banned:
        return await message.answer("⛔ Доступ закрыт.")
    if existing and existing.role == "subscriber":
        if not existing.active:
            await ctx.repo.update_user(user.id, active=True, username=user.username)
        return await message.answer(MENU_TEXT, reply_markup=kb.sub_menu_kb())

    mode = subscribe_mode(ctx)
    if mode == "open":
        await _activate(ctx, user.id, user.username)
        return await message.answer("✅ Вы подписаны.\n" + MENU_TEXT, reply_markup=kb.sub_menu_kb())
    if mode == "invite":
        code = (command.args or "").strip()
        if code and await ctx.repo.use_invite(code):
            await _activate(ctx, user.id, user.username)
            return await message.answer("✅ Инвайт принят, вы подписаны.\n" + MENU_TEXT, reply_markup=kb.sub_menu_kb())
        return await message.answer("🎟 Подписка по приглашениям. Пришлите ссылку-инвайт от админа "
                                    "или <code>/start КОД</code>.")
    # approve
    if existing and existing.role == "pending":
        return await message.answer("⏳ Заявка уже отправлена, ждите одобрения.")
    await ctx.repo.upsert_user(user.id, user.username, role="pending", active=False)
    name = f"@{esc(user.username)}" if user.username else esc(user.full_name)
    await ctx.delivery.notify_admins(f"🙋 Заявка на подписку: {name} (<code>{user.id}</code>)",
                                     kb.approve_user_kb(user.id))
    await message.answer("📨 Заявка отправлена админам. Вы получите сообщение после одобрения.")


async def _subscriber(cb: CallbackQuery, ctx: AppContext):
    u = await ctx.repo.get_user(cb.from_user.id) if cb.from_user else None
    if not u or u.banned or u.role != "subscriber":
        await cb.answer("Сначала /start", show_alert=True)
        return None
    return u


@router.callback_query(SCb.filter(F.a == "menu"))
async def cb_menu(cb: CallbackQuery, ctx: AppContext) -> None:
    if not await _subscriber(cb, ctx):
        return
    await cb.answer()
    await safe_edit(cb, MENU_TEXT, kb.sub_menu_kb())


async def _subs_view(ctx: AppContext, tg_id: int) -> tuple[str, object]:
    subs = await ctx.repo.get_subscriptions(tg_id)
    guilds = sorted(ctx.repo.enabled_guilds(), key=lambda g: g.name.lower())
    u = await ctx.repo.get_user(tg_id)
    pause = ""
    if u and u.paused_until and u.paused_until > time.time():
        pause = f"\n🔕 Пауза ещё {int((u.paused_until - time.time()) // 60)} мин"
    text = "📡 <b>Мои подписки</b>\nНажмите на сервер, чтобы выбрать категории." + pause
    if not guilds:
        text += "\n\nПока нет доступных серверов."
    return text, kb.sub_list_kb(guilds, set(subs))


@router.callback_query(SCb.filter(F.a == "subs"))
async def cb_subs(cb: CallbackQuery, ctx: AppContext) -> None:
    if not await _subscriber(cb, ctx):
        return
    await cb.answer()
    text, markup = await _subs_view(ctx, cb.from_user.id)
    await safe_edit(cb, text, markup)


async def _guild_view(ctx: AppContext, tg_id: int, guild_id: str) -> tuple[str, object]:
    g = ctx.repo.guilds.get(guild_id)
    sub = (await ctx.repo.get_subscriptions(tg_id)).get(guild_id)
    text = f"🖥 <b>{esc(g.name if g else guild_id)}</b>\n" + (
        "Категории: " + (", ".join(sorted(sub.categories)) or "нет") if sub else "Вы не подписаны.")
    return text, kb.sub_guild_kb(guild_id, sub is not None, sub.categories if sub else set(), bool(sub and sub.silent))


@router.callback_query(SCb.filter(F.a.in_({"g", "cat", "sil", "on", "off"})))
async def cb_guild(cb: CallbackQuery, callback_data: SCb, ctx: AppContext) -> None:
    if not await _subscriber(cb, ctx):
        return
    tg_id, gid = cb.from_user.id, callback_data.g
    g = ctx.repo.guilds.get(gid)
    if not g or not g.enabled:
        return await cb.answer("Сервер недоступен", show_alert=True)
    sub = (await ctx.repo.get_subscriptions(tg_id)).get(gid)
    a = callback_data.a
    if a == "on":
        await ctx.repo.set_subscription(tg_id, gid, DEFAULT_CATEGORIES, False)
    elif a == "off":
        await ctx.repo.delete_subscription(tg_id, gid)
    elif a == "cat" and sub and callback_data.c in kb.CATEGORIES:
        cats = set(sub.categories) ^ {callback_data.c}
        await ctx.repo.set_subscription(tg_id, gid, cats, sub.silent)
    elif a == "sil" and sub:
        await ctx.repo.set_subscription(tg_id, gid, sub.categories, not sub.silent)
    await cb.answer()
    text, markup = await _guild_view(ctx, tg_id, gid)
    await safe_edit(cb, text, markup)


@router.callback_query(SCb.filter(F.a == "unsub"))
async def cb_unsub_from_notification(cb: CallbackQuery, callback_data: SCb, ctx: AppContext) -> None:
    if not await _subscriber(cb, ctx):
        return
    await ctx.repo.delete_subscription(cb.from_user.id, callback_data.g)
    g = ctx.repo.guilds.get(callback_data.g)
    await cb.answer(f"🔕 Вы отписались от {g.name if g else 'сервера'}. Вернуть: /start → Мои подписки", show_alert=True)


@router.callback_query(SCb.filter(F.a.in_({"pause", "unpause"})))
async def cb_pause(cb: CallbackQuery, callback_data: SCb, ctx: AppContext) -> None:
    if not await _subscriber(cb, ctx):
        return
    if callback_data.a == "unpause":
        await ctx.repo.update_user(cb.from_user.id, paused_until=None)
        await cb.answer("▶️ Пауза снята")
        return await safe_edit(cb, MENU_TEXT, kb.sub_menu_kb())
    if callback_data.n:
        await ctx.repo.update_user(cb.from_user.id, paused_until=int(time.time()) + callback_data.n * 3600)
        await cb.answer(f"🔕 Пауза на {callback_data.n} ч")
        return await safe_edit(cb, MENU_TEXT, kb.sub_menu_kb())
    await cb.answer()
    await safe_edit(cb, "🔕 На сколько поставить паузу?", kb.pause_kb())


@router.callback_query(SCb.filter(F.a == "unall"))
async def cb_unall(cb: CallbackQuery, ctx: AppContext) -> None:
    if not await _subscriber(cb, ctx):
        return
    await ctx.repo.delete_subscription(cb.from_user.id)
    await cb.answer("Готово")
    await safe_edit(cb, "❌ Вы отписались от всего. Подписаться снова: /start → Мои подписки", kb.sub_menu_kb())
