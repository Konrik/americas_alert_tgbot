"""Builds the HTML text of a notification. Pure functions, no Telegram I/O.

The body is built once per event; only a small audience footer differs (admins see moderation status).
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field

from app.core.fastpath import domain_matches, domain_of
from app.db.repo import EventRow

TG_LIMIT = 4096
EXCERPT_LIMIT = 1000
EXPANDABLE_FROM = 400  # longer quotes are collapsed (tap to expand)
SEP = "━━━━━━━━━━━━"
CATEGORY_EMOJI = {
    "RELEASE": "⚡", "LAUNCHER": "🚀", "LEAK": "💧", "IMPORTANT": "❗",
    "RAW": "📋", "DIGEST": "📦", "BACKLOG": "📦",
}


def esc(text: str | None) -> str:
    return html.escape(text or "", quote=False)


def chunk_plain(text: str, size: int) -> list[str]:
    """Split plain (unescaped) text into <= size pieces, preferring newlines, then spaces."""
    text = text or ""
    out: list[str] = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        if cut < size // 2:
            cut = text.rfind(" ", 0, size)
        if cut < size // 2:
            cut = size
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        out.append(text)
    return out


def split_html_lines(lines: list[str], limit: int = TG_LIMIT) -> list[str]:
    """Join self-contained HTML lines into messages <= limit. A line never spans two messages,
    so tags (all inline, opened and closed on one line) stay balanced. Over-long lines are hard-split
    only as a last resort (they are produced from already-chunked plain text, so this is rare)."""
    parts: list[str] = []
    cur = ""
    for line in lines:
        while len(line) > limit:  # defensive; render() pre-chunks long raw text
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:limit])
            line = line[limit:]
        candidate = f"{cur}\n{line}" if cur else line
        if len(candidate) > limit:
            parts.append(cur)
            cur = line
        else:
            cur = candidate
    if cur.strip():
        parts.append(cur)
    return parts or [""]


def fmt_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


@dataclass
class RenderCtx:
    guild_name: str
    channel_name: str
    author_trusted: bool
    trusted_domains: set[str] = field(default_factory=set)
    hash_channel_names: dict[str, str] = field(default_factory=dict)  # channel_id -> name


def source_excerpt(source: dict[str, str], limit: int = EXCERPT_LIMIT) -> str:
    """Original message text(s) in message order, trimmed to `limit` chars."""
    keys = sorted(source, key=lambda k: int(k) if k.isdigit() else 0)
    text = "\n".join(t for t in ((source[k] or "").strip() for k in keys) if t)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def image_urls(ev: EventRow) -> set[str]:
    """Attachments that go to Telegram as photos: not listed as links, not counted as foreign domains."""
    return {i["url"] for i in ev.meta.get("images") or [] if i.get("url")}


def untrusted_links(ev: EventRow, trusted_domains: set[str]) -> list[str]:
    imgs = image_urls(ev)
    return [u for u in ev.links if u not in imgs and not domain_matches(domain_of(u), trusted_domains)]


def render_event(ev: EventRow, ctx: RenderCtx, audience: str) -> list[str]:
    meta = ev.meta
    cat = ev.category
    emoji = CATEGORY_EMOJI.get(cat, "🔔")
    lines: list[str] = [f"{emoji} <b>{esc(cat)}</b> · {esc(ctx.guild_name)} · #{esc(ctx.channel_name)}"]
    if meta.get("edited_links"):
        lines.append("🔄 <b>Ссылка добавлена правкой</b>")
    if ev.kind == "backlog":
        lines.append(f"📦 Пропущено сообщений: {meta.get('count', '?')}")
    if ev.kind == "digest":
        lines.append(f"📦 Дайджест: {meta.get('count', '?')} сообщ.")
    if ev.author_name and ev.kind not in ("digest", "backlog"):
        mark = "✅" if ctx.author_trusted else "❔ <i>непроверенный автор</i>"
        lines.append(f"👤 {esc(ev.author_name)} {mark}")
    lines.append(SEP)

    state = meta.get("summary_state")
    # The original message first, then the LLM's take on it.
    excerpt = source_excerpt(ev.source) if ev.kind in ("instant", "summary") and not meta.get("raw") else ""
    if excerpt:
        tag = "<blockquote expandable>" if len(excerpt) > EXPANDABLE_FROM else "<blockquote>"
        lines.append(f"{tag}{esc(excerpt)}</blockquote>")
    if ev.text:
        for i, para in enumerate(ev.text.split("\n")):
            if para.strip():
                lines.append(("📝 " if i == 0 else "") + esc(para))
    else:
        if state == "pending":
            lines.append("⏳ <i>сводка готовится…</i>")
        elif state == "unavailable":
            lines.append("⚠️ <i>без сводки (LLM недоступна)</i>")
        elif state == "none":
            lines.append("🤷 <i>не новость, по мнению LLM</i>")

    raw = meta.get("raw")
    if raw:
        for chunk in chunk_plain(raw, 3000):
            lines.append(esc(chunk))

    detail: list[str] = []
    bad = set(untrusted_links(ev, ctx.trusted_domains))
    imgs = image_urls(ev)
    img_names = {i.get("name") for i in meta.get("images") or []}
    for u in ev.links:
        if u in imgs:
            continue  # sent as a photo under the post
        warn = " ⚠️ <i>домен не в белом списке</i>" if u in bad else ""
        v = (meta.get("verify") or {}).get(u)
        vmark = {"ok": " ✅ SHA256 совпадает", "mismatch": " ❌ <b>SHA256 НЕ совпадает</b>"}.get(v or "", "")
        detail.append(f"🔗 {esc(u)}{warn}{vmark}")
    if meta.get("dup_links"):
        detail.append(f"♻️ <i>ещё {meta['dup_links']} ссыл. уже присылались</i>")
    for f in meta.get("files") or []:
        if f.get("name") in img_names:
            continue
        size = f" ({fmt_size(f['size'])})" if f.get("size") else ""
        detail.append(f"📎 {esc(f['name'])}{size}")
    if meta.get("versions"):
        detail.append("🏷 " + ", ".join(f"<code>{esc(v)}</code>" for v in meta["versions"]))
    for h in ev.hashes:
        fname = f" {esc(h['filename'])}" if h.get("filename") else ""
        src = ""
        if h.get("from_table"):
            ch = ctx.hash_channel_names.get(h.get("channel_id") or "")
            src = f" <i>(из #{esc(ch)})</i>" if ch else " <i>(из хэш-канала)</i>"
        detail.append(f"#️⃣{fname} {esc(h['algo'])}: <code>{esc(h['value'])}</code>{src}")
    if detail:
        lines.append("")
        lines.extend(detail)
    lines.append(SEP)

    if audience == "admin":
        lines.extend(_admin_footer(ev, ctx, bad))
    return split_html_lines(lines)


def _admin_footer(ev: EventRow, ctx: RenderCtx, bad_links: set[str]) -> list[str]:
    st = ev.status
    if st == "pending_moderation":
        reasons = []
        if not ctx.author_trusted:
            reasons.append("автор не в доверенных")
        if bad_links:
            reasons.append(f"домены вне белого списка: {', '.join(sorted({domain_of(u) for u in bad_links}))}")
        return [f"🛡 <b>На модерации</b>: {esc('; '.join(reasons) or 'ручная проверка')}"]
    if st == "rejected":
        return ["❌ <i>Отклонено</i>"]
    if st in ("approved", "sent") and ev.meta.get("moderated"):
        return ["✅ <i>Разослано после модерации</i>"]
    return []


def render_simple(title: str, body_lines: list[str]) -> list[str]:
    return split_html_lines([f"<b>{esc(title)}</b>", *body_lines])
