"""/servers: guild cards, channel modes, preview, auto-pick, trusted authors, domains, keywords, binding."""
from __future__ import annotations

import logging
import re

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.context import AppContext
from app.db.repo import CHANNEL_MODES, MODERATION_MODES
from app.fluxer.models import Message as FxMessage
from app.llm.client import LLMUnavailable
from app.llm.prompts import AUTOPICK_SYSTEM, CHANNEL_REVIEW_SYSTEM, autopick_user, review_user
from app.tg import keyboards as kb
from app.tg.admin.common import AdminInput, safe_edit
from app.tg.callbacks import ChCb, GCb, ItemCb
from app.tg.render import esc

log = logging.getLogger(__name__)
router = Router(name="admin-servers")

DOMAIN_RE = re.compile(r"^(?:https?://)?([a-z0-9][a-z0-9.\-]*\.[a-z]{2,})(?:[/:].*)?$", re.I)


# ------------------------------------------------------------------ server list & card
def _servers_text(ctx: AppContext) -> str:
    if not ctx.repo.guilds:
        return ("Серверов пока нет. Добавьте бота на сервер (или зайдите туда пользовательским аккаунтом) — "
                "он появится здесь автоматически.")
    return "🖥 <b>Серверы аккаунта</b>\n🟢 — мониторинг включён, 🔴 — выключен"


def _sorted_guilds(ctx: AppContext):
    return sorted((g for g in ctx.repo.guilds.values() if not g.ignored or g.enabled), key=lambda g: g.name.lower())


@router.message(Command("servers"))
async def cmd_servers(message: Message, ctx: AppContext) -> None:
    await message.answer(_servers_text(ctx), reply_markup=kb.servers_kb(_sorted_guilds(ctx)))


@router.callback_query(GCb.filter(F.a == "list"))
async def cb_list(cb: CallbackQuery, ctx: AppContext) -> None:
    await cb.answer()
    await safe_edit(cb, _servers_text(ctx), kb.servers_kb(_sorted_guilds(ctx)))


@router.callback_query(GCb.filter(F.a == "refresh"))
async def cb_refresh(cb: CallbackQuery, ctx: AppContext) -> None:
    await cb.answer("Обновляю…")
    try:
        n = await ctx.sync_from_rest()
        note = f"Обновлено: {n} серверов."
    except Exception as e:  # noqa: BLE001
        note = f"Ошибка REST: {esc(str(e))}"
    await safe_edit(cb, f"{_servers_text(ctx)}\n\n<i>{note}</i>", kb.servers_kb(_sorted_guilds(ctx)))


def guild_card_text(ctx: AppContext, guild_id: str) -> str:
    g = ctx.repo.guilds[guild_id]
    chans = ctx.repo.guild_channels(guild_id)
    text_chans = [c for c in chans if c.type != 4]
    counts = {m: sum(1 for c in text_chans if c.mode == m) for m in CHANNEL_MODES}
    target = ctx.delivery.group_target(guild_id)
    where = (f"<code>{target[0]}</code>" + (f" / тема {target[1]}" if target[1] else "")) if target else "только ЛС"
    if g.tg_chat_id is None and target:
        where += " (по умолчанию)"
    return (f"{'🟢' if g.enabled else '🔴'} <b>{esc(g.name)}</b> <code>{g.id}</code>\n"
            f"{'' if g.available else '⚠️ нет доступа к серверу\n'}"
            f"Каналы: {len(text_chans)} — " + ", ".join(f"{kb.MODE_ICON[m]} {counts[m]}" for m in CHANNEL_MODES) +
            f"\nМодерация: <b>{g.moderation}</b>\nКуда слать: {where}\n"
            f"Доверенных авторов: {ctx.repo.trusted_count(guild_id)}, "
            f"доменов: {len(ctx.repo.domains_of(guild_id))}, ключевых слов: {len(ctx.repo.keywords_of(guild_id))}")


