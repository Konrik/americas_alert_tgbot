"""GitHub release monitor.

Repositories are added with `/github add <url>` (in a group: releases go to that group; in a DM: to admins).
Every GITHUB_POLL_MINUTES the watcher asks the GitHub API for the latest releases. A conditional request
(ETag) answers 304 when nothing changed. A new release is posted with the original release notes as a
quote, a short LLM summary below it, and the attached files.

On `add`, the releases that already exist are marked as seen, so only releases published later are posted.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp
from aiogram.types import InlineKeyboardButton as Btn
from aiogram.types import InlineKeyboardMarkup as Kb

from app.llm.client import LLMUnavailable
from app.llm.prompts import RELEASE_SYSTEM, release_user
from app.tg.render import EXPANDABLE_FROM, SEP, esc, fmt_size, split_html_lines

log = logging.getLogger(__name__)

API = "https://api.github.com"
HUB = "git.gtahub.st/"
HUB_API = "https://git.gtahub.st/api/v1"
PAUSED = "HTTP 451 · доступ ограничен, повтор через сутки"
_HUB_SPEC = re.compile(r"(?:https?://)?git\.gtahub\.st/([\w-]{1,100})/([\w.-]{1,150}?)(?:\.git)?(?:/releases)?/?(?:[?#].*)?", re.I | re.ASCII)


def repo_url(name: str) -> str:
    return "https://" + (name if name.startswith(HUB) else "github.com/" + name)

MSK = timezone(timedelta(hours=3))
QUOTE_LIMIT = 1500       # chars of the original release notes in the post
MAX_NEW_PER_CHECK = 5    # more new releases at once (long downtime): only the newest are posted
MAX_ASSETS = 10

_SPEC = re.compile(r"^(?:https?://)?(?:www\.)?(?:github\.com/)?([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)/"
                   r"([A-Za-z0-9._-]+?)(?:\.git)?(?:[/?#].*)?$")


class GitHubError(Exception):
    pass


class RestrictedRelease(GitHubError):
    pass


class RepoNotFound(GitHubError):
    pass


def parse_spec(spec: str) -> str | None:
    """`https://github.com/owner/repo/releases/`, `github.com/owner/repo`, `owner/repo` -> `owner/repo`."""
    hub = _HUB_SPEC.fullmatch((spec or "").strip().strip("<>"))
    if hub and hub[2] not in (".", ".."):
        return HUB + hub[1] + "/" + hub[2]
    m = _SPEC.match((spec or "").strip().strip("<>"))
    if not m or m.group(2) in (".", ".."):
        return None
    return f"{m.group(1)}/{m.group(2)}"


def published(releases: list[dict]) -> list[dict]:
    """Published releases (no drafts), newest first."""
    rels = [r for r in releases or [] if not r.get("draft") and r.get("published_at")]
    return sorted(rels, key=lambda r: r["published_at"], reverse=True)


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def fmt_dt(value: str | None) -> str:
    dt = parse_dt(value)
    return dt.astimezone(MSK).strftime("%d.%m.%Y %H:%M МСК") if dt else "—"


def fmt_age(value: str | None, now: float | None = None) -> str:
    dt = parse_dt(value)
    if not dt:
        return ""
    sec = int((now or time.time()) - dt.timestamp())
    if sec < 3600:
        return f"{max(sec // 60, 1)} мин назад"
    if sec < 86400:
        return f"{sec // 3600} ч назад"
    return f"{sec // 86400} дн назад"


def clean_markdown(md: str) -> str:
    """Release notes are markdown; Telegram gets plain text in a quote."""
    s = (md or "").replace("\r", "")
    s = re.sub(r"<!--.*?-->", "", s, flags=re.S)
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s)                     # images
    s = re.sub(r"<img\b[^>]*>", "", s, flags=re.I)
    s = re.sub(r"</?(?:details|summary|br|p|div|sub|sup)\b[^>]*>", "", s, flags=re.I)
    s = re.sub(r"\[([^\]]+)\]\((?:https?://|#)[^)]*\)", r"\1", s)   # [text](url) -> text
    s = re.sub(r"^[ \t]*#{1,6}[ \t]*", "", s, flags=re.M)           # headings
    s = re.sub(r"^[ \t]*[-*+][ \t]+", "• ", s, flags=re.M)          # bullets
    s = re.sub(r"(\*\*|__)(.+?)\1", r"\2", s)                       # bold
    s = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"\1", s)       # italic
    s = re.sub(r"`([^`\n]+)`", r"\1", s)                            # inline code
    s = re.sub(r"^```\w*$", "", s, flags=re.M)
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def render_release(full_name: str, rel: dict, summary: list[str], state: str) -> list[str]:
    tag = rel.get("tag_name") or "?"
    name = (rel.get("name") or "").strip()
    url = repo_url(full_name)
    lines = [f'🐙 <b>Новый релиз</b> · <a href="{html.escape(url)}">{esc(full_name)}</a>']
    head = f"🏷 <b>{esc(tag)}</b>"
    if name and name != tag:
        head += f" — {esc(name)}"
    if rel.get("prerelease"):
        head += " · 🧪 pre-release"
    lines.append(head)
    info = [f"📅 {fmt_dt(rel.get('published_at'))}"]
    login = (rel.get("author") or {}).get("login")
    if login:
        info.append(f"👤 {esc(login)}")
    lines.append(" · ".join(info))
    lines.append(SEP)

    body = clean_markdown(rel.get("body") or "")
    if body:
        excerpt = body if len(body) <= QUOTE_LIMIT else body[:QUOTE_LIMIT].rstrip() + "…"
        tag_open = "<blockquote expandable>" if len(excerpt) > EXPANDABLE_FROM else "<blockquote>"
        lines.append(f"{tag_open}{esc(excerpt)}</blockquote>")
    else:
        lines.append("<i>(описания у релиза нет)</i>")
    for i, item in enumerate(summary):
        lines.append(("📝 " if i == 0 else "• ") + esc(item))
    if not summary and body:
        if state == "unavailable":
            lines.append("⚠️ <i>без сводки (LLM недоступна)</i>")
        elif state == "none":
            lines.append("🤷 <i>LLM не нашла, что пересказать</i>")

    assets = rel.get("assets") or []
    if assets:
        lines.append("")
        for a in assets[:MAX_ASSETS]:
            url = a.get("browser_download_url") or ""
            label = esc(a.get("name") or "file")
            link = f'<a href="{html.escape(url)}">{label}</a>' if url.startswith("https://") else label
            size = f" ({fmt_size(a['size'])})" if a.get("size") else ""
            lines.append(f"📦 {link}{size}")
        if len(assets) > MAX_ASSETS:
            lines.append(f"📦 … и ещё {len(assets) - MAX_ASSETS}")
    lines.append(SEP)
    return split_html_lines(lines)


def release_kb(rel: dict) -> Kb | None:
    url = rel.get("html_url") or ""
    if not url.startswith("https://"):
        return None
    site = "GTAHub" if url.startswith("https://" + HUB) else "GitHub"
    return Kb(inline_keyboard=[[Btn(text=f"🔗 Открыть релиз на {site}", url=url)]])


class GitHubWatcher:
    def __init__(self, repo: Any, delivery: Any, llm: Any, settings: Any,
                 session: aiohttp.ClientSession | None = None,
                 hub_session: aiohttp.ClientSession | None = None) -> None:
        self.repo = repo
        self.delivery = delivery
        self.llm = llm
        self.settings = settings
        self.session = session
        self.hub_session = hub_session if hub_session is not None else session
        self._locks: dict[str, asyncio.Lock] = {}
        self._rate_reset = 0.0
        self.last_run: float | None = None
        self.rate_remaining: int | None = None

    @property
    def interval_sec(self) -> int:
        return max(int(self.settings.github_poll_minutes), 1) * 60

    def _lock(self, name: str) -> asyncio.Lock:
        return self._locks.setdefault(name.lower(), asyncio.Lock())

    # ------------------------------------------------------------------ GitHub API
    async def api_get(self, path: str, etag: str | None = None) -> tuple[int, Any, str | None]:
        """Returns (status, json, etag); status 304 = unchanged since `etag`."""
        if time.time() < self._rate_reset:
            reset = datetime.fromtimestamp(self._rate_reset, MSK).strftime("%H:%M")
            raise GitHubError(f"лимит запросов GitHub API, сброс в {reset} МСК")
        if self.session is None:
            raise GitHubError("нет HTTP-сессии")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "fluxer-tg-monitor"}
        if self.settings.github_token:
            headers["Authorization"] = f"Bearer {self.settings.github_token}"
        if etag:
            headers["If-None-Match"] = etag
        try:
            async with self.session.get(API + path, headers=headers, timeout=aiohttp.ClientTimeout(total=30)) as r:
                remaining = r.headers.get("X-RateLimit-Remaining")
                if remaining is not None and remaining.isdigit():
                    self.rate_remaining = int(remaining)
                if r.status == 304:
                    return 304, None, etag
                if r.status == 451:
                    raise RestrictedRelease(PAUSED)
                if r.status == 404:
                    raise RepoNotFound("репозиторий не найден (удалён, переименован или приватный)")
                if r.status in (403, 429) and (remaining == "0" or r.headers.get("Retry-After")):
                    reset = r.headers.get("X-RateLimit-Reset")
                    retry = r.headers.get("Retry-After")
                    self._rate_reset = (float(reset) if reset and reset.isdigit()
                                        else time.time() + (int(retry) if retry and retry.isdigit() else 600))
                    log.warning("GitHub rate limit hit, paused until %s", self._rate_reset)
                    raise GitHubError("лимит запросов GitHub API исчерпан (нужен GITHUB_TOKEN?)")
                if r.status != 200:
                    raise GitHubError(f"GitHub API: HTTP {r.status}")
                return 200, await r.json(), r.headers.get("ETag")
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise GitHubError(f"GitHub недоступен: {e.__class__.__name__}") from e

    async def hub_get(self, name: str, *, releases: bool = False, etag: str | None = None):
        # Only the allowlisted forge. Never forward GitHub credentials or follow redirects.
        if not name.startswith(HUB) or parse_spec(name) != name or self.hub_session is None:
            raise GitHubError("Некорректный адрес GTAHub")
        url = HUB_API + "/repos/" + name[len(HUB):]
        if releases:
            url += "/releases?limit=5"
        headers = {"Accept": "application/json", "User-Agent": "fluxer-tg-monitor"}
        if etag:
            headers["If-None-Match"] = etag
        try:
            async with self.hub_session.get(url, headers=headers, allow_redirects=False,
                                        timeout=aiohttp.ClientTimeout(total=25)) as r:
                if r.status == 304:
                    return 304, None, etag
                if r.status == 451:
                    raise RestrictedRelease(PAUSED)
                if r.status != 200:
                    raise GitHubError(f"GTAHub API: HTTP {r.status}")
                data = await r.json()
                if not isinstance(data, list if releases else dict):
                    raise GitHubError("Некорректный ответ GTAHub")
                return 200, data, r.headers.get("ETag")
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            raise GitHubError(f"GTAHub недоступен: {type(e).__name__}") from e

    async def resolve(self, spec: str) -> str:
        name = parse_spec(spec)
        if not name:
            raise ValueError(spec)
        if name.startswith(HUB):
            _, data, _ = await self.hub_get(name)
            canonical = HUB + str(data.get("full_name") or "")
            if canonical.lower() != name.lower():
                raise GitHubError("Проверьте адрес проекта GTAHub")
            return canonical
        _, data, _ = await self.api_get(f"/repos/{name}")
        return str(data.get("full_name") or name)

    async def releases(self, full_name: str, etag: str | None = None) -> tuple[int, list[dict], str | None]:
        if full_name.startswith(HUB):
            status, data, tag = await self.hub_get(full_name, releases=True, etag=etag)
            return status, data or [], tag
        status, data, new_etag = await self.api_get(f"/repos/{full_name}/releases?per_page=10", etag)
        return status, (data if isinstance(data, list) else []), new_etag

    # ------------------------------------------------------------------ state
    async def _store_latest(self, full_name: str, rels: list[dict], etag: str | None) -> None:
        latest = rels[0] if rels else None
        await self.repo.gh_update(
            full_name, etag=etag, checked_at=int(time.time()), last_error=None,
            last_tag=latest.get("tag_name") if latest else None,
            last_name=latest.get("name") if latest else None,
            last_published=latest.get("published_at") if latest else None,
            last_url=latest.get("html_url") if latest else None,
            last_prerelease=bool(latest.get("prerelease")) if latest else False)

    async def add(self, spec: str, *, chat_id: int | None, topic_id: int | None, chat_title: str | None,
                  user_id: int | None) -> tuple[str, dict | None, bool]:
        """Returns (full_name, latest release or None, was it already watched)."""
        full = await self.resolve(spec)
        async with self._lock(full):
            old = await self.repo.gh_get(full)
            existed = await self.repo.gh_subscribed(full, chat_id, topic_id)
            if old and self.paused(old):
                raise RestrictedRelease(PAUSED)
            _, rels, etag = await self.releases(full)
            rels = published(rels)
            await self.repo.gh_add(full, chat_id=chat_id, topic_id=topic_id, chat_title=chat_title, added_by=user_id)
            if not old:
                await self.repo.gh_mark_seen(full, [r["id"] for r in rels])
                await self._store_latest(full, rels, etag)
        log.info("GitHub: watching %s -> chat %s", full, chat_id)
        return full, (rels[0] if rels else None), existed

    @staticmethod
    def paused(row: Any) -> bool:
        return "HTTP 451" in (row.last_error or "") and time.time() - (row.checked_at or 0) < 86400

    async def check(self, full_name: str) -> list[dict]:
        """Ask GitHub once; post releases that were not seen before. Returns the posted releases."""
        async with self._lock(full_name):
            row = await self.repo.gh_get(full_name)
            if not row or self.paused(row):
                return []
            try:
                status, rels, etag = await self.releases(row.repo, row.etag)
            except RestrictedRelease:
                await self.repo.gh_update(row.repo, checked_at=int(time.time()), last_error=PAUSED)
                return []
            except GitHubError as e:
                await self.repo.gh_update(row.repo, checked_at=int(time.time()), last_error=str(e))
                log.warning("GitHub %s: %s", row.repo, e)
                return []
            if status == 304:
                await self.repo.gh_update(row.repo, checked_at=int(time.time()), last_error=None)
                return []
            rels = published(rels)
            seen = await self.repo.gh_seen(row.repo)
            new = [r for r in reversed(rels) if r["id"] not in seen]  # oldest first
            # Marked before posting: a Telegram failure must never make the same release come twice.
            await self.repo.gh_mark_seen(row.repo, [r["id"] for r in rels])
            await self._store_latest(row.repo, rels, etag)
        if len(new) > MAX_NEW_PER_CHECK:
            log.warning("GitHub %s: %d new releases, posting the newest %d", row.repo, len(new), MAX_NEW_PER_CHECK)
            new = new[-MAX_NEW_PER_CHECK:]
        for rel in new:
            try:
                await self.post(row, rel)
            except Exception:  # noqa: BLE001
                log.exception("GitHub %s: posting %s failed", row.repo, rel.get("tag_name"))
        return new

    async def check_all(self) -> int:
        posted = 0
        for row in await self.repo.gh_repos():
            try:
                posted += len(await self.check(row.repo))
            except Exception:  # noqa: BLE001
                log.exception("GitHub check %s failed", row.repo)
        self.last_run = time.time()
        return posted

    async def run(self) -> None:
        await asyncio.sleep(20)  # let Telegram and Fluxer start first
        while True:
            await self.check_all()
            await asyncio.sleep(self.interval_sec)

    # ------------------------------------------------------------------ posting
    async def summarize(self, full_name: str, rel: dict) -> tuple[list[str], str]:
        if not getattr(self.llm, "available", False):
            return [], "unavailable"
        try:
            data = await self.llm.chat_json(RELEASE_SYSTEM, release_user(full_name, rel), purpose="github",
                                            max_tokens=600)
        except LLMUnavailable:
            return [], "unavailable"
        items = data.get("summary") if isinstance(data, dict) else None
        if isinstance(items, str):
            items = [items]
        out = [str(x).strip() for x in items or [] if str(x).strip()][:8]
        return out, ("done" if out else "none")

    def targets(self, row: Any) -> list[tuple[int, int | None]]:
        out: list[tuple[int, int | None]] = []
        if row.chat_id:
            out.append((row.chat_id, row.topic_id))
        if not row.chat_id or self.delivery.admin_copy() == "all":
            out += [(a, None) for a in self.delivery.admin_ids if a != row.chat_id]
        return out

    async def post(self, row: Any, rel: dict, *, to: list[tuple[int, int | None]] | None = None) -> int:
        summary, state = await self.summarize(row.repo, rel)
        parts = render_release(row.repo, rel, summary, state)
        kb = release_kb(rel)
        queue = self.delivery.queue

        async def one(chat_id: int, topic_id: int | None) -> bool:
            first = await queue.send(chat_id, parts[0], topic_id=topic_id, markup=kb, silent=False)
            if first is None:
                return False
            for p in parts[1:]:
                await queue.send(chat_id, p, topic_id=topic_id, silent=True)
            return True

        if to is None:
            subscriptions = await self.repo.gh_destinations(row.repo)
            targets = list(dict.fromkeys(t for sub in subscriptions for t in self.targets(sub)))
        else:
            targets = to
        sent = sum(await asyncio.gather(*(one(c, t) for c, t in targets)))
        log.info("GitHub %s %s posted to %d chat(s), summary=%s", row.repo, rel.get("tag_name"), sent, state)
        return sent

    async def latest(self, full_name: str) -> dict | None:
        _, rels, _ = await self.releases(full_name)
        rels = published(rels)
        return rels[0] if rels else None
