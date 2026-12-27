
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE runs (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at         TEXT NOT NULL,
    finished_at        TEXT,
    tool_version       TEXT,
    discord_py_version TEXT,
    new_messages       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE guild (
    id                         INTEGER PRIMARY KEY,
    name                       TEXT NOT NULL,
    description                TEXT,
    owner_id                   INTEGER,
    created_at                 TEXT,
    icon_url                   TEXT,
    banner_url                 TEXT,
    splash_url                 TEXT,
    discovery_splash_url       TEXT,
    vanity_url_code            TEXT,
    preferred_locale           TEXT,
    verification_level         TEXT,
    default_notifications      TEXT,
    explicit_content_filter    TEXT,
    mfa_level                  TEXT,
    nsfw_level                 TEXT,
    premium_tier               INTEGER,
    premium_subscription_count INTEGER,
    afk_timeout                INTEGER,
    afk_channel_id             INTEGER,
    system_channel_id          INTEGER,
    rules_channel_id           INTEGER,
    public_updates_channel_id  INTEGER,
    approximate_member_count   INTEGER,
    max_members                INTEGER,
    features                   TEXT            -- JSON array
);

CREATE TABLE guild_assets (                    -- icon, banner, splash, ...
    kind         TEXT PRIMARY KEY,
    filename     TEXT NOT NULL,
    content_type TEXT NOT NULL,
    data         BLOB NOT NULL
);

CREATE TABLE roles (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    color         INTEGER NOT NULL,
    hoist         INTEGER NOT NULL,
    position      INTEGER NOT NULL,
    permissions   TEXT NOT NULL,               -- decimal bitfield
    managed       INTEGER NOT NULL,
    mentionable   INTEGER NOT NULL,
    is_default    INTEGER NOT NULL,            -- the @everyone role
    icon_url      TEXT,
    unicode_emoji TEXT,
    created_at    TEXT,
    tags          TEXT                         -- JSON object
);

CREATE TABLE channels (
    id                            INTEGER PRIMARY KEY,
    name                          TEXT NOT NULL,
    type                          TEXT NOT NULL,
    type_value                    INTEGER NOT NULL,
    position                      INTEGER NOT NULL,
    category_id                   INTEGER,
    topic                         TEXT,
    nsfw                          INTEGER,
    slowmode_delay                INTEGER,
    default_auto_archive_duration INTEGER,
    bitrate                       INTEGER,
    user_limit                    INTEGER,
    rtc_region                    TEXT,
    available_tags                TEXT,        -- JSON array (forum channels)
    created_at                    TEXT
);

CREATE TABLE channel_overwrites (
    channel_id  INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    target_id   INTEGER NOT NULL,
    target_type TEXT NOT NULL CHECK (target_type IN ('role', 'member')),
    allow       TEXT NOT NULL,
    deny        TEXT NOT NULL,
    PRIMARY KEY (channel_id, target_id)
) WITHOUT ROWID;

CREATE TABLE users (                           -- latest snapshot seen per user
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    global_name   TEXT,
    discriminator TEXT,
    bot           INTEGER NOT NULL,
    avatar_hash   TEXT,
    avatar_url    TEXT,
    updated_at    TEXT NOT NULL
);

CREATE TABLE messages (
    id                 INTEGER PRIMARY KEY,    -- snowflake: ordering == time
    channel_id         INTEGER NOT NULL,
    type               TEXT NOT NULL,
    type_value         INTEGER NOT NULL,
    created_at         TEXT NOT NULL,
    edited_at          TEXT,
    author_id          INTEGER NOT NULL,
    -- author fields are denormalised on purpose: webhook messages carry a
    -- per-message name/avatar that the users table can't represent.
    author_name        TEXT NOT NULL,
    author_avatar_hash TEXT,
    author_avatar_url  TEXT,
    author_bot         INTEGER NOT NULL,
    webhook_id         INTEGER,
    content            TEXT NOT NULL,
    system_content     TEXT,
    pinned             INTEGER NOT NULL,
    tts                INTEGER NOT NULL,
    flags              INTEGER NOT NULL,
    mention_everyone   INTEGER NOT NULL,
    ref_message_id     INTEGER,
    ref_channel_id     INTEGER,
    ref_guild_id       INTEGER,
    ref_type           TEXT,
    embeds             TEXT,                   -- JSON array
    forwarded_snapshots TEXT                   -- JSON array
);
CREATE INDEX idx_messages_channel ON messages (channel_id, id);
CREATE INDEX idx_messages_author  ON messages (author_id);
CREATE INDEX idx_messages_ref     ON messages (ref_message_id) WHERE ref_message_id IS NOT NULL;

CREATE TABLE message_mentions (
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL CHECK (kind IN ('user', 'role', 'channel')),
    target_id  INTEGER NOT NULL,
    PRIMARY KEY (message_id, kind, target_id)
) WITHOUT ROWID;

CREATE TABLE attachments (
    id            INTEGER PRIMARY KEY,
    message_id    INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    filename      TEXT NOT NULL,
    url           TEXT NOT NULL,
    proxy_url     TEXT,
    size          INTEGER,
    content_type  TEXT,
    width         INTEGER,
    height        INTEGER,
    description   TEXT,
    spoiler       INTEGER NOT NULL,
    local_path    TEXT,                        -- reserved for Phase 2 downloads
    downloaded_at TEXT                         -- reserved for Phase 2 downloads
);
CREATE INDEX idx_attachments_message ON attachments (message_id);

CREATE TABLE message_stickers (
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    sticker_id INTEGER NOT NULL,
    name       TEXT NOT NULL,
    format     TEXT,
    PRIMARY KEY (message_id, sticker_id)
) WITHOUT ROWID;

CREATE TABLE message_reactions (               -- counts only (users: Phase 2)
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    emoji_key  TEXT NOT NULL,                  -- 'c:<id>' custom, 'u:<char>' unicode
    emoji_id   INTEGER,
    emoji_name TEXT NOT NULL,
    animated   INTEGER NOT NULL,
    count      INTEGER NOT NULL,
    me         INTEGER NOT NULL,
    PRIMARY KEY (message_id, emoji_key)
) WITHOUT ROWID;

CREATE TABLE export_state (
    channel_id      INTEGER PRIMARY KEY,
    channel_name    TEXT NOT NULL,
    status          TEXT NOT NULL,             -- partial|complete|forbidden|error
    last_message_id INTEGER,
    message_count   INTEGER NOT NULL DEFAULT 0,
    error           TEXT,
    updated_at      TEXT NOT NULL
);
