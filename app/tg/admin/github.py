"""/github: watch GitHub repositories for new releases (add, del, status, show)."""
from __future__ import annotations

import html
import logging
import time
from datetime import datetime

from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from app.context import AppContext
from app.core.github import MSK, GitHubError, fmt_age, fmt_dt, parse_spec, repo_url
from app.db.repo import GhRepoRow
from app.tg.render import esc

log = logging.getLogger(__name__)
router = Router(name="admin-github")

USAGE = """<b>Релизы GitHub и GTAHub</b>
<code>/github add &lt;ссылка или owner/repo&gt;</code> — следить. В группе релизы приходят в эту группу, в ЛС бота — админам
<code>/github del &lt;owner/repo или №&gt;</code> — перестать следить
<code>/github status</code> — проверить сейчас: последняя версия и дата каждого
<code>/github show &lt;owner/repo или №&gt;</code> — прислать сюда последний релиз"""


def _where(row: GhRepoRow, here: int) -> str:
    if not row.chat_id:
        return "ЛС админам"
    if row.chat_id == here:
        return "сюда" + (f" (тема {row.topic_id})" if row.topic_id else "")
    name = esc(row.chat_title or str(row.chat_id))
    return name + (f" (тема {row.topic_id})" if row.topic_id else "")


def _line(i: int, row: GhRepoRow, here: int) -> str:
    url = html.escape(repo_url(row.repo))
    out = [f'{i}. <a href="{url}">{esc(row.repo)}</a> → {_where(row, here)}']
    if row.last_tag:
        rel = f"🏷 <code>{esc(row.last_tag)}</code>"
        if row.last_name and row.last_name != row.last_tag:
            rel += f" {esc(row.last_name)}"
        if row.last_prerelease:
            rel += " 🧪"
        age = fmt_age(row.last_published)
        rel += f" · {fmt_dt(row.last_published)}" + (f" ({age})" if age else "")
        out.append("    " + rel)
    elif row.checked_at:
        out.append("    <i>релизов пока нет</i>")
    if row.last_error:
        out.append(f"    ⚠️ {esc(row.last_error)}")
    return "\n".join(out)


def _pick(rows: list[GhRepoRow], arg: str) -> GhRepoRow | None:
    arg = arg.strip()
    if arg.isdigit():
        n = int(arg)
        return rows[n - 1] if 1 <= n <= len(rows) else None
    name = parse_spec(arg)
    return next((r for r in rows if name and r.repo.lower() == name.lower()), None)


async def _rows(ctx: AppContext, here: int) -> list[GhRepoRow]:
    rows = await ctx.repo.gh_destinations()
    return [row for row in rows if here > 0 or row.chat_id == here]


async def _list_text(ctx: AppContext, here: int, *, checked: bool = False) -> str:
    gh = ctx.github
    assert gh is not None
    rows = await _rows(ctx, here)
    if not rows:
        return "🐙 Пока ни за одним репозиторием не слежу.\n\n" + USAGE
    head = f"🐙 <b>Релизы GitHub и GTAHub</b>: {len(rows)}, проверка раз в {gh.interval_sec // 60} мин"
    if checked:
        head += f"\n<i>проверено сейчас, {datetime.now(MSK).strftime('%H:%M')} МСК</i>"
    elif gh.last_run:
        head += f"\n<i>последняя проверка {int((time.time() - gh.last_run) // 60)} мин назад</i>"
    if not ctx.settings.github_token and gh.rate_remaining is not None and gh.rate_remaining < 15:
        head += f"\n⚠️ осталось запросов к GitHub API в этом часе: {gh.rate_remaining} (поможет GITHUB_TOKEN)"
    return head + "\n\n" + "\n".join(_line(i, r, here) for i, r in enumerate(rows, 1))


