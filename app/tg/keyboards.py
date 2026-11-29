"""Inline keyboards. Notification keyboards are built per audience: admin buttons exist ONLY in `admin`."""
from __future__ import annotations

from aiogram.types import InlineKeyboardButton as Btn
from aiogram.types import InlineKeyboardMarkup as Kb

from app.db.repo import CHANNEL_MODES, ChannelRow, EventRow, GuildRow
from app.tg.callbacks import BcCb, ChCb, EvCb, GCb, ItemCb, SCb, SetCb, UCb

MODE_ICON = {"off": "🔴", "instant": "⚡", "summary": "📝", "raw": "📋", "digest": "📦"}
MODE_LABEL = {"off": "off", "instant": "instant", "summary": "summary", "raw": "raw", "digest": "digest"}
CATEGORIES = ("RELEASE", "LAUNCHER", "LEAK", "IMPORTANT")


def fluxer_link(web_base: str, ev: EventRow) -> str:
    return f"{web_base}/channels/{ev.guild_id}/{ev.channel_id}/{ev.message_id}"


def notification_kb(ev: EventRow, audience: str, web_base: str) -> Kb:
    open_btn = Btn(text="🔗 Открыть в Fluxer", url=fluxer_link(web_base, ev))
    if audience == "group":
        return Kb(inline_keyboard=[[open_btn]])
    if audience == "subscriber":
        return Kb(inline_keyboard=[[Btn(text="🔗 Открыть", url=fluxer_link(web_base, ev)),
                                    Btn(text="🔕 Отписаться от сервера", callback_data=SCb(a="unsub", g=ev.guild_id).pack())]])
    # admin
    rows = [[open_btn]]
    if ev.status == "pending_moderation":
        rows.append([Btn(text="✅ Разослать", callback_data=EvCb(a="ok", e=ev.id).pack()),
                     Btn(text="🚫 Отклонить", callback_data=EvCb(a="no", e=ev.id).pack())])
    row = []
    if ev.author_id:
        row.append(Btn(text="⭐ Доверять автору", callback_data=EvCb(a="tr", e=ev.id).pack()))
    row.append(Btn(text="🔇 Заглушить канал", callback_data=EvCb(a="mu", e=ev.id).pack()))
    rows.append(row)
    last = [Btn(text="❌ Мусор", callback_data=EvCb(a="bad", e=ev.id).pack())]
    if ev.status != "rejected":
        last.insert(0, Btn(text="✏️ Править", callback_data=EvCb(a="ed", e=ev.id).pack()))
    rows.append(last)
    return Kb(inline_keyboard=rows)


# ------------------------------------------------------------------ admin UI
def servers_kb(guilds: list[GuildRow]) -> Kb:
    rows = [[Btn(text=f"{'🟢' if g.enabled else '🔴'} {g.name or g.id}{'' if g.available else ' (нет доступа)'}",
                 callback_data=GCb(a="card", g=g.id).pack())] for g in guilds]
    rows.append([Btn(text="🔄 Обновить с Fluxer", callback_data=GCb(a="refresh").pack())])
    return Kb(inline_keyboard=rows)


def guild_card_kb(g: GuildRow) -> Kb:
    return Kb(inline_keyboard=[
        [Btn(text="📋 Каналы", callback_data=GCb(a="ch", g=g.id).pack()),
         Btn(text="🤖 Автоподбор", callback_data=GCb(a="auto", g=g.id).pack())],
        [Btn(text="👤 Доверенные авторы", callback_data=GCb(a="au", g=g.id).pack())],
        [Btn(text="🌐 Домены", callback_data=GCb(a="dom", g=g.id).pack()),
         Btn(text="🔑 Ключевые слова", callback_data=GCb(a="kw", g=g.id).pack())],
        [Btn(text="📍 Куда слать", callback_data=GCb(a="bind", g=g.id).pack()),
         Btn(text=f"🛡 Модерация: {g.moderation}", callback_data=GCb(a="mod", g=g.id).pack())],
        [Btn(text=("⏸ Выключить" if g.enabled else "▶️ Включить"), callback_data=GCb(a="tog", g=g.id).pack())],
        [Btn(text="⬅️ К серверам", callback_data=GCb(a="list").pack())],
    ])


