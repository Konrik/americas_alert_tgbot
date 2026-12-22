"""Admin: /start /help /status /usage /users /invite /broadcast /settings."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.context import AppContext
from app.db.repo import DEFAULT_CATEGORIES
from app.llm.client import is_peak
from app.tg import keyboards as kb
from app.tg.admin.common import AdminInput, safe_edit
from app.tg.callbacks import BcCb, SetCb, UCb
from app.tg.render import esc

router = Router(name="admin-system")

HELP = """<b>Админка Fluxer → Telegram</b>
/servers — серверы, каналы, режимы, авторы, домены, ключевые слова, модерация
/status — состояние WS, задержки, очереди
/usage — расход LLM за день/месяц
/users — подписчики, бан/разбан
/invite [N] — инвайт-код на N активаций (по умолчанию 1)
/broadcast &lt;текст&gt; — ручная рассылка всем подписчикам (с подтверждением)
/settings — копии админам, режим подписки, дайджест, окно склейки
/trust &lt;user_id&gt; [guild_id] — доверенный автор
/bind &lt;guild_id&gt; — (в группе/теме) слать сюда уведомления сервера; /unbind &lt;guild_id&gt;
/editors [off] — (в группе) все участники могут нажимать кнопки под новостями
/editors add или /editors remove — в ответ на сообщение дать или отозвать право добавлять ссылки в этой группе
/github — релизы GitHub и GTAHub: add &lt;ссылка&gt;, del &lt;репо|№&gt;, status, show &lt;репо|№&gt;
/cancel — отменить ввод"""


def _dur(sec: float | None) -> str:
    if sec is None:
        return "—"
    sec = int(sec)
    if sec < 60:
        return f"{sec} с"
    if sec < 3600:
        return f"{sec // 60} мин {sec % 60} с"
    return f"{sec // 3600} ч {sec % 3600 // 60} мин"


@router.message(CommandStart())
async def cmd_start(message: Message, ctx: AppContext) -> None:
    n = len(ctx.repo.guilds)
    on = len(ctx.repo.enabled_guilds())
    await message.answer(f"👋 Вы админ. Серверов: {n}, включено: {on}.\n\n{HELP}",
                         reply_markup=kb.servers_kb(sorted(ctx.repo.guilds.values(), key=lambda g: g.name.lower())))


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HELP)


@router.message(Command("status"))
async def cmd_status(message: Message, ctx: AppContext) -> None:
    gw = ctx.gateway.status() if ctx.gateway else None
    lines = [f"📊 <b>Статус</b>", f"Аптайм: {_dur(time.time() - ctx.started_at)}"]
    if ctx.fluxer_user:
        lines.append(f"Fluxer: {esc(ctx.fluxer_user.get('username', '?'))} ({ctx.settings.fluxer_auth_mode})")
    if gw:
        state = "🟢 подключён" if gw["connected"] else f"🔴 нет связи {_dur(gw['down_for'])}"
        lines.append(f"WebSocket: {state}, seq {gw['seq']}, переподключений {gw['reconnects']}")
        lines.append(f"Heartbeat RTT: {f'{gw['latency'] * 1000:.0f} мс' if gw['latency'] else '—'}; "
                     f"последнее событие: {_dur(gw['since_last_dispatch'])} назад")
        if gw.get("fatal"):
            lines.append(f"⚠️ {esc(gw['fatal'])}")
    if ctx.health:
        lines.append(f"Polling-fallback: {'включён' if ctx.health.polling else 'нет'}")
    r = ctx.router
    lat = f"{r.last_latency:.2f} с" if r.last_latency is not None else "—"
    last = _dur(time.time() - r.last_message_at) + " назад" if r.last_message_at else "—"
    lines.append(f"Сообщений обработано: {r.processed}; задержка последнего (Fluxer→обработка): {lat}; "
                 f"последнее: {last}")
    pending_mod = await ctx.repo.count_events("pending_moderation")
    lines.append(f"Очереди: TG {ctx.queue.size}, LLM {ctx.worker.size}, склейка {len(r.merger)}, "
                 f"дайджест {await ctx.repo.digest_size()}, модерация {pending_mod}")
    lines.append(f"TG: отправлено {ctx.queue.sent_count}, ошибок {ctx.queue.failed_count}")
    llm = "🟢" if ctx.llm.available else ("🔴 " + esc(ctx.llm.last_error or "нет ключа"))
    lines.append(f"LLM ({esc(ctx.llm.model)}): {llm}")
    lines.append(f"Каналов под наблюдением: {len(ctx.repo.active_channels())} на {len(ctx.repo.enabled_guilds())} серверах")
    await message.answer("\n".join(lines))


@router.message(Command("usage"))
async def cmd_usage(message: Message, ctx: AppContext) -> None:
    now = datetime.now(timezone.utc)
    day = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    month = int(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    d = await ctx.repo.usage_since(day)
    m = await ctx.repo.usage_since(month)

    def fmt(u: dict) -> str:
        hit = (u["cached"] / u["prompt"] * 100) if u["prompt"] else 0
        return (f"{u['calls']} вызовов, вход {u['prompt']:,} ток. (кэш {hit:.0f}%), выход {u['completion']:,} ток., "
                f"<b>${u['cost']:.4f}</b>").replace(",", " ")

    await message.answer(f"💸 <b>LLM ({esc(ctx.llm.model)})</b>\nСегодня (UTC): {fmt(d)}\nМесяц: {fmt(m)}\n"
                         f"Сейчас {'пиковые часы (x2)' if is_peak() else 'непиковые часы'}")


# ------------------------------------------------------------------ users
async def _users_view(ctx: AppContext, page: int) -> tuple[str, object]:
    users, total = await ctx.repo.list_users(page * kb.PAGE, kb.PAGE)
    text = f"👥 <b>Подписчики</b>: {total}\n🟢 активен ⚪ отписан/заблокировал ⏳ ждёт одобрения ⛔ бан"
    return text, kb.users_kb(users, page, total)


@router.message(Command("users"))
async def cmd_users(message: Message, ctx: AppContext) -> None:
    text, markup = await _users_view(ctx, 0)
    await message.answer(text, reply_markup=markup)


@router.callback_query(UCb.filter(F.a.in_({"list", "ban", "unban"})))
async def cb_users(cb: CallbackQuery, callback_data: UCb, ctx: AppContext) -> None:
    if callback_data.a == "ban":
        await ctx.repo.update_user(callback_data.t, banned=True)
        await cb.answer("⛔ Забанен")
    elif callback_data.a == "unban":
        await ctx.repo.update_user(callback_data.t, banned=False)
        await cb.answer("✅ Разбанен")
    else:
        await cb.answer()
    text, markup = await _users_view(ctx, callback_data.p)
    await safe_edit(cb, text, markup)


@router.callback_query(UCb.filter(F.a.in_({"appr", "deny"})))
async def cb_approve_user(cb: CallbackQuery, callback_data: UCb, ctx: AppContext) -> None:
    u = await ctx.repo.get_user(callback_data.t)
    if not u or u.role != "pending":
        await cb.answer("Заявка уже обработана")
        return await safe_edit(cb, "Заявка уже обработана.")
    name = f"@{u.username}" if u.username else str(u.tg_id)
    if callback_data.a == "appr":
        await ctx.repo.update_user(u.tg_id, role="subscriber", active=True)
        for g in ctx.repo.enabled_guilds():
            await ctx.repo.set_subscription(u.tg_id, g.id, DEFAULT_CATEGORIES, False)
        await ctx.queue.send(u.tg_id, "✅ Заявка одобрена! Вы подписаны на все серверы. /start — настройки.",
                             markup=kb.sub_menu_kb())
        await cb.answer("Принят")
        await safe_edit(cb, f"✅ {esc(name)} принят.")
    else:
        await ctx.repo.update_user(u.tg_id, role="subscriber", active=False, banned=True)
        await ctx.queue.send(u.tg_id, "❌ Заявка отклонена.")
        await cb.answer("Отклонён")
        await safe_edit(cb, f"❌ {esc(name)} отклонён.")


@router.message(Command("invite"))
async def cmd_invite(message: Message, command: CommandObject, ctx: AppContext) -> None:
    try:
        uses = max(1, min(10000, int((command.args or "1").strip())))
    except ValueError:
        return await message.answer("Использование: <code>/invite [число активаций]</code>")
    code = await ctx.repo.create_invite(uses, message.from_user.id if message.from_user else 0)
    link = f"https://t.me/{ctx.bot_username}?start={code}" if ctx.bot_username else f"/start {code}"
    mode = ctx.repo.get_kv("subscribe_mode") or ctx.settings.subscribe_mode
    note = "" if mode == "invite" else f"\n<i>Сейчас SUBSCRIBE_MODE={mode}; коды работают только в режиме invite.</i>"
    await message.answer(f"🎟 Инвайт на {uses} актив.: <code>{code}</code>\n{link}{note}")


# ------------------------------------------------------------------ broadcast
@router.message(Command("broadcast"))
async def cmd_broadcast(message: Message, command: CommandObject, state: FSMContext, ctx: AppContext) -> None:
    if not command.args:
        await state.set_state(AdminInput.broadcast)
        return await message.answer("Пришлите текст рассылки (HTML разрешён). /cancel — отмена")
    await _confirm_broadcast(message, command.args, ctx)


@router.message(AdminInput.broadcast, F.text & ~F.text.startswith("/"))
async def on_broadcast_text(message: Message, state: FSMContext, ctx: AppContext) -> None:
    await state.clear()
    await _confirm_broadcast(message, message.html_text or message.text or "", ctx)


async def _confirm_broadcast(message: Message, text: str, ctx: AppContext) -> None:
    draft_id = message.message_id
    ctx.broadcast_drafts[draft_id] = text
    n = len(await ctx.repo.active_user_ids())
    await message.answer(f"📣 Разослать {n} подписчикам?\n━━━━━━━━━━━━\n{text}",
                         reply_markup=kb.broadcast_confirm_kb(draft_id))


@router.callback_query(BcCb.filter())
async def cb_broadcast(cb: CallbackQuery, callback_data: BcCb, ctx: AppContext) -> None:
    text = ctx.broadcast_drafts.pop(callback_data.id, None)
    if callback_data.a == "cancel" or text is None:
        await cb.answer("Отменено" if text is not None or callback_data.a == "cancel" else "Черновик устарел")
        return await safe_edit(cb, "❌ Рассылка отменена.")
    ids = await ctx.repo.active_user_ids()
    await cb.answer(f"Отправляю {len(ids)}…")
    await safe_edit(cb, f"📣 Рассылка запущена: {len(ids)} получателей.")
    results = await asyncio.gather(*(ctx.queue.send(uid, f"📣 {text}") for uid in ids))
    ok = sum(1 for r in results if r)
    if cb.from_user:
        await ctx.queue.send(cb.from_user.id, f"📣 Рассылка завершена: доставлено {ok} из {len(ids)}.")


# ------------------------------------------------------------------ runtime settings
CYCLES = {
    "copy": ("admin_copy", ["all", "moderation_only", "off"]),
    "sub": ("subscribe_mode", ["open", "invite", "approve"]),
    "dig": ("digest_interval_hours", ["1", "3", "6", "12", "24"]),
    "merge": ("merge_window_sec", ["30", "60", "90", "180", "300"]),
}


def _settings_values(ctx: AppContext) -> tuple[str, str, int, int]:
    s = ctx.settings
    return (ctx.repo.get_kv("admin_copy") or s.admin_copy,
            ctx.repo.get_kv("subscribe_mode") or s.subscribe_mode,
            int(ctx.repo.get_kv("digest_interval_hours") or s.digest_interval_hours),
            int(ctx.repo.get_kv("merge_window_sec") or s.merge_window_sec))


@router.message(Command("settings"))
async def cmd_settings(message: Message, ctx: AppContext) -> None:
    await message.answer("⚙️ <b>Настройки</b> (сохраняются в БД, перекрывают .env)",
                         reply_markup=kb.settings_kb(*_settings_values(ctx)))


@router.callback_query(SetCb.filter())
async def cb_settings(cb: CallbackQuery, callback_data: SetCb, ctx: AppContext) -> None:
    if callback_data.a in CYCLES:
        key, options = CYCLES[callback_data.a]
        cur = dict(zip(("admin_copy", "subscribe_mode", "digest_interval_hours", "merge_window_sec"),
                       map(str, _settings_values(ctx))))[key]
        nxt = options[(options.index(cur) + 1) % len(options)] if cur in options else options[0]
        await ctx.repo.set_kv(key, nxt)
        ctx.router.apply_runtime_settings()
        await cb.answer(f"{key} = {nxt}")
    else:
        await cb.answer()
    await safe_edit(cb, "⚙️ <b>Настройки</b> (сохраняются в БД, перекрывают .env)", kb.settings_kb(*_settings_values(ctx)))
