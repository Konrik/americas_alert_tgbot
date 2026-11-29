"""CallbackData factories. Only IDs and short codes go into callback_data (64-byte limit)."""
from __future__ import annotations

from aiogram.filters.callback_data import CallbackData


class EvCb(CallbackData, prefix="ev"):
    """Buttons under notifications in admin DMs. a: tr|mu|bad|ok|no|ed"""
    a: str
    e: int


class GCb(CallbackData, prefix="g"):
    """Guild card actions. a: list|card|ch|auto|autoapply|au|dom|kw|bind|tog|mod|refresh|ign"""
    a: str
    g: str = ""
    p: int = 0


class ChCb(CallbackData, prefix="c"):
    """Channel actions. a: card|set|view"""
    a: str
    c: str
    m: str = ""


class ItemCb(CallbackData, prefix="it"):
    """List items. a: rau (remove author) | rdom | rkw | adom | akw | adomg (global domain) | rdomg"""
    a: str
    g: str = ""
    i: int = 0


class UCb(CallbackData, prefix="u"):
    """Users. a: list|ban|unban|appr|deny"""
    a: str
    t: int = 0
    p: int = 0


class BcCb(CallbackData, prefix="bc"):
    a: str  # send | cancel
    id: int


class SetCb(CallbackData, prefix="st"):
    a: str  # show | copy | sub | dig | merge


class SCb(CallbackData, prefix="s"):
    """Subscriber menu. a: menu|subs|g|cat|sil|on|off|pause|unpause|unall|unsub"""
    a: str
    g: str = ""
    c: str = ""
    n: int = 0


ADMIN_PREFIXES = ("ev", "g", "c", "it", "u", "bc", "st")
EDITOR_PREFIX = "ev"  # buttons under posts: also open to members of an editor-mode chat (/editors)
