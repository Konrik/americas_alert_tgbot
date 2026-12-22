"""All database access. Small config tables are cached in memory and refreshed on write."""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import aiosqlite

log = logging.getLogger(__name__)

SCHEMA_V1 = (Path(__file__).with_name("schema.sql")).read_text(encoding="utf-8")

# Each entry upgrades the DB from version i to i+1.
SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS gh_repos (                 -- GitHub repositories watched for releases
    repo            TEXT PRIMARY KEY COLLATE NOCASE,  -- owner/name as GitHub spells it
    chat_id         INTEGER,                          -- NULL = admins' DMs
    topic_id        INTEGER,
    chat_title      TEXT,
    added_by        INTEGER,
    added_at        INTEGER NOT NULL,
    etag            TEXT,
    checked_at      INTEGER,
    last_error      TEXT,
    last_tag        TEXT,
    last_name       TEXT,
    last_published  TEXT,
    last_url        TEXT,
    last_prerelease INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS gh_seen (
    repo       TEXT NOT NULL COLLATE NOCASE,
    release_id INTEGER NOT NULL,
    ts         INTEGER NOT NULL,
    PRIMARY KEY (repo, release_id)
);
"""

SCHEMA_V3 = """
CREATE TABLE IF NOT EXISTS gh_destinations (
    repo TEXT NOT NULL COLLATE NOCASE REFERENCES gh_repos(repo) ON DELETE CASCADE,
    chat_id INTEGER NOT NULL,
    topic_id INTEGER NOT NULL,
    chat_title TEXT,
    added_by INTEGER,
    PRIMARY KEY (repo, chat_id, topic_id)
);
INSERT OR IGNORE INTO gh_destinations SELECT repo, coalesce(chat_id,0), coalesce(topic_id,0),
    chat_title, added_by FROM gh_repos;
"""

MIGRATIONS: list[str] = [SCHEMA_V1, SCHEMA_V2, SCHEMA_V3]

DEFAULT_CATEGORIES = ("RELEASE", "LAUNCHER", "LEAK", "IMPORTANT")
CHANNEL_MODES = ("off", "instant", "summary", "raw", "digest")
MODERATION_MODES = ("strict", "relaxed", "off")


def now() -> int:
    return int(time.time())


@dataclass
class GuildRow:
    id: str
    name: str
    enabled: bool
    tg_chat_id: int | None
    tg_topic_id: int | None
    moderation: str
    created_at: int
    ignored: bool = False
    available: bool = True


@dataclass
class ChannelRow:
    id: str
    guild_id: str
    name: str
    mode: str
    last_message_id: str | None
    updated_at: int
    type: int = 0
    topic: str | None = None
    parent_id: str | None = None
    position: int = 0
    deleted: bool = False


@dataclass
class EventRow:
    id: int
    guild_id: str
    channel_id: str
    message_id: str
    category: str
    status: str
    text: str
    links: list[str]
    hashes: list[dict[str, Any]]
    ts: int
    author_id: str | None
    author_name: str | None
    kind: str
    source: dict[str, str]
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class UserRow:
    tg_id: int
    username: str | None
    role: str
    active: bool
    banned: bool
    paused_until: int | None
    joined_at: int


@dataclass
class SubscriptionRow:
    tg_id: int
    guild_id: str
    categories: set[str]
    silent: bool


@dataclass
class DeliveryRow:
    event_id: int
    chat_id: int
    topic_id: int | None
    tg_message_id: int
    audience: str
    ts: int


@dataclass
class SeenRow:
    message_id: str
    edited_at: str | None
    links_hash: str | None
    event_id: int | None
    links: list[str]
    channel_id: str | None


@dataclass
class GhRepoRow:
    repo: str
    chat_id: int | None
    topic_id: int | None
    chat_title: str | None
    added_by: int | None
    added_at: int
    etag: str | None
    checked_at: int | None
    last_error: str | None
    last_tag: str | None
    last_name: str | None
    last_published: str | None
    last_url: str | None
    last_prerelease: bool


GH_FIELDS = ("chat_id", "topic_id", "chat_title", "etag", "checked_at", "last_error", "last_tag", "last_name",
             "last_published", "last_url", "last_prerelease")


def _gh(r: aiosqlite.Row) -> GhRepoRow:
    d = dict(r)
    d["last_prerelease"] = bool(d["last_prerelease"])
    return GhRepoRow(**d)


def _event(r: aiosqlite.Row) -> EventRow:
    return EventRow(
        id=r["id"], guild_id=r["guild_id"], channel_id=r["channel_id"], message_id=r["message_id"],
        category=r["category"], status=r["status"], text=r["text"] or "",
        links=json.loads(r["links_json"] or "[]"), hashes=json.loads(r["hashes_json"] or "[]"),
        ts=r["ts"], author_id=r["author_id"], author_name=r["author_name"], kind=r["kind"],
        source=json.loads(r["source_json"] or "{}"), meta=json.loads(r["meta_json"] or "{}"),
    )


def _guild(r: aiosqlite.Row) -> GuildRow:
    return GuildRow(
        id=r["id"], name=r["name"], enabled=bool(r["enabled"]), tg_chat_id=r["tg_chat_id"],
        tg_topic_id=r["tg_topic_id"], moderation=r["moderation"], created_at=r["created_at"],
        ignored=bool(r["ignored"]), available=bool(r["available"]),
    )


def _channel(r: aiosqlite.Row) -> ChannelRow:
    return ChannelRow(
        id=r["id"], guild_id=r["guild_id"], name=r["name"], mode=r["mode"],
        last_message_id=r["last_message_id"], updated_at=r["updated_at"], type=r["type"],
        topic=r["topic"], parent_id=r["parent_id"], position=r["position"], deleted=bool(r["deleted"]),
    )


def _user(r: aiosqlite.Row) -> UserRow:
    return UserRow(
        tg_id=r["tg_id"], username=r["username"], role=r["role"], active=bool(r["active"]),
        banned=bool(r["banned"]), paused_until=r["paused_until"], joined_at=r["joined_at"],
    )


class Repo:
    def __init__(self, path: str) -> None:
        self.path = path
        self.db: aiosqlite.Connection | None = None
        # in-memory caches (config tables)
        self.guilds: dict[str, GuildRow] = {}
        self.channels: dict[str, ChannelRow] = {}
        self._trusted: set[tuple[str, str]] = set()        # (guild_id, user_id)
        self._domains: dict[str, set[str]] = {}            # guild_id|'*' -> trusted domains
        self._keywords: dict[str, set[str]] = {}
        self._kv: dict[str, str] = {}
        self._event_locks: dict[int, asyncio.Lock] = {}

    # ------------------------------------------------------------------ lifecycle
    async def connect(self) -> None:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = await aiosqlite.connect(self.path)
        self.db.row_factory = aiosqlite.Row
        await self.db.execute("PRAGMA journal_mode=WAL")
        await self.db.execute("PRAGMA synchronous=NORMAL")
        await self.db.execute("PRAGMA foreign_keys=OFF")
        await self._migrate()
        await self.reload_all()

    async def close(self) -> None:
        if self.db:
            await self.db.close()
            self.db = None

    async def _migrate(self) -> None:
        assert self.db
        cur = await self.db.execute("PRAGMA user_version")
        (version,) = await cur.fetchone()
        for i in range(version, len(MIGRATIONS)):
            log.info("Applying DB migration %d -> %d", i, i + 1)
            await self.db.executescript(MIGRATIONS[i])
            await self.db.execute(f"PRAGMA user_version = {i + 1}")
            await self.db.commit()

    async def _exec(self, sql: str, params: Iterable[Any] = ()) -> aiosqlite.Cursor:
        assert self.db
        cur = await self.db.execute(sql, tuple(params))
        await self.db.commit()
        return cur

    async def _all(self, sql: str, params: Iterable[Any] = ()) -> list[aiosqlite.Row]:
        assert self.db
        cur = await self.db.execute(sql, tuple(params))
        return list(await cur.fetchall())

    async def _one(self, sql: str, params: Iterable[Any] = ()) -> aiosqlite.Row | None:
        assert self.db
        cur = await self.db.execute(sql, tuple(params))
        return await cur.fetchone()

    # ------------------------------------------------------------------ cache
    async def reload_all(self) -> None:
        await self._reload_guilds()
        await self._reload_channels()
        await self._reload_authors()
        await self._reload_domains()
        await self._reload_keywords()
        self._kv = {r["key"]: r["value"] for r in await self._all("SELECT key, value FROM kv")}

    async def _reload_guilds(self) -> None:
        self.guilds = {r["id"]: _guild(r) for r in await self._all("SELECT * FROM guilds")}

    async def _reload_channels(self) -> None:
        self.channels = {r["id"]: _channel(r) for r in await self._all("SELECT * FROM channels")}

    async def _reload_authors(self) -> None:
        rows = await self._all("SELECT guild_id, user_id FROM authors WHERE trusted=1")
        self._trusted = {(r["guild_id"], r["user_id"]) for r in rows}

    async def _reload_domains(self) -> None:
        d: dict[str, set[str]] = {}
        for r in await self._all("SELECT guild_id, domain FROM domains WHERE trusted=1"):
            d.setdefault(r["guild_id"], set()).add(r["domain"])
        self._domains = d

    async def _reload_keywords(self) -> None:
        k: dict[str, set[str]] = {}
        for r in await self._all("SELECT guild_id, word FROM keywords"):
            k.setdefault(r["guild_id"], set()).add(r["word"])
        self._keywords = k

    # ------------------------------------------------------------------ kv / runtime settings
    def get_kv(self, key: str, default: str | None = None) -> str | None:
        return self._kv.get(key, default)

    async def set_kv(self, key: str, value: str) -> None:
        await self._exec("INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, value))
        self._kv[key] = value

    def editor_chats(self) -> set[int]:
        """Chats switched to editor mode (/editors): every member may use the buttons under posts."""
        raw = self.get_kv("editor_chats") or ""
        return {int(x) for x in raw.split(",") if x.strip().lstrip("-").isdigit()}

    async def set_editor_chat(self, chat_id: int, on: bool) -> None:
        chats = self.editor_chats()
        if on:
            chats.add(chat_id)
        else:
            chats.discard(chat_id)
        await self.set_kv("editor_chats", ",".join(str(c) for c in sorted(chats)))

    # ------------------------------------------------------------------ GitHub releases
    async def gh_repos(self) -> list[GhRepoRow]:
        return [_gh(r) for r in await self._all("SELECT * FROM gh_repos ORDER BY added_at, repo")]

    async def gh_get(self, name: str) -> GhRepoRow | None:
        r = await self._one("SELECT * FROM gh_repos WHERE repo=?", (name,))
        return _gh(r) if r else None

    async def gh_subscribed(self, name: str, chat_id: int | None, topic_id: int | None) -> bool:
        return bool(await self._one("SELECT 1 FROM gh_destinations WHERE repo=? AND chat_id=? AND topic_id=?",
                                    (name, chat_id or 0, topic_id or 0)))

    async def gh_destinations(self, name: str | None = None) -> list[GhRepoRow]:
        sql = """SELECT r.repo, nullif(d.chat_id,0) AS chat_id, nullif(d.topic_id,0) AS topic_id,
                 d.chat_title, d.added_by, r.added_at, r.etag, r.checked_at, r.last_error, r.last_tag,
                 r.last_name, r.last_published, r.last_url, r.last_prerelease
                 FROM gh_repos r JOIN gh_destinations d ON d.repo=r.repo"""
        if name:
            sql += " WHERE r.repo=?"
        sql += " ORDER BY r.added_at,r.repo,d.chat_id,d.topic_id"
        return [_gh(r) for r in await self._all(sql, (name,) if name else ())]

    async def gh_unsubscribe(self, row: GhRepoRow) -> None:
        await self._exec("DELETE FROM gh_destinations WHERE repo=? AND chat_id=? AND topic_id=?",
                         (row.repo, row.chat_id or 0, row.topic_id or 0))
        if not await self.gh_destinations(row.repo):
            await self.gh_delete(row.repo)

    async def gh_add(self, name: str, *, chat_id: int | None, topic_id: int | None, chat_title: str | None,
                     added_by: int | None) -> None:
        await self._exec(
            "INSERT INTO gh_repos(repo, chat_id, topic_id, chat_title, added_by, added_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(repo) DO NOTHING", (name, chat_id, topic_id, chat_title, added_by, now()))
        await self._exec("INSERT OR IGNORE INTO gh_destinations VALUES(?,?,?,?,?)",
                         (name, chat_id or 0, topic_id or 0, chat_title, added_by))

    async def gh_update(self, name: str, **fields: Any) -> None:
        bad = set(fields) - set(GH_FIELDS)
        assert not bad, bad
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = [int(v) if isinstance(v, bool) else v for v in fields.values()]
        await self._exec(f"UPDATE gh_repos SET {cols} WHERE repo=?", (*vals, name))

    async def gh_delete(self, name: str) -> bool:
        await self._exec("DELETE FROM gh_destinations WHERE repo=?", (name,))
        cur = await self._exec("DELETE FROM gh_repos WHERE repo=?", (name,))
        await self._exec("DELETE FROM gh_seen WHERE repo=?", (name,))
        return cur.rowcount > 0

    async def gh_seen(self, name: str) -> set[int]:
        return {r["release_id"] for r in await self._all("SELECT release_id FROM gh_seen WHERE repo=?", (name,))}

    async def gh_mark_seen(self, name: str, release_ids: Iterable[int]) -> None:
        assert self.db
        ts = now()
        await self.db.executemany("INSERT OR IGNORE INTO gh_seen(repo, release_id, ts) VALUES(?,?,?)",
                                  [(name, int(i), ts) for i in release_ids])
        await self.db.commit()

    # ------------------------------------------------------------------ guilds
    async def upsert_guild(self, guild_id: str, name: str) -> tuple[GuildRow, bool]:
        """Returns (row, is_new)."""
        existing = self.guilds.get(guild_id)
        if existing:
            if (name and existing.name != name) or not existing.available:
                await self._exec("UPDATE guilds SET name=?, available=1 WHERE id=?", (name or existing.name, guild_id))
                await self._reload_guilds()
            return self.guilds[guild_id], False
        await self._exec("INSERT INTO guilds(id, name, created_at) VALUES(?, ?, ?)", (guild_id, name, now()))
        await self._reload_guilds()
        return self.guilds[guild_id], True

    async def update_guild(self, guild_id: str, **fields: Any) -> None:
        allowed = {"name", "enabled", "tg_chat_id", "tg_topic_id", "moderation", "ignored", "available"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"unknown guild fields {bad}")
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        vals = [int(v) if isinstance(v, bool) else v for v in fields.values()]
        await self._exec(f"UPDATE guilds SET {sets} WHERE id=?", (*vals, guild_id))
        await self._reload_guilds()

    def enabled_guilds(self) -> list[GuildRow]:
        return [g for g in self.guilds.values() if g.enabled]

    # ------------------------------------------------------------------ channels
    async def upsert_channel(self, channel_id: str, guild_id: str, name: str, *, type_: int = 0,
                             topic: str | None = None, parent_id: str | None = None, position: int = 0,
                             last_message_id: str | None = None) -> tuple[ChannelRow, bool]:
        existing = self.channels.get(channel_id)
        if existing:
            await self._exec(
                "UPDATE channels SET name=?, type=?, topic=?, parent_id=?, position=?, deleted=0, updated_at=? WHERE id=?",
                (name, type_, topic, parent_id, position, now(), channel_id))
            await self._reload_channels()
            return self.channels[channel_id], False
        # A newly discovered channel starts at its current last_message_id so we never
        # "backfill" history that existed before we started watching.
        await self._exec(
            "INSERT INTO channels(id, guild_id, name, mode, last_message_id, updated_at, type, topic, parent_id, position)"
            " VALUES(?, ?, ?, 'off', ?, ?, ?, ?, ?, ?)",
            (channel_id, guild_id, name, last_message_id, now(), type_, topic, parent_id, position))
        await self._reload_channels()
        return self.channels[channel_id], True

    async def set_channel_mode(self, channel_id: str, mode: str) -> None:
        if mode not in CHANNEL_MODES:
            raise ValueError(mode)
        await self._exec("UPDATE channels SET mode=?, updated_at=? WHERE id=?", (mode, now(), channel_id))
        await self._reload_channels()

    async def mark_channel_deleted(self, channel_id: str) -> None:
        await self._exec("UPDATE channels SET deleted=1, mode='off', updated_at=? WHERE id=?", (now(), channel_id))
        await self._reload_channels()

    async def set_last_message_id(self, channel_id: str, message_id: str) -> None:
        ch = self.channels.get(channel_id)
        if ch is None:
            return
        if ch.last_message_id and int(ch.last_message_id) >= int(message_id):
            return
        await self._exec("UPDATE channels SET last_message_id=? WHERE id=?", (message_id, channel_id))
        ch.last_message_id = message_id

    async def clear_last_message_id(self, channel_id: str) -> None:
        await self._exec("UPDATE channels SET last_message_id=NULL WHERE id=?", (channel_id,))
        if ch := self.channels.get(channel_id):
            ch.last_message_id = None

    def guild_channels(self, guild_id: str, *, include_deleted: bool = False) -> list[ChannelRow]:
        chans = [c for c in self.channels.values() if c.guild_id == guild_id and (include_deleted or not c.deleted)]
        return sorted(chans, key=lambda c: (c.position, c.name))

    def active_channels(self) -> list[ChannelRow]:
        """Channels whose mode != off in enabled guilds."""
        return [c for c in self.channels.values()
                if c.mode != "off" and not c.deleted and (g := self.guilds.get(c.guild_id)) and g.enabled]

    def channel_mode(self, channel_id: str) -> str:
        ch = self.channels.get(channel_id)
        if not ch or ch.deleted:
            return "off"
        g = self.guilds.get(ch.guild_id)
        if not g or not g.enabled:
            return "off"
        return ch.mode

    # ------------------------------------------------------------------ authors / domains / keywords
    def is_trusted(self, guild_id: str, user_id: str | None) -> bool:
        return bool(user_id) and (guild_id, user_id) in self._trusted

    async def set_author_trust(self, guild_id: str, user_id: str, name: str | None, trusted: bool) -> None:
        await self._exec(
            "INSERT INTO authors(user_id, guild_id, name, trusted) VALUES(?, ?, ?, ?)"
            " ON CONFLICT(user_id, guild_id) DO UPDATE SET trusted=excluded.trusted,"
            " name=COALESCE(excluded.name, authors.name)",
            (user_id, guild_id, name, int(trusted)))
        await self._reload_authors()

    def trusted_count(self, guild_id: str) -> int:
        return sum(1 for g, _ in self._trusted if g == guild_id)

    async def trusted_authors(self, guild_id: str) -> list[tuple[str, str | None]]:
        rows = await self._all("SELECT user_id, name FROM authors WHERE guild_id=? AND trusted=1 ORDER BY name",
                               (guild_id,))
        return [(r["user_id"], r["name"]) for r in rows]

    def trusted_domains(self, guild_id: str) -> set[str]:
        return self._domains.get(guild_id, set()) | self._domains.get("*", set())

    def domains_of(self, guild_id: str) -> list[str]:
        return sorted(self._domains.get(guild_id, set()))

    async def add_domain(self, guild_id: str, domain: str) -> None:
        await self._exec("INSERT OR REPLACE INTO domains(guild_id, domain, trusted) VALUES(?, ?, 1)",
                         (guild_id, domain.lower()))
        await self._reload_domains()

    async def remove_domain(self, guild_id: str, domain: str) -> None:
        await self._exec("DELETE FROM domains WHERE guild_id=? AND domain=?", (guild_id, domain))
        await self._reload_domains()

    def keywords_of(self, guild_id: str) -> set[str]:
        return set(self._keywords.get(guild_id, set()))

    async def add_keyword(self, guild_id: str, word: str) -> None:
        await self._exec("INSERT OR IGNORE INTO keywords(guild_id, word) VALUES(?, ?)", (guild_id, word.lower()))
        await self._reload_keywords()

    async def remove_keyword(self, guild_id: str, word: str) -> None:
        await self._exec("DELETE FROM keywords WHERE guild_id=? AND word=?", (guild_id, word))
        await self._reload_keywords()

    # ------------------------------------------------------------------ seen / dedup
    async def get_seen(self, message_id: str) -> SeenRow | None:
        r = await self._one("SELECT * FROM seen WHERE message_id=?", (message_id,))
        if not r:
            return None
        return SeenRow(r["message_id"], r["edited_at"], r["links_hash"], r["event_id"],
                       json.loads(r["links_json"] or "[]"), r["channel_id"])

    async def mark_seen(self, message_id: str, *, channel_id: str | None, edited_at: str | None,
                        links: list[str], links_hash: str, event_id: int | None = None) -> bool:
        """Insert; returns False if it already existed (another path got there first)."""
        cur = await self._exec(
            "INSERT OR IGNORE INTO seen(message_id, edited_at, links_hash, event_id, links_json, channel_id, ts)"
            " VALUES(?, ?, ?, ?, ?, ?, ?)",
            (message_id, edited_at, links_hash, event_id, json.dumps(links), channel_id, now()))
        return cur.rowcount > 0

    async def update_seen(self, message_id: str, **fields: Any) -> None:
        if "links" in fields:
            fields["links_json"] = json.dumps(fields.pop("links"))
        sets = ", ".join(f"{k}=?" for k in fields)
        await self._exec(f"UPDATE seen SET {sets} WHERE message_id=?", (*fields.values(), message_id))

    async def urls_sent_recently(self, urls: Iterable[str], days: int) -> set[str]:
        urls = list(urls)
        if not urls:
            return set()
        since = now() - days * 86400
        q = ",".join("?" * len(urls))
        rows = await self._all(f"SELECT url_norm FROM sent_urls WHERE ts>=? AND url_norm IN ({q})", (since, *urls))
        return {r["url_norm"] for r in rows}

    async def remember_urls(self, urls: Iterable[str], event_id: int | None) -> None:
        assert self.db
        t = now()
        await self.db.executemany(
            "INSERT INTO sent_urls(url_norm, event_id, ts) VALUES(?, ?, ?)"
            " ON CONFLICT(url_norm) DO UPDATE SET ts=excluded.ts, event_id=excluded.event_id",
            [(u, event_id, t) for u in urls])
        await self.db.commit()

    async def prune(self, dedup_days: int) -> None:
        t = now()
        await self._exec("DELETE FROM sent_urls WHERE ts<?", (t - dedup_days * 86400,))
        await self._exec("DELETE FROM seen WHERE ts<?", (t - 30 * 86400,))
        await self._exec("DELETE FROM sent_items WHERE ts<?", (t - 30 * 86400,))

    # ------------------------------------------------------------------ events
    async def create_event(self, *, guild_id: str, channel_id: str, message_id: str, category: str, status: str,
                           text: str = "", links: list[str] | None = None, hashes: list[dict] | None = None,
                           author_id: str | None = None, author_name: str | None = None, kind: str = "instant",
                           source: dict[str, str] | None = None, meta: dict | None = None) -> EventRow:
        cur = await self._exec(
            "INSERT INTO events(guild_id, channel_id, message_id, category, status, text, links_json, hashes_json, ts,"
            " author_id, author_name, kind, source_json, meta_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (guild_id, channel_id, message_id, category, status, text, json.dumps(links or []),
             json.dumps(hashes or []), now(), author_id, author_name, kind,
             json.dumps(source or {}, ensure_ascii=False), json.dumps(meta or {}, ensure_ascii=False)))
        ev = await self.get_event(cur.lastrowid)
        assert ev
        return ev

    async def get_event(self, event_id: int) -> EventRow | None:
        r = await self._one("SELECT * FROM events WHERE id=?", (event_id,))
        return _event(r) if r else None

    def event_lock(self, event_id: int) -> asyncio.Lock:
        """Guards read-modify-write of one event row (router summaries vs. edits vs. moderation)."""
        lock = self._event_locks.get(event_id)
        if lock is None:
            if len(self._event_locks) > 5000:
                for k in [k for k, v in self._event_locks.items() if not v.locked()][:2500]:
                    del self._event_locks[k]
            lock = self._event_locks[event_id] = asyncio.Lock()
        return lock

    async def save_event(self, ev: EventRow) -> None:
        """Saves content fields. `status` is only changed through set_event_status()."""
        await self._exec(
            "UPDATE events SET category=?, text=?, links_json=?, hashes_json=?, source_json=?, meta_json=?"
            " WHERE id=?",
            (ev.category, ev.text, json.dumps(ev.links), json.dumps(ev.hashes),
             json.dumps(ev.source, ensure_ascii=False), json.dumps(ev.meta, ensure_ascii=False), ev.id))

    async def set_event_status(self, event_id: int, status: str) -> None:
        await self._exec("UPDATE events SET status=? WHERE id=?", (status, event_id))

    async def count_events(self, status: str) -> int:
        r = await self._one("SELECT COUNT(*) AS n FROM events WHERE status=?", (status,))
        return r["n"] if r else 0

    # ------------------------------------------------------------------ deliveries
    async def add_delivery(self, event_id: int, chat_id: int, topic_id: int | None, tg_message_id: int,
                           audience: str) -> None:
        await self._exec(
            "INSERT OR REPLACE INTO deliveries(event_id, chat_id, topic_id, tg_message_id, audience, ts)"
            " VALUES(?, ?, ?, ?, ?, ?)", (event_id, chat_id, topic_id, tg_message_id, audience, now()))

    async def deliveries(self, event_id: int) -> list[DeliveryRow]:
        rows = await self._all("SELECT * FROM deliveries WHERE event_id=?", (event_id,))
        return [DeliveryRow(r["event_id"], r["chat_id"], r["topic_id"], r["tg_message_id"], r["audience"], r["ts"])
                for r in rows]

    async def has_delivery(self, event_id: int, chat_id: int) -> bool:
        return await self._one("SELECT 1 FROM deliveries WHERE event_id=? AND chat_id=?", (event_id, chat_id)) is not None

    # ------------------------------------------------------------------ users / subscriptions / invites
    async def get_user(self, tg_id: int) -> UserRow | None:
        r = await self._one("SELECT * FROM users WHERE tg_id=?", (tg_id,))
        return _user(r) if r else None

    async def upsert_user(self, tg_id: int, username: str | None, *, role: str = "subscriber",
                          active: bool = True) -> UserRow:
        await self._exec(
            "INSERT INTO users(tg_id, username, role, active, joined_at) VALUES(?, ?, ?, ?, ?)"
            " ON CONFLICT(tg_id) DO UPDATE SET username=excluded.username, role=excluded.role, active=excluded.active",
            (tg_id, username, role, int(active), now()))
        u = await self.get_user(tg_id)
        assert u
        return u

    async def update_user(self, tg_id: int, **fields: Any) -> None:
        allowed = {"username", "role", "active", "banned", "paused_until"}
        if set(fields) - allowed:
            raise ValueError(fields)
        sets = ", ".join(f"{k}=?" for k in fields)
        vals = [int(v) if isinstance(v, bool) else v for v in fields.values()]
        await self._exec(f"UPDATE users SET {sets} WHERE tg_id=?", (*vals, tg_id))

    async def list_users(self, offset: int = 0, limit: int = 20) -> tuple[list[UserRow], int]:
        rows = await self._all("SELECT * FROM users ORDER BY joined_at DESC LIMIT ? OFFSET ?", (limit, offset))
        total = (await self._one("SELECT COUNT(*) AS n FROM users"))["n"]
        return [_user(r) for r in rows], total

    async def active_user_ids(self) -> list[int]:
        rows = await self._all("SELECT tg_id FROM users WHERE active=1 AND banned=0 AND role='subscriber'")
        return [r["tg_id"] for r in rows]

    async def get_subscriptions(self, tg_id: int) -> dict[str, SubscriptionRow]:
        rows = await self._all("SELECT * FROM subscriptions WHERE tg_id=?", (tg_id,))
        return {r["guild_id"]: SubscriptionRow(r["tg_id"], r["guild_id"],
                                               set(filter(None, r["categories"].split(","))), bool(r["silent"]))
                for r in rows}

    async def set_subscription(self, tg_id: int, guild_id: str, categories: Iterable[str], silent: bool) -> None:
        cats = ",".join(sorted(set(categories)))
        await self._exec(
            "INSERT INTO subscriptions(tg_id, guild_id, categories, silent) VALUES(?, ?, ?, ?)"
            " ON CONFLICT(tg_id, guild_id) DO UPDATE SET categories=excluded.categories, silent=excluded.silent",
            (tg_id, guild_id, cats, int(silent)))

    async def delete_subscription(self, tg_id: int, guild_id: str | None = None) -> None:
        if guild_id is None:
            await self._exec("DELETE FROM subscriptions WHERE tg_id=?", (tg_id,))
        else:
            await self._exec("DELETE FROM subscriptions WHERE tg_id=? AND guild_id=?", (tg_id, guild_id))

    async def subscribers_for(self, guild_id: str, categories: Iterable[str]) -> list[SubscriptionRow]:
        """Active, not banned, not paused subscribers whose category filter matches."""
        cats = set(categories)
        rows = await self._all(
            "SELECT s.* FROM subscriptions s JOIN users u ON u.tg_id = s.tg_id"
            " WHERE s.guild_id=? AND u.active=1 AND u.banned=0 AND u.role='subscriber'"
            " AND (u.paused_until IS NULL OR u.paused_until < ?)", (guild_id, now()))
        out = []
        for r in rows:
            sub_cats = set(filter(None, r["categories"].split(",")))
            if sub_cats & cats:
                out.append(SubscriptionRow(r["tg_id"], r["guild_id"], sub_cats, bool(r["silent"])))
        return out

    async def create_invite(self, uses: int, created_by: int) -> str:
        code = secrets.token_urlsafe(8).replace("-", "x").replace("_", "y")
        await self._exec("INSERT INTO invites(code, uses_left, created_by, created_at) VALUES(?, ?, ?, ?)",
                         (code, uses, created_by, now()))
        return code

    async def use_invite(self, code: str) -> bool:
        cur = await self._exec("UPDATE invites SET uses_left = uses_left - 1 WHERE code=? AND uses_left > 0", (code,))
        return cur.rowcount > 0

    # ------------------------------------------------------------------ LLM support tables
    async def add_sent_items(self, guild_id: str, items: Iterable[str]) -> None:
        assert self.db
        t = now()
        await self.db.executemany("INSERT INTO sent_items(guild_id, text, ts) VALUES(?, ?, ?)",
                                  [(guild_id, i, t) for i in items if i])
        await self.db.commit()

    async def last_sent_items(self, guild_id: str, n: int) -> list[str]:
        rows = await self._all("SELECT text FROM sent_items WHERE guild_id=? ORDER BY id DESC LIMIT ?", (guild_id, n))
        return [r["text"] for r in reversed(rows)]

    async def add_feedback(self, message_id: str, verdict: str) -> None:
        await self._exec("INSERT INTO feedback(message_id, verdict, ts) VALUES(?, ?, ?)", (message_id, verdict, now()))

    async def bad_examples(self, n: int = 5) -> list[str]:
        rows = await self._all(
            "SELECT e.text, e.source_json FROM feedback f JOIN events e ON e.message_id = f.message_id"
            " WHERE f.verdict='bad' GROUP BY f.message_id ORDER BY MAX(f.ts) DESC LIMIT ?", (n,))
        out = []
        for r in rows:
            src = json.loads(r["source_json"] or "{}")
            sample = " ".join(src.values()) or r["text"]
            if sample:
                out.append(sample[:300])
        return out

    async def add_hashes(self, guild_id: str, channel_id: str, msg_id: str, hashes: Iterable[dict]) -> None:
        assert self.db
        t = now()
        await self.db.executemany(
            "INSERT INTO hashes(guild_id, filename, algo, value, msg_id, ts, channel_id) VALUES(?,?,?,?,?,?,?)",
            [(guild_id, (h.get("filename") or None), h["algo"], h["value"].lower(), msg_id, t, channel_id)
             for h in hashes])
        await self.db.commit()

    async def find_hashes(self, guild_id: str, filenames: Iterable[str]) -> list[dict]:
        names = [f.lower() for f in filenames if f]
        if not names:
            return []
        q = ",".join("?" * len(names))
        rows = await self._all(
            f"SELECT filename, algo, value, channel_id FROM hashes WHERE guild_id=? AND lower(filename) IN ({q})"
            " ORDER BY ts DESC", (guild_id, *names))
        seen: set[tuple[str, str]] = set()
        out = []
        for r in rows:
            key = (r["filename"].lower(), r["algo"])
            if key in seen:
                continue
            seen.add(key)
            out.append({"filename": r["filename"], "algo": r["algo"], "value": r["value"],
                        "channel_id": r["channel_id"], "from_table": True})
        return out

    async def add_digest(self, channel_id: str, message_id: str, content: str, author: str | None) -> None:
        await self._exec("INSERT INTO digest_buf(channel_id, message_id, content, ts, author) VALUES(?,?,?,?,?)",
                         (channel_id, message_id, content, now(), author))

    async def digest_channels(self) -> list[str]:
        return [r["channel_id"] for r in await self._all("SELECT DISTINCT channel_id FROM digest_buf")]

    async def take_digest(self, channel_id: str) -> list[dict]:
        rows = await self._all("SELECT * FROM digest_buf WHERE channel_id=? ORDER BY ts, message_id", (channel_id,))
        return [dict(r) for r in rows]

    async def clear_digest(self, channel_id: str, up_to_ts: int) -> None:
        await self._exec("DELETE FROM digest_buf WHERE channel_id=? AND ts<=?", (channel_id, up_to_ts))

    async def digest_size(self) -> int:
        r = await self._one("SELECT COUNT(*) AS n FROM digest_buf")
        return r["n"] if r else 0

    async def add_usage(self, model: str, prompt: int, cached: int, completion: int, cost: float,
                        purpose: str | None = None) -> None:
        await self._exec(
            "INSERT INTO llm_usage(ts, model, prompt_tokens, cached_tokens, completion_tokens, cost_usd, purpose)"
            " VALUES(?,?,?,?,?,?,?)", (now(), model, prompt, cached, completion, cost, purpose))

    async def usage_since(self, since_ts: int) -> dict[str, float]:
        r = await self._one(
            "SELECT COUNT(*) AS calls, COALESCE(SUM(prompt_tokens),0) AS p, COALESCE(SUM(cached_tokens),0) AS c,"
            " COALESCE(SUM(completion_tokens),0) AS o, COALESCE(SUM(cost_usd),0) AS cost FROM llm_usage WHERE ts>=?",
            (since_ts,))
        return {"calls": r["calls"], "prompt": r["p"], "cached": r["c"], "completion": r["o"], "cost": r["cost"]}