PAGE = 20


def channels_kb(g: GuildRow, channels: list[ChannelRow], page: int) -> Kb:
    start = page * PAGE
    rows = [[Btn(text=f"{MODE_ICON.get(c.mode, '?')} #{c.name}", callback_data=ChCb(a="card", c=c.id).pack())]
            for c in channels[start:start + PAGE]]
    nav = []
    if page > 0:
        nav.append(Btn(text="◀️", callback_data=GCb(a="ch", g=g.id, p=page - 1).pack()))
    if start + PAGE < len(channels):
        nav.append(Btn(text="▶️", callback_data=GCb(a="ch", g=g.id, p=page + 1).pack()))
    if nav:
        rows.append(nav)
    rows.append([Btn(text="⬅️ К серверу", callback_data=GCb(a="card", g=g.id).pack())])
    return Kb(inline_keyboard=rows)


def mode_buttons(channel_id: str, current: str | None = None) -> list[list[Btn]]:
    row = [Btn(text=("• " if m == current else "") + f"{MODE_ICON[m]} {MODE_LABEL[m]}",
               callback_data=ChCb(a="set", c=channel_id, m=m).pack()) for m in CHANNEL_MODES]
    return [row[:3], row[3:]]


def channel_card_kb(ch: ChannelRow) -> Kb:
    rows = mode_buttons(ch.id, ch.mode)
    rows.append([Btn(text="👀 Просмотр", callback_data=ChCb(a="view", c=ch.id).pack())])
    rows.append([Btn(text="⬅️ К каналам", callback_data=GCb(a="ch", g=ch.guild_id).pack())])
    return Kb(inline_keyboard=rows)


def new_channel_kb(channel_id: str) -> Kb:
    return Kb(inline_keyboard=[[
        Btn(text="⚡ instant", callback_data=ChCb(a="set", c=channel_id, m="instant").pack()),
        Btn(text="📝 summary", callback_data=ChCb(a="set", c=channel_id, m="summary").pack()),
        Btn(text="🔴 off", callback_data=ChCb(a="set", c=channel_id, m="off").pack()),
    ]])


def new_guild_kb(guild_id: str) -> Kb:
    return Kb(inline_keyboard=[[
        Btn(text="⚙️ Настроить", callback_data=GCb(a="card", g=guild_id).pack()),
        Btn(text="🚫 Игнорировать", callback_data=GCb(a="ign", g=guild_id).pack()),
    ]])


def autopick_kb(guild_id: str) -> Kb:
    return Kb(inline_keyboard=[[
        Btn(text="✅ Применить", callback_data=GCb(a="autoapply", g=guild_id).pack()),
        Btn(text="✏️ Править вручную", callback_data=GCb(a="ch", g=guild_id).pack()),
    ]])


def list_kb(guild_id: str, items: list[str], remove_action: str, add_action: str | None,
            back: str = "card", extra: list[list[Btn]] | None = None) -> Kb:
    rows = [[Btn(text=f"❌ {it}"[:60], callback_data=ItemCb(a=remove_action, g=guild_id, i=i).pack())]
            for i, it in enumerate(items[:40])]
    if add_action:
        rows.append([Btn(text="➕ Добавить", callback_data=ItemCb(a=add_action, g=guild_id).pack())])
    if extra:
        rows.extend(extra)
    rows.append([Btn(text="⬅️ Назад", callback_data=GCb(a=back, g=guild_id).pack())])
    return Kb(inline_keyboard=rows)


def users_kb(users: list, page: int, total: int) -> Kb:
    rows = []
    for u in users:
        name = f"@{u.username}" if u.username else str(u.tg_id)
        state = "⛔" if u.banned else ("⏳" if u.role == "pending" else ("🟢" if u.active else "⚪"))
        action = "unban" if u.banned else "ban"
        rows.append([Btn(text=f"{state} {name}", callback_data=UCb(a="list", p=page).pack()),
                     Btn(text="✅ Разбанить" if u.banned else "⛔ Бан", callback_data=UCb(a=action, t=u.tg_id, p=page).pack())])
    nav = []
    if page > 0:
        nav.append(Btn(text="◀️", callback_data=UCb(a="list", p=page - 1).pack()))
    if (page + 1) * PAGE < total:
        nav.append(Btn(text="▶️", callback_data=UCb(a="list", p=page + 1).pack()))
    if nav:
        rows.append(nav)
    return Kb(inline_keyboard=rows)


