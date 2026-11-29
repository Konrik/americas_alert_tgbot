"""Buttons under notifications: trust, mute, junk, edit, approve / reject.

Admins (ADMIN_IDS) can press them anywhere. In a chat switched to editor mode (/editors) every member
can press them too, but only for events that were posted into that chat.
"""
from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ForceReply, Message, User

from app.context import AppContext
from app.tg.admin.common import AdminInput
from app.tg.callbacks import EvCb
from app.tg.render import esc

log = logging.getLogger(__name__)
router = Router(name="admin-moderation")

EDITABLE = ("pending_moderation", "approved", "sent")


def who(user: User | None) -> str:
    if not user:
        return "кто-то"
    return f'<a href="tg://user?id={user.id}">{esc(user.full_name or str(user.id))}</a>'


@router.callback_query(EvCb.filter())
async def cb_event(cb: CallbackQuery, callback_data: EvCb, state: FSMContext, ctx: AppContext) -> None:
    ev = await ctx.repo.get_event(callback_data.e)
    if not ev:
        return await cb.answer("Событие не найдено", show_alert=True)
    chat = cb.message.chat if cb.message else None
    in_group = chat is not None and chat.type != "private"
    if not ctx.settings.is_admin(cb.from_user.id):
        # Editor-mode chat member: only events that were actually posted into this chat.
        if chat is None or not await ctx.repo.has_delivery(ev.id, chat.id):
            return await cb.answer("⛔ Это событие не из этого чата", show_alert=True)
    a = callback_data.a
    log.info("Кнопка %s: событие #%s, пользователь %s, чат %s", a, ev.id, cb.from_user.id, chat.id if chat else None)
    notice = ""
    if a == "tr":
        if not ev.author_id:
            return await cb.answer("У события нет автора")
        await ctx.repo.set_author_trust(ev.guild_id, ev.author_id, ev.author_name, True)
        await cb.answer(f"⭐ {ev.author_name} теперь доверенный")
        notice = f"⭐ {who(cb.from_user)} отметил автора <b>{esc(ev.author_name)}</b> как доверенного"
        await ctx.delivery.refresh(ev.id)
    elif a == "mu":
        ch = ctx.repo.channels.get(ev.channel_id)
        name = ch.name if ch else ev.channel_id
        await ctx.repo.set_channel_mode(ev.channel_id, "off")
        await cb.answer(f"🔇 #{name} заглушён (режим off)", show_alert=True)
        notice = f"🔇 {who(cb.from_user)} заглушил канал <b>#{esc(name)}</b>"
    elif a == "bad":
        await ctx.repo.add_feedback(ev.message_id, "bad")
        await cb.answer("❌ Учту: такое присылать не нужно")
    elif a == "ok":
        res = await ctx.delivery.approve(ev.id)
        done = bool(res and res.status in ("approved", "sent"))
        await cb.answer("✅ Разослано" if done else "Уже обработано")
        notice = f"✅ {who(cb.from_user)} разослал событие #{ev.id}" if done else ""
    elif a == "no":
        res = await ctx.delivery.reject(ev.id)
        done = bool(res and res.status == "rejected")
        await cb.answer("🚫 Отклонено" if done else "Уже обработано")
        notice = f"🚫 {who(cb.from_user)} отклонил событие #{ev.id}" if done else ""
    elif a == "ed":
        if ev.status not in EDITABLE:
            return await cb.answer("Это событие уже нельзя править", show_alert=True)
        await state.set_state(AdminInput.edit_event)
        await state.update_data(event_id=ev.id)
        await cb.answer()
        if cb.message:
            cur = esc(ev.text) if ev.text else "<i>(пусто)</i>"
            if in_group:
                # Privacy mode: in a group the bot only sees replies to its own messages.
                await cb.message.answer(
                    f"✏️ {who(cb.from_user)}, ответьте на это сообщение новым текстом для события #{ev.id}.\n"
                    f"Сейчас: {cur}\nСсылки и хэши останутся как есть. /cancel — отмена",
                    reply_markup=ForceReply(selective=True))
            else:
                await cb.message.answer(f"✏️ Пришлите новый текст сводки для события #{ev.id}.\nСейчас: {cur}\n"
                                        "Ссылки и хэши останутся как есть. /cancel — отмена")
    else:
        await cb.answer()
    if notice and in_group and cb.message:
        await cb.message.answer(notice)


@router.message(AdminInput.edit_event, F.text & ~F.text.startswith("/"))
async def on_edit_text(message: Message, state: FSMContext, ctx: AppContext) -> None:
    if message.chat.type != "private":
        reply = message.reply_to_message
        bot_id = message.bot.id if message.bot else None
        if not (reply and reply.from_user and reply.from_user.id == bot_id):
            return  # in a group only a reply to the bot's prompt is the new text
    data = await state.get_data()
    await state.clear()
    ev = await ctx.repo.get_event(int(data["event_id"]))
    if not ev:
        return await message.answer("Событие не найдено")
    if ev.status not in EDITABLE:
        return await message.answer("Это событие уже нельзя править")
    ev.text = (message.text or "").strip()[:2000]
    ev.meta["edited_by_admin"] = True
    ev.meta["edited_by"] = message.from_user.id if message.from_user else None
    ev.meta["summary_state"] = "done"
    await ctx.repo.save_event(ev)
    await ctx.delivery.refresh(ev.id)
    log.info("Правка: событие #%s, пользователь %s, чат %s", ev.id,
             message.from_user.id if message.from_user else None, message.chat.id)
    if ev.status == "pending_moderation":
        await message.answer(f"✏️ Текст события #{ev.id} обновлён. Нажмите ✅ Разослать под уведомлением.")
    else:
        await message.answer(f"✏️ {who(message.from_user)} обновил текст события #{ev.id} во всех копиях.")


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.")
