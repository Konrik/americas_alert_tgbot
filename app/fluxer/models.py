"""Typed views over Fluxer JSON objects.

Field names follow the Fluxer docs (fluxer_docs/src/content/docs/http-api/messages.mdx, channels.mdx,
gateway/events.md). Unknown fields are ignored; every parser tolerates missing keys.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

FLUXER_EPOCH_MS = 1420070400000  # 2015-01-01, same as Discord (fluxer-flo/flo model.go)

# Channel types (http-api/channels.mdx#channel-types)
CH_GUILD_TEXT = 0
CH_GUILD_VOICE = 2
CH_GUILD_CATEGORY = 4
CH_GUILD_ANNOUNCEMENT = 5
CH_ANNOUNCEMENT_THREAD = 10
CH_PUBLIC_THREAD = 11
CH_PRIVATE_THREAD = 12
CH_GUILD_FORUM = 15
CH_GUILD_MEDIA = 16
CH_GUILD_LINK = 998
# Channel types that carry messages and can be watched.
TEXT_CHANNEL_TYPES = {CH_GUILD_TEXT, CH_GUILD_ANNOUNCEMENT, CH_GUILD_VOICE,
                      CH_ANNOUNCEMENT_THREAD, CH_PUBLIC_THREAD, CH_PRIVATE_THREAD}


def snowflake_ts(snowflake: str | int) -> float:
    """Unix seconds encoded in a snowflake."""
    return ((int(snowflake) >> 22) + FLUXER_EPOCH_MS) / 1000.0


def parse_iso(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except ValueError:
        return None


@dataclass
class Author:
    id: str
    username: str
    global_name: str | None = None
    bot: bool = False

    @property
    def display(self) -> str:
        return self.global_name or self.username or self.id

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "Author":
        d = d or {}
        return cls(id=str(d.get("id", "")), username=d.get("username") or "", global_name=d.get("global_name"),
                   bot=bool(d.get("bot")))


@dataclass
class Attachment:
    id: str
    filename: str
    url: str | None
    size: int = 0
    content_type: str | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Attachment":
        return cls(id=str(d.get("id", "")), filename=d.get("filename") or "", url=d.get("url") or d.get("proxy_url"),
                   size=int(d.get("size") or 0), content_type=d.get("content_type"))


@dataclass
class Message:
    id: str
    channel_id: str
    guild_id: str | None
    author: Author
    content: str
    timestamp: float
    edited_timestamp: str | None = None
    mention_everyone: bool = False
    mention_here: bool = False
    attachments: list[Attachment] = field(default_factory=list)
    embeds: list[dict[str, Any]] = field(default_factory=list)
    type: int = 0
    webhook_id: str | None = None

    @property
    def embed_text(self) -> str:
        """Text from embeds (bots often post announcements as embeds)."""
        parts: list[str] = []
        for e in self.embeds:
            for k in ("title", "description"):
                if e.get(k):
                    parts.append(str(e[k]))
            for f in e.get("fields") or []:
                parts.append(f"{f.get('name', '')}: {f.get('value', '')}")
        return "\n".join(parts)

    @property
    def embed_urls(self) -> list[str]:
        return [e["url"] for e in self.embeds if e.get("url") and e.get("type") == "rich"]

    @property
    def full_text(self) -> str:
        et = self.embed_text
        return f"{self.content}\n{et}".strip() if et else self.content

    @classmethod
    def from_dict(cls, d: dict[str, Any], guild_id: str | None = None) -> "Message":
        ts = parse_iso(d.get("timestamp")) or snowflake_ts(d.get("id", 0))
        return cls(
            id=str(d["id"]),
            channel_id=str(d.get("channel_id", "")),
            guild_id=str(d["guild_id"]) if d.get("guild_id") else guild_id,
            author=Author.from_dict(d.get("author")),
            content=d.get("content") or "",
            timestamp=ts,
            edited_timestamp=d.get("edited_timestamp"),
            mention_everyone=bool(d.get("mention_everyone")),
            mention_here=bool(d.get("mention_here")),
            attachments=[Attachment.from_dict(a) for a in d.get("attachments") or []],
            embeds=list(d.get("embeds") or []),
            type=int(d.get("type") or 0),
            webhook_id=str(d["webhook_id"]) if d.get("webhook_id") else None,
        )


@dataclass
class Channel:
    id: str
    guild_id: str | None
    name: str
    type: int
    parent_id: str | None = None
    topic: str | None = None
    position: int = 0
    last_message_id: str | None = None

    @property
    def is_text(self) -> bool:
        return self.type in TEXT_CHANNEL_TYPES

    @classmethod
    def from_dict(cls, d: dict[str, Any], guild_id: str | None = None) -> "Channel":
        return cls(
            id=str(d["id"]),
            guild_id=str(d["guild_id"]) if d.get("guild_id") else guild_id,
            name=d.get("name") or "",
            type=int(d.get("type") or 0),
            parent_id=str(d["parent_id"]) if d.get("parent_id") else None,
            topic=d.get("topic"),
            position=int(d.get("position") or 0),
            last_message_id=str(d["last_message_id"]) if d.get("last_message_id") else None,
        )


@dataclass
class Guild:
    id: str
    name: str
    channels: list[Channel] = field(default_factory=list)
    member_count: int | None = None
    unavailable: bool = False

    @classmethod
    def from_gateway(cls, d: dict[str, Any]) -> "Guild":
        """Guild ready object: {id, properties: {...guild}, channels: [...], member_count, unavailable?}."""
        gid = str(d.get("id") or (d.get("properties") or {}).get("id") or "")
        props = d.get("properties") or {}
        name = props.get("name") or d.get("name") or ""
        chans = [Channel.from_dict(c, gid) for c in d.get("channels") or []]
        return cls(id=gid, name=name, channels=chans, member_count=d.get("member_count"),
                   unavailable=bool(d.get("unavailable")))

    @classmethod
    def from_rest(cls, d: dict[str, Any]) -> "Guild":
        return cls(id=str(d["id"]), name=d.get("name") or "", member_count=d.get("approximate_member_count"))
