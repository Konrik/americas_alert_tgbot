-- Schema v1. Applied when PRAGMA user_version < 1.
-- Columns beyond the original spec are marked "ext".

CREATE TABLE IF NOT EXISTS guilds (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL DEFAULT '',
    enabled     INTEGER NOT NULL DEFAULT 0,
    tg_chat_id  INTEGER,
    tg_topic_id INTEGER,
    moderation  TEXT NOT NULL DEFAULT 'strict',      -- strict | relaxed | off
    created_at  INTEGER NOT NULL,
    ignored     INTEGER NOT NULL DEFAULT 0,          -- ext: admin pressed "ignore"
    available   INTEGER NOT NULL DEFAULT 1           -- ext: still visible to the account
);

CREATE TABLE IF NOT EXISTS users (
    tg_id        INTEGER PRIMARY KEY,
    username     TEXT,
    role         TEXT NOT NULL DEFAULT 'subscriber', -- admin | subscriber | pending
    active       INTEGER NOT NULL DEFAULT 1,
    banned       INTEGER NOT NULL DEFAULT 0,
    paused_until INTEGER,
    joined_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS subscriptions (
    tg_id      INTEGER NOT NULL,
    guild_id   TEXT NOT NULL,
    categories TEXT NOT NULL DEFAULT 'RELEASE,LAUNCHER,LEAK,IMPORTANT',
    silent     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tg_id, guild_id)
);

CREATE TABLE IF NOT EXISTS invites (
    code       TEXT PRIMARY KEY,
    uses_left  INTEGER NOT NULL,
    created_by INTEGER,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    TEXT NOT NULL,
    channel_id  TEXT NOT NULL,
    message_id  TEXT NOT NULL,
    category    TEXT NOT NULL,
    status      TEXT NOT NULL,           -- pending_moderation | approved | rejected | sent
    text        TEXT NOT NULL DEFAULT '',-- LLM summary / edited text shown in the post
    links_json  TEXT NOT NULL DEFAULT '[]',
    hashes_json TEXT NOT NULL DEFAULT '[]',
    ts          INTEGER NOT NULL,
    author_id   TEXT,                    -- ext
    author_name TEXT,                    -- ext
    kind        TEXT NOT NULL DEFAULT 'instant', -- ext: instant|summary|raw|digest|backlog|edit_links
    source_json TEXT NOT NULL DEFAULT '{}',      -- ext: {message_id: content} for re-summaries
    meta_json   TEXT NOT NULL DEFAULT '{}'       -- ext: versions, files, categories, flags
);
CREATE INDEX IF NOT EXISTS idx_events_msg ON events(message_id);

CREATE TABLE IF NOT EXISTS deliveries (
    event_id      INTEGER NOT NULL,
    chat_id       INTEGER NOT NULL,
    topic_id      INTEGER,
    tg_message_id INTEGER NOT NULL,
    audience      TEXT NOT NULL,         -- admin | group | subscriber
    ts            INTEGER NOT NULL,
    PRIMARY KEY (event_id, chat_id)
);

CREATE TABLE IF NOT EXISTS channels (
    id              TEXT PRIMARY KEY,
    guild_id        TEXT NOT NULL,
    name            TEXT NOT NULL DEFAULT '',
    mode            TEXT NOT NULL DEFAULT 'off', -- off | instant | summary | raw | digest
    last_message_id TEXT,
    updated_at      INTEGER NOT NULL,
    type            INTEGER NOT NULL DEFAULT 0,  -- ext
    topic           TEXT,                        -- ext
    parent_id       TEXT,                        -- ext
    position        INTEGER NOT NULL DEFAULT 0,  -- ext
    deleted         INTEGER NOT NULL DEFAULT 0   -- ext: deleted / no longer visible
);
CREATE INDEX IF NOT EXISTS idx_channels_guild ON channels(guild_id);

CREATE TABLE IF NOT EXISTS authors (
    user_id  TEXT NOT NULL,
    guild_id TEXT NOT NULL,
    name     TEXT,
    trusted  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, guild_id)
);

CREATE TABLE IF NOT EXISTS domains (
    guild_id TEXT NOT NULL,                  -- '*' = global
    domain   TEXT NOT NULL,
    trusted  INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (guild_id, domain)
);

CREATE TABLE IF NOT EXISTS keywords (
    guild_id TEXT NOT NULL,
    word     TEXT NOT NULL,
    PRIMARY KEY (guild_id, word)
);

CREATE TABLE IF NOT EXISTS seen (
    message_id TEXT PRIMARY KEY,
    edited_at  TEXT,
    links_hash TEXT,
    event_id   INTEGER,
    links_json TEXT NOT NULL DEFAULT '[]',   -- ext: to know WHICH links an edit added
    channel_id TEXT,                         -- ext
    ts         INTEGER                       -- ext: for pruning
);

CREATE TABLE IF NOT EXISTS sent_urls (                -- ext: URL dedup window
    url_norm TEXT PRIMARY KEY,
    event_id INTEGER,
    ts       INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sent_items (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id TEXT NOT NULL,
    text     TEXT NOT NULL,
    ts       INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS hashes (
    guild_id   TEXT NOT NULL,
    filename   TEXT,
    algo       TEXT NOT NULL,
    value      TEXT NOT NULL,
    msg_id     TEXT,
    ts         INTEGER NOT NULL,
    channel_id TEXT                           -- ext
);
CREATE INDEX IF NOT EXISTS idx_hashes_file ON hashes(guild_id, filename);

CREATE TABLE IF NOT EXISTS feedback (
    message_id TEXT NOT NULL,
    verdict    TEXT NOT NULL,
    ts         INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS digest_buf (
    channel_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    content    TEXT NOT NULL,
    ts         INTEGER NOT NULL,
    author     TEXT                           -- ext
);

CREATE TABLE IF NOT EXISTS llm_usage (
    ts                INTEGER NOT NULL,
    model             TEXT NOT NULL,
    prompt_tokens     INTEGER NOT NULL,
    cached_tokens     INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    cost_usd          REAL NOT NULL,
    purpose           TEXT                    -- ext
);

CREATE TABLE IF NOT EXISTS kv (                       -- ext: runtime settings & service state
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