@router.message(Command("github", "gh"))
async def cmd_github(message: Message, command: CommandObject, ctx: AppContext) -> None:
    user = message.from_user
    if not user or message.sender_chat:
        return
    admin = user.id in ctx.settings.admin_ids
    if not admin:
        allowed = (message.chat.type in ("group", "supergroup")
                   and ctx.repo.get_kv(f"release_editor:{message.chat.id}:{user.id}") == "1")
        if not allowed:
            return
        if (command.args or "").split(maxsplit=1)[:1] not in (["add"], ["+"]):
            return await message.answer("Доступно только добавление через /github add в этой группе.")
    gh = ctx.github
    if gh is None:
        return await message.answer("GitHub-монитор не запущен.")
    parts = (command.args or "").split(maxsplit=1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    here = message.chat.id
    in_group = message.chat.type != "private"

    if sub in ("add", "+"):
        if not rest:
            return await message.answer("Пример: <code>/github add https://github.com/owner/repo</code>")
        topic = message.message_thread_id if message.is_topic_message else None
        out = []
        specs = list(dict.fromkeys(rest.split()))
        if len(specs) > 5 or len(rest) > 1000:
            return await message.answer("За раз можно добавить до пяти ссылок общим размером до 1000 символов.")
        for spec in specs:
            try:
                full, latest, existed = await gh.add(
                    spec, chat_id=here if in_group else None, topic_id=topic if in_group else None,
                    chat_title=message.chat.title if in_group else None,
                    user_id=message.from_user.id if message.from_user else None)
            except ValueError:
                out.append(f"❓ <code>{esc(spec)}</code>: не похоже на ссылку на репозиторий GitHub или GTAHub")
                continue
            except GitHubError as e:
                out.append(f"⚠️ <code>{esc(spec)}</code>: {esc(str(e))}")
                continue
            where = "сюда" if in_group else "админам в ЛС"
            line = (f"✅ {'Уже слежу за' if existed else 'Слежу за'} <b>{esc(full)}</b>. "
                    f"Новые релизы — {where}.")
            if latest:
                age = fmt_age(latest.get("published_at"))
                line += (f"\nСейчас последний: 🏷 <code>{esc(latest.get('tag_name') or '?')}</code> · "
                         f"{fmt_dt(latest.get('published_at'))}" + (f" ({age})" if age else "") +
                         ". Он уже вышел, его не присылаю: <code>/github show " + esc(full) + "</code> покажет.")
            else:
                line += "\nРелизов пока нет."
            out.append(line)
        return await message.answer("\n\n".join(out))

    rows = await _rows(ctx, here)
    if sub in ("del", "rm", "remove", "delete", "-"):
        row = _pick(rows, rest) if rest else None
        if not row:
            return await message.answer("Не нашёл такой репозиторий в списке.\n\n" + await _list_text(ctx, here))
        async with gh._lock(row.repo):
            await ctx.repo.gh_unsubscribe(row)
        log.info("GitHub: %s removed by %s", row.repo, message.from_user.id if message.from_user else None)
        return await message.answer(f"🗑 Больше не слежу за <b>{esc(row.repo)}</b>.")

    if sub in ("status", "check", "st"):
        if not rows:
            return await message.answer(await _list_text(ctx, here))
        posted = 0
        for name in dict.fromkeys(r.repo for r in rows):
            posted += len(await gh.check(name))
        text = await _list_text(ctx, here, checked=True)
        if posted:
            text += f"\n\n🆕 Нашлись новые релизы: {posted}, разослал."
        return await message.answer(text)

    if sub in ("show", "last"):
        row = _pick(rows, rest) if rest else (rows[0] if len(rows) == 1 else None)
        if not row:
            return await message.answer("Укажите репозиторий: <code>/github show 1</code>\n\n"
                                        + await _list_text(ctx, here))
        if gh.paused(row):
            return await message.answer("HTTP 451 · доступ ограничен, проверяю раз в сутки.")
        try:
            rel = await gh.latest(row.repo)
        except GitHubError as e:
            return await message.answer(f"⚠️ {esc(str(e))}")
        if not rel:
            return await message.answer(f"У <b>{esc(row.repo)}</b> релизов нет.")
        topic = message.message_thread_id if message.is_topic_message else None
        await gh.post(row, rel, to=[(here, topic)])
        return None

    await message.answer(await _list_text(ctx, here) + ("" if not rows else "\n\n" + USAGE))