@router.callback_query(GCb.filter(F.a == "card"))
async def cb_card(cb: CallbackQuery, callback_data: GCb, ctx: AppContext) -> None:
    await cb.answer()
    if callback_data.g not in ctx.repo.guilds:
        return await safe_edit(cb, "Сервер не найден.")
    if ctx.repo.guilds[callback_data.g].ignored:
        await ctx.repo.update_guild(callback_data.g, ignored=False)
    await safe_edit(cb, guild_card_text(ctx, callback_data.g), kb.guild_card_kb(ctx.repo.guilds[callback_data.g]))


@router.callback_query(GCb.filter(F.a == "ign"))
async def cb_ignore(cb: CallbackQuery, callback_data: GCb, ctx: AppContext) -> None:
    await ctx.repo.update_guild(callback_data.g, ignored=True, enabled=False)
    await cb.answer("Сервер игнорируется")
    await safe_edit(cb, f"🚫 Сервер <code>{callback_data.g}</code> игнорируется. Вернуть: /servers")


@router.callback_query(GCb.filter(F.a == "tog"))
async def cb_toggle(cb: CallbackQuery, callback_data: GCb, ctx: AppContext) -> None:
    g = ctx.repo.guilds[callback_data.g]
    await ctx.repo.update_guild(g.id, enabled=not g.enabled)
    if not g.enabled:  # was disabled -> now enabled
        await ctx.on_guild_enabled(g.id)
    await cb.answer("Включено" if not g.enabled else "Выключено")
    await safe_edit(cb, guild_card_text(ctx, g.id), kb.guild_card_kb(ctx.repo.guilds[g.id]))


@router.callback_query(GCb.filter(F.a == "mod"))
async def cb_moderation(cb: CallbackQuery, callback_data: GCb, ctx: AppContext) -> None:
    g = ctx.repo.guilds[callback_data.g]
    nxt = MODERATION_MODES[(MODERATION_MODES.index(g.moderation) + 1) % len(MODERATION_MODES)]
    await ctx.repo.update_guild(g.id, moderation=nxt)
    hints = {"strict": "всё непроверенное — только через админа",
             "relaxed": "непроверенное сразу всем, с пометкой ⚠️", "off": "без модерации"}
    await cb.answer(f"Модерация: {nxt} — {hints[nxt]}", show_alert=True)
    await safe_edit(cb, guild_card_text(ctx, g.id), kb.guild_card_kb(ctx.repo.guilds[g.id]))


# ------------------------------------------------------------------ channels
@router.callback_query(GCb.filter(F.a == "ch"))
async def cb_channels(cb: CallbackQuery, callback_data: GCb, ctx: AppContext) -> None:
    await cb.answer()
    g = ctx.repo.guilds[callback_data.g]
    chans = [c for c in ctx.repo.guild_channels(g.id) if c.type != 4]
    legend = "  ".join(f"{kb.MODE_ICON[m]} {m}" for m in CHANNEL_MODES)
    await safe_edit(cb, f"📋 <b>Каналы {esc(g.name)}</b> ({len(chans)})\n{legend}",
                    kb.channels_kb(g, chans, callback_data.p))


def channel_card_text(ctx: AppContext, channel_id: str) -> str:
    ch = ctx.repo.channels[channel_id]
    g = ctx.repo.guilds.get(ch.guild_id)
    topic = f"\n<i>{esc(ch.topic[:300])}</i>" if ch.topic else ""
    help_ = ("\n\n⚡ instant — мгновенный пуш по триггерам + сводка\n📝 summary — только LLM-выжимка\n"
             "📋 raw — дословно (хэши)\n📦 digest — сводка раз в N часов\n🔴 off — игнор")
    return (f"#{esc(ch.name)} · {esc(g.name if g else '')}\nРежим: {kb.MODE_ICON[ch.mode]} <b>{ch.mode}</b>"
            f"{' (удалён)' if ch.deleted else ''}{topic}{help_}")