def approve_user_kb(tg_id: int) -> Kb:
    return Kb(inline_keyboard=[[Btn(text="✅ Принять", callback_data=UCb(a="appr", t=tg_id).pack()),
                                Btn(text="❌ Отклонить", callback_data=UCb(a="deny", t=tg_id).pack())]])


def broadcast_confirm_kb(draft_id: int) -> Kb:
    return Kb(inline_keyboard=[[Btn(text="✅ Отправить всем", callback_data=BcCb(a="send", id=draft_id).pack()),
                                Btn(text="❌ Отмена", callback_data=BcCb(a="cancel", id=draft_id).pack())]])


def settings_kb(admin_copy: str, subscribe_mode: str, digest_h: int, merge_s: int) -> Kb:
    return Kb(inline_keyboard=[
        [Btn(text=f"📨 Копии админам: {admin_copy}", callback_data=SetCb(a="copy").pack())],
        [Btn(text=f"👥 Подписка: {subscribe_mode}", callback_data=SetCb(a="sub").pack())],
        [Btn(text=f"📦 Дайджест: каждые {digest_h} ч", callback_data=SetCb(a="dig").pack())],
        [Btn(text=f"🧩 Окно склейки: {merge_s} с", callback_data=SetCb(a="merge").pack())],
    ])


# ------------------------------------------------------------------ subscriber UI
def sub_menu_kb() -> Kb:
    return Kb(inline_keyboard=[
        [Btn(text="📡 Мои подписки", callback_data=SCb(a="subs").pack())],
        [Btn(text="🔕 Пауза", callback_data=SCb(a="pause").pack())],
        [Btn(text="❌ Отписаться от всего", callback_data=SCb(a="unall").pack())],
    ])


def sub_list_kb(guilds: list[GuildRow], subscribed: set[str]) -> Kb:
    rows = [[Btn(text=f"{'✅' if g.id in subscribed else '➖'} {g.name or g.id}", callback_data=SCb(a="g", g=g.id).pack())]
            for g in guilds]
    rows.append([Btn(text="⬅️ Меню", callback_data=SCb(a="menu").pack())])
    return Kb(inline_keyboard=rows)


def sub_guild_kb(guild_id: str, subscribed: bool, cats: set[str], silent: bool) -> Kb:
    rows = []
    if subscribed:
        rows.append([Btn(text=f"{'✅' if c in cats else '➖'} {c}", callback_data=SCb(a="cat", g=guild_id, c=c).pack())
                     for c in CATEGORIES[:2]])
        rows.append([Btn(text=f"{'✅' if c in cats else '➖'} {c}", callback_data=SCb(a="cat", g=guild_id, c=c).pack())
                     for c in CATEGORIES[2:]])
        rows.append([Btn(text=f"{'🔕 Тихо' if silent else '🔔 Со звуком'}", callback_data=SCb(a="sil", g=guild_id).pack())])
        rows.append([Btn(text="🚫 Отписаться", callback_data=SCb(a="off", g=guild_id).pack())])
    else:
        rows.append([Btn(text="✅ Подписаться", callback_data=SCb(a="on", g=guild_id).pack())])
    rows.append([Btn(text="⬅️ Подписки", callback_data=SCb(a="subs").pack())])
    return Kb(inline_keyboard=rows)


def pause_kb() -> Kb:
    return Kb(inline_keyboard=[
        [Btn(text=f"{h} ч", callback_data=SCb(a="pause", n=h).pack()) for h in (1, 4, 12, 24)],
        [Btn(text="▶️ Снять паузу", callback_data=SCb(a="unpause").pack())],
        [Btn(text="⬅️ Меню", callback_data=SCb(a="menu").pack())],
    ])
