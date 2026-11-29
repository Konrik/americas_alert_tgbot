"""Buttons under notifications in admin DMs: trust, mute, junk, approve / edit / reject."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.context import AppContext
from app.tg.admin.common import AdminInput
from app.tg.callbacks import EvCb
from app.tg.render import esc

router = Router(name="admin-moderation")


@router.callback_query(EvCb.filter())
async def cb_event(cb: CallbackQuery, callback_data: EvCb, state: FSMContext, ctx: AppContext) -> None:
    ev = await ctx.repo.get_event(callback_data.e)
    if not ev:
        return await cb.answer("Событие не найдено", show_alert=True)
    a = callback_data.a
    if a == "tr":
        if not ev.author_id:
            return await cb.answer("У события нет автора")
        await ctx.repo.set_author_trust(ev.guild_id, ev.author_id, ev.author_name, True)
        await cb.answer(f"⭐ {ev.author_name} теперь доверенный")
        await ctx.delivery.refresh(ev.id)
    elif a == "mu":
        ch = ctx.repo.channels.get(ev.channel_id)
        await ctx.repo.set_channel_mode(ev.channel_id, "off")
        await cb.answer(f"🔇 #{ch.name if ch else ev.channel_id} заглушён (режим off)", show_alert=True)
    elif a == "bad":
        await ctx.repo.add_feedback(ev.message_id, "bad")
        await cb.answer("👎 Учту: такое присылать не нужно")
    elif a == "ok":
        res = await ctx.delivery.approve(ev.id)
        await cb.answer("✅ Разослано" if res and res.status in ("approved", "sent") else "Уже обработано")
    elif a == "no":
        res = await ctx.delivery.reject(ev.id)
        await cb.answer("❌ Отклонено" if res and res.status == "rejected" else "Уже обработано")
    elif a == "ed":
        if ev.status != "pending_moderation":
            return await cb.answer("Править можно только на модерации", show_alert=True)
        await state.set_state(AdminInput.edit_event)
        await state.update_data(event_id=ev.id)
        await cb.answer()
        if cb.message:
            cur = esc(ev.text) if ev.text else "<i>(пусто)</i>"
            await cb.message.answer(f"✏️ Пришлите новый текст сводки для события #{ev.id}.\nСейчас: {cur}\n"
                                    "Ссылки и хэши останутся как есть. /cancel — отмена")
    else:
        await cb.answer()


@router.message(AdminInput.edit_event, F.text & ~F.text.startswith("/"))
async def on_edit_text(message: Message, state: FSMContext, ctx: AppContext) -> None:
    data = await state.get_data()
    await state.clear()
    ev = await ctx.repo.get_event(int(data["event_id"]))
    if not ev:
        return await message.answer("Событие не найдено")
    ev.text = (message.text or "").strip()[:2000]
    ev.meta["edited_by_admin"] = True
    ev.meta["summary_state"] = "done"
    await ctx.repo.save_event(ev)
    await ctx.delivery.refresh(ev.id)
    await message.answer(f"✏️ Текст события #{ev.id} обновлён. Нажмите ✅ Разослать под уведомлением.")


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.")