@router.callback_query(ChCb.filter(F.a == "card"))
async def cb_channel(cb: CallbackQuery, callback_data: ChCb, ctx: AppContext) -> None:
    await cb.answer()
    if callback_data.c not in ctx.repo.channels:
        return await safe_edit(cb, "Канал не найден.")
    await safe_edit(cb, channel_card_text(ctx, callback_data.c), kb.channel_card_kb(ctx.repo.channels[callback_data.c]))


@router.callback_query(ChCb.filter(F.a == "set"))
async def cb_set_mode(cb: CallbackQuery, callback_data: ChCb, ctx: AppContext) -> None:
    ch = ctx.repo.channels.get(callback_data.c)
    if not ch or callback_data.m not in CHANNEL_MODES:
        return await cb.answer("Канал не найден", show_alert=True)
    was_off = ch.mode == "off"
    await ctx.repo.set_channel_mode(ch.id, callback_data.m)
    if was_off and callback_data.m != "off":
        await ctx.activate_channels([ch.id])
    await cb.answer(f"#{ch.name}: {callback_data.m}")
    await safe_edit(cb, channel_card_text(ctx, ch.id), kb.channel_card_kb(ctx.repo.channels[ch.id]))


@router.callback_query(ChCb.filter(F.a == "view"))
async def cb_view(cb: CallbackQuery, callback_data: ChCb, ctx: AppContext) -> None:
    ch = ctx.repo.channels.get(callback_data.c)
    if not ch or not ctx.rest:
        return await cb.answer("Недоступно", show_alert=True)
    await cb.answer("Смотрю канал…")
    try:
        raw = await ctx.rest.get_messages(ch.id, limit=30)
    except Exception as e:  # noqa: BLE001
        return await safe_edit(cb, f"Не удалось прочитать #{esc(ch.name)}: {esc(str(e))}", kb.channel_card_kb(ch))
    msgs = [FxMessage.from_dict(m) for m in reversed(raw)]
    payload = [{"author": m.author.display, "text": m.full_text} for m in msgs]
    try:
        res = await ctx.llm.chat_json(CHANNEL_REVIEW_SYSTEM, review_user(ch.name, ch.topic, payload), purpose="review")
        mode = res.get("recommended_mode") if res.get("recommended_mode") in CHANNEL_MODES else "?"
        text = (f"👀 <b>#{esc(ch.name)}</b>\n{esc(str(res.get('about', '')))}\n\n"
                f"Релизы/билды: {'да' if res.get('has_releases') else 'нет'}, "
                f"сливы: {'да' if res.get('has_leaks') else 'нет'}\n"
                f"Рекомендую: <b>{mode}</b> — {esc(str(res.get('reason', '')))}")
    except LLMUnavailable:
        sample = "\n".join(f"• {esc(m.author.display)}: {esc(m.full_text[:120])}" for m in msgs[-5:])
        text = f"👀 <b>#{esc(ch.name)}</b> (LLM недоступна, последние сообщения):\n{sample or '(пусто)'}"
    await safe_edit(cb, text, kb.channel_card_kb(ch))


