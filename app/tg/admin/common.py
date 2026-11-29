from __future__ import annotations

import logging
from typing import Any

from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

log = logging.getLogger(__name__)


class AdminInput(StatesGroup):
    domain = State()
    keyword = State()
    edit_event = State()
    broadcast = State()


async def safe_edit(cb: CallbackQuery, text: str, markup: Any = None) -> None:
    """Edit the message the button belongs to; fall back to a new message."""
    msg = cb.message
    try:
        if isinstance(msg, Message):
            await msg.edit_text(text, reply_markup=markup)
            return
    except TelegramBadRequest as e:
        if "not modified" in str(e).lower():
            return
        log.debug("edit failed (%s), sending new message", e)
    if cb.bot and cb.from_user:
        await cb.bot.send_message(cb.from_user.id, text, reply_markup=markup)
