"""Admin access control.

* `AdminCallbackGuard` - outer middleware on EVERY callback query: admin-prefixed callback_data from a
  non-admin is rejected before any handler runs (even if an admin button leaked somewhere).
* `IsAdmin` - filter on the admin router (messages and callbacks).
* `AdminOnlyMiddleware` - inner middleware on the admin router: second check on every admin handler.
"""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.filters import Filter
from aiogram.types import CallbackQuery, Message, TelegramObject

from app.tg.callbacks import ADMIN_PREFIXES, EDITOR_PREFIX

log = logging.getLogger(__name__)


def _user_id(event: Any) -> int | None:
    user = getattr(event, "from_user", None)
    return getattr(user, "id", None)


def _chat_id(event: Any) -> int | None:
    chat = getattr(event, "chat", None) or getattr(getattr(event, "message", None), "chat", None)
    return getattr(chat, "id", None)


def in_editor_chat(event: Any, ctx: Any) -> bool:
    return ctx is not None and _chat_id(event) in ctx.repo.editor_chats()


class IsEditor(Filter):
    """Admins anywhere, or anyone inside a chat switched to editor mode (/editors)."""

    def __init__(self, admin_ids: list[int]) -> None:
        self.admin_ids = set(admin_ids)

    async def __call__(self, event: TelegramObject, ctx: Any = None) -> bool:
        return _user_id(event) in self.admin_ids or in_editor_chat(event, ctx)


class IsAdmin(Filter):
    def __init__(self, admin_ids: list[int]) -> None:
        self.admin_ids = set(admin_ids)

    async def __call__(self, event: TelegramObject) -> bool:
        return _user_id(event) in self.admin_ids


class AdminCallbackGuard(BaseMiddleware):
    def __init__(self, admin_ids: list[int]) -> None:
        self.admin_ids = set(admin_ids)

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        cb_data = getattr(event, "data", None) or ""
        prefix = cb_data.split(":", 1)[0]
        if prefix in ADMIN_PREFIXES and _user_id(event) not in self.admin_ids:
            if prefix == EDITOR_PREFIX and in_editor_chat(event, data.get("ctx")):
                return await handler(event, data)  # buttons under posts in an editor-mode group
            log.warning("rejected admin callback %r from non-admin %s", cb_data, _user_id(event))
            answer = getattr(event, "answer", None)
            if answer:
                await answer("⛔ Только для админов", show_alert=True)
            return None
        return await handler(event, data)


class AdminOnlyMiddleware(BaseMiddleware):
    def __init__(self, admin_ids: list[int]) -> None:
        self.admin_ids = set(admin_ids)

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        if _user_id(event) not in self.admin_ids:
            if isinstance(event, CallbackQuery):
                await event.answer("⛔ Только для админов", show_alert=True)
            elif isinstance(event, Message):
                log.info("ignored admin command from %s", _user_id(event))
            return None
        return await handler(event, data)