@router.callback_query(GCb.filter(F.a == "auto"))
async def cb_autopick(cb: CallbackQuery, callback_data: GCb, ctx: AppContext) -> None:
    g = ctx.repo.guilds[callback_data.g]
    await cb.answer("Спрашиваю LLM…")
    cats = {c.id: c.name for c in ctx.repo.guild_channels(g.id) if c.type == 4}
    chans = [c for c in ctx.repo.guild_channels(g.id) if c.type != 4]
    payload = [{"id": c.id, "name": c.name, "category": cats.get(c.parent_id or "", ""), "topic": (c.topic or "")[:150]}
               for c in chans]
    try:
        res = await ctx.llm.chat_json(AUTOPICK_SYSTEM, autopick_user(g.name, payload), purpose="autopick",
                                      max_tokens=min(4000, 60 * len(chans) + 200))
    except LLMUnavailable as e:
        return await safe_edit(cb, f"LLM недоступна: {esc(str(e))}", kb.guild_card_kb(g))
    known = {c.id for c in chans}
    proposal = {str(x.get("id")): x.get("mode") for x in res.get("channels") or []
                if str(x.get("id")) in known and x.get("mode") in CHANNEL_MODES}
    ctx.autopick[g.id] = proposal
    lines = [f"🤖 <b>Автоподбор для {esc(g.name)}</b>"]
    for c in chans:
        m = proposal.get(c.id, "off")
        if m != "off":
            lines.append(f"{kb.MODE_ICON[m]} #{esc(c.name)} → {m}")
    off = sum(1 for c in chans if proposal.get(c.id, "off") == "off")
    lines.append(f"🔴 остальные {off} → off")
    await safe_edit(cb, "\n".join(lines), kb.autopick_kb(g.id))


@router.callback_query(GCb.filter(F.a == "autoapply"))
async def cb_autoapply(cb: CallbackQuery, callback_data: GCb, ctx: AppContext) -> None:
    proposal = ctx.autopick.pop(callback_data.g, None)
    if not proposal:
        return await cb.answer("Предложение устарело, запустите автоподбор ещё раз", show_alert=True)
    activated = []
    for c in ctx.repo.guild_channels(callback_data.g):
        if c.type == 4:
            continue
        new = proposal.get(c.id, "off")
        if new != c.mode:
            if c.mode == "off":
                activated.append(c.id)
            await ctx.repo.set_channel_mode(c.id, new)
    await ctx.activate_channels(activated)
    await cb.answer("Применено")
    g = ctx.repo.guilds[callback_data.g]
    chans = [c for c in ctx.repo.guild_channels(g.id) if c.type != 4]
    await safe_edit(cb, f"✅ Режимы применены. Каналы {esc(g.name)}:", kb.channels_kb(g, chans, 0))


# ------------------------------------------------------------------ trusted authors
async def _authors_view(ctx: AppContext, guild_id: str) -> tuple[str, object]:
    authors = await ctx.repo.trusted_authors(guild_id)
    items = [f"{name or '?'} ({uid})" for uid, name in authors]
    text = (f"👤 <b>Доверенные авторы</b> ({len(items)})\nДобавить: кнопка ⭐ под уведомлением или "
            f"<code>/trust &lt;user_id&gt; {guild_id}</code>")
    return text, kb.list_kb(guild_id, items, "rau", None)


@router.callback_query(GCb.filter(F.a == "au"))
async def cb_authors(cb: CallbackQuery, callback_data: GCb, ctx: AppContext) -> None:
    await cb.answer()
    text, markup = await _authors_view(ctx, callback_data.g)
    await safe_edit(cb, text, markup)


@router.callback_query(ItemCb.filter(F.a == "rau"))
async def cb_remove_author(cb: CallbackQuery, callback_data: ItemCb, ctx: AppContext) -> None:
    authors = await ctx.repo.trusted_authors(callback_data.g)
    if 0 <= callback_data.i < len(authors):
        uid, name = authors[callback_data.i]
        await ctx.repo.set_author_trust(callback_data.g, uid, name, False)
        await cb.answer(f"{name or uid} больше не доверенный")
    else:
        await cb.answer("Список изменился")
    text, markup = await _authors_view(ctx, callback_data.g)
    await safe_edit(cb, text, markup)


@router.message(Command("trust"))
async def cmd_trust(message: Message, command: CommandObject, ctx: AppContext) -> None:
    args = (command.args or "").split()
    if not args:
        return await message.answer("Использование: <code>/trust &lt;user_id&gt; [guild_id]</code>")
    uid = args[0]
    gid = args[1] if len(args) > 1 else None
    if gid is None:
        enabled = ctx.repo.enabled_guilds()
        if len(enabled) != 1:
            return await message.answer("Укажите guild_id: " + ", ".join(f"<code>{g.id}</code> {esc(g.name)}"
                                                                          for g in ctx.repo.guilds.values()))
        gid = enabled[0].id
    if gid not in ctx.repo.guilds:
        return await message.answer("Неизвестный guild_id")
    await ctx.repo.set_author_trust(gid, uid, None, True)
    await message.answer(f"⭐ <code>{esc(uid)}</code> теперь доверенный автор на {esc(ctx.repo.guilds[gid].name)}")


# ------------------------------------------------------------------ domains
def _domains_view(ctx: AppContext, guild_id: str) -> tuple[str, object]:
    own = ctx.repo.domains_of(guild_id)
    glob = ctx.repo.domains_of("*")
    text = (f"🌐 <b>Белый список доменов</b>\nСервера: {len(own)}, глобальные (для всех серверов): {len(glob)}\n"
            "Ссылки на остальные домены помечаются ⚠️ и (при strict) идут через модерацию.")
    extra = [[kb.Btn(text=f"❌ 🌍 {d}"[:60], callback_data=ItemCb(a="rdomg", g=guild_id, i=i).pack())]
             for i, d in enumerate(glob[:30])]
    extra.append([kb.Btn(text="➕ Добавить глобально", callback_data=ItemCb(a="adomg", g=guild_id).pack())])
    return text, kb.list_kb(guild_id, own, "rdom", "adom", extra=extra)


@router.callback_query(GCb.filter(F.a == "dom"))
async def cb_domains(cb: CallbackQuery, callback_data: GCb, ctx: AppContext) -> None:
    await cb.answer()
    text, markup = _domains_view(ctx, callback_data.g)
    await safe_edit(cb, text, markup)


@router.callback_query(ItemCb.filter(F.a.in_({"rdom", "rdomg"})))
async def cb_remove_domain(cb: CallbackQuery, callback_data: ItemCb, ctx: AppContext) -> None:
    scope = "*" if callback_data.a == "rdomg" else callback_data.g
    items = ctx.repo.domains_of(scope)
    if 0 <= callback_data.i < len(items):
        await ctx.repo.remove_domain(scope, items[callback_data.i])
        await cb.answer(f"Удалён {items[callback_data.i]}")
    else:
        await cb.answer("Список изменился")
    text, markup = _domains_view(ctx, callback_data.g)
    await safe_edit(cb, text, markup)


@router.callback_query(ItemCb.filter(F.a.in_({"adom", "adomg"})))
async def cb_add_domain(cb: CallbackQuery, callback_data: ItemCb, state: FSMContext) -> None:
    await cb.answer()
    await state.set_state(AdminInput.domain)
    await state.update_data(guild_id=callback_data.g, scope="*" if callback_data.a == "adomg" else callback_data.g)
    if cb.message:
        await cb.message.answer("Пришлите домен(ы) через пробел или запятую, например: <code>github.com mega.nz</code>\n"
                                "/cancel — отмена")


@router.message(AdminInput.domain, F.text)
async def on_domain_input(message: Message, state: FSMContext, ctx: AppContext) -> None:
    data = await state.get_data()
    await state.clear()
    added = []
    for token in re.split(r"[\s,]+", message.text or ""):
        m = DOMAIN_RE.match(token.strip())
        if m:
            d = m.group(1).lower().removeprefix("www.")
            await ctx.repo.add_domain(data["scope"], d)
            added.append(d)
    text, markup = _domains_view(ctx, data["guild_id"])
    await message.answer((f"✅ Добавлено: {esc(', '.join(added))}\n\n" if added else "Не распознал домены.\n\n") + text,
                         reply_markup=markup)


# ------------------------------------------------------------------ keywords
def _keywords_view(ctx: AppContext, guild_id: str) -> tuple[str, object]:
    words = sorted(ctx.repo.keywords_of(guild_id))
    from app.core.fastpath import GLOBAL_KEYWORDS
    text = (f"🔑 <b>Ключевые слова сервера</b> ({len(words)})\nГлобальные (всегда): "
            f"<i>{esc(', '.join(GLOBAL_KEYWORDS))}</i>")
    return text, kb.list_kb(guild_id, words, "rkw", "akw")


@router.callback_query(GCb.filter(F.a == "kw"))
async def cb_keywords(cb: CallbackQuery, callback_data: GCb, ctx: AppContext) -> None:
    await cb.answer()
    text, markup = _keywords_view(ctx, callback_data.g)
    await safe_edit(cb, text, markup)


@router.callback_query(ItemCb.filter(F.a == "rkw"))
async def cb_remove_keyword(cb: CallbackQuery, callback_data: ItemCb, ctx: AppContext) -> None:
    words = sorted(ctx.repo.keywords_of(callback_data.g))
    if 0 <= callback_data.i < len(words):
        await ctx.repo.remove_keyword(callback_data.g, words[callback_data.i])
        await cb.answer("Удалено")
    else:
        await cb.answer("Список изменился")
    text, markup = _keywords_view(ctx, callback_data.g)
    await safe_edit(cb, text, markup)


@router.callback_query(ItemCb.filter(F.a == "akw"))
async def cb_add_keyword(cb: CallbackQuery, callback_data: ItemCb, state: FSMContext) -> None:
    await cb.answer()
    await state.set_state(AdminInput.keyword)
    await state.update_data(guild_id=callback_data.g)
    if cb.message:
        await cb.message.answer("Пришлите слова/фразы, по одной на строку (или через запятую). /cancel — отмена")


@router.message(AdminInput.keyword, F.text)
async def on_keyword_input(message: Message, state: FSMContext, ctx: AppContext) -> None:
    data = await state.get_data()
    await state.clear()
    words = [w.strip() for w in re.split(r"[\n,]+", message.text or "") if w.strip()]
    for w in words:
        await ctx.repo.add_keyword(data["guild_id"], w[:64])
    text, markup = _keywords_view(ctx, data["guild_id"])
    await message.answer(f"✅ Добавлено: {len(words)}\n\n{text}", reply_markup=markup)


# ------------------------------------------------------------------ binding
@router.callback_query(GCb.filter(F.a == "bind"))
async def cb_bind(cb: CallbackQuery, callback_data: GCb, ctx: AppContext) -> None:
    await cb.answer()
    g = ctx.repo.guilds[callback_data.g]
    cur = f"<code>{g.tg_chat_id}</code>" + (f" / тема {g.tg_topic_id}" if g.tg_topic_id else "") if g.tg_chat_id \
        else "не задан (используется TG_DEFAULT_CHAT_ID или только ЛС)"
    await safe_edit(cb, f"📍 <b>Куда слать {esc(g.name)}</b>\nСейчас: {cur}\n\n"
                        f"1. Добавьте бота в группу/канал (с правом писать).\n"
                        f"2. В нужной группе или теме форума отправьте:\n<code>/bind {g.id}</code>\n"
                        f"Отвязать: <code>/unbind {g.id}</code>", kb.guild_card_kb(g))


@router.message(Command("editors"))
async def cmd_editors(message: Message, command: CommandObject, ctx: AppContext) -> None:
    """/editors [on|off] in a group: every member may use the buttons under posts there."""
    if message.chat.type == "private":
        return await message.answer(
            "Отправьте <code>/editors</code> в группе, чтобы все её участники могли нажимать кнопки под новостями "
            "(править, мусор, доверять автору, заглушить канал). <code>/editors off</code> выключает.")
    args = (command.args or "").strip().lower().split()
    if args and args[0] in ("add", "remove"):
        reply = message.reply_to_message
        target = reply.from_user if reply and not reply.sender_chat else None
        uid = target.id if target and not target.is_bot else None
        if len(args) > 1:
            uid = int(args[1]) if len(args) == 2 and args[1].isascii() and args[1].isdigit() and len(args[1]) <= 16 else None
        if not uid or uid >= 2**52:
            return await message.answer("Ответьте на сообщение участника или укажите его числовой Telegram ID.")
        grant = args[0] == "add"
        await ctx.repo.set_kv(f"release_editor:{message.chat.id}:{uid}", "1" if grant else "0")
        action = "разрешено" if grant else "отключено"
        return await message.answer(f"Для <code>{uid}</code> добавление подписок через /github add "
                                    f"в этой группе {action}.")
    if args and args not in (["on"], ["off"], ["0"], ["no"], ["нет"], ["выкл"]):
        return await message.answer("Для ссылок ответьте участнику командой /editors add или /editors remove. "
                                    "Кнопки модерации для всей группы: /editors on или /editors off.")
    on = (command.args or "").strip().lower() not in ("off", "0", "no", "нет", "выкл")
    await ctx.repo.set_editor_chat(message.chat.id, on)
    title = esc(message.chat.title or str(message.chat.id))
    log.info("editor mode %s for chat %s by %s", "on" if on else "off", message.chat.id,
             message.from_user.id if message.from_user else None)
    if on:
        group_note = ("✍️ <b>Режим редакции включён.</b> Все участники могут нажимать кнопки под новостями: "
                      "✏️ править, ❌ мусор, ⭐ доверять автору, 🔇 заглушить канал. Кто что нажал, видно здесь.")
        admin_note = (f"✍️ {title}: режим редакции включён. Новости приходят сюда, если сервер привязан: "
                      f"<code>/bind &lt;guild_id&gt;</code> в этой группе.")
    else:
        group_note = "✍️ Режим редакции выключен: кнопки под новостями снова только у админов."
        admin_note = f"✍️ {title}: режим редакции выключен."
    await message.answer(group_note)
    if message.from_user:
        await ctx.queue.send(message.from_user.id, admin_note)
    try:
        await message.delete()
    except Exception:  # noqa: BLE001 - no delete permission: fine
        pass


@router.message(Command("bind", "unbind"))
async def cmd_bind(message: Message, command: CommandObject, ctx: AppContext) -> None:
    gid = (command.args or "").strip()
    is_unbind = command.command == "unbind"
    if gid not in ctx.repo.guilds:
        lst = "\n".join(f"<code>{g.id}</code> {esc(g.name)}" for g in ctx.repo.guilds.values())
        if message.from_user:
            await ctx.queue.send(message.from_user.id, f"Укажите guild_id: <code>/{command.command} &lt;id&gt;</code>\n{lst}")
        return
    g = ctx.repo.guilds[gid]
    if is_unbind:
        await ctx.repo.update_guild(gid, tg_chat_id=None, tg_topic_id=None)
        note = f"📍 {esc(g.name)}: привязка снята."
    else:
        if message.chat.type == "private":
            note = "Команду <code>/bind</code> нужно отправить в группе/теме, куда слать уведомления."
            await message.answer(note)
            return
        topic = message.message_thread_id if message.is_topic_message else None
        await ctx.repo.update_guild(gid, tg_chat_id=message.chat.id, tg_topic_id=topic)
        note = (f"📍 {esc(g.name)} → <b>{esc(message.chat.title or str(message.chat.id))}</b>"
                + (f" (тема {topic})" if topic else ""))
    # Service messages go to the admin's DM, never to the group.
    if message.from_user:
        await ctx.queue.send(message.from_user.id, note)
    if message.chat.type != "private":
        try:
            await message.delete()
        except Exception:  # noqa: BLE001 - no delete permission: fine
            pass
