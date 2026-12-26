#!/usr/bin/env python3
"""
discord-archiver, Phase 1: Exporter MVP (SQLite edition)
========================================================

Exports a Discord server you own/administer into a single, resumable SQLite
database.

Uses an official *bot* token (never a user token: self-botting violates
Discord's ToS). The bot only talks to the REST API (no gateway connection),
so no member/presence intents are needed. The one thing you must enable is the
privileged "Message Content Intent" in the Developer Portal, otherwise message
bodies come back empty.

Output: <out>/<guild_id>.db  (schema versioned with PRAGMA user_version)

Tables
------
guild, guild_assets, roles, channels, channel_overwrites   server structure
users                                                      latest snapshot per user
messages                                                   one row per message
message_mentions, attachments, message_stickers,
message_reactions                                          message children
export_state                                               per-channel resume state
runs, meta                                                 bookkeeping

Conventions
-----------
* Snowflake IDs are INTEGER (they fit in SQLite's signed 64-bit range, and
  ordering by id == ordering by time).
* Permission bitfields are TEXT (decimal string) to stay overflow-proof.
* Timestamps are ISO-8601 UTC text.
* Messages and their resume checkpoint are committed in the same transaction,
  so a crash can never leave the database inconsistent.

Usage
-----
    export DISCORD_BOT_TOKEN=...            # preferred over --token
    python export_discord.py --list-guilds
    python export_discord.py --guild-id 123456789012345678 --out ./archive
    python export_discord.py --guild-id ... --channels 111 222   # subset
    python export_discord.py --guild-id ... --fresh              # re-export selected channels
    python export_discord.py --guild-id ... --channels 111 --limit 500   # first 500 messages only

--limit N caps the messages archived *per channel* (oldest first, counting what is already
archived), so a rerun with a larger --limit, or none, simply continues from where it stopped.
It never deletes anything. A channel stopped by the cap is recorded with status 'limited'.

Re-running resumes where it stopped. Re-running a finished export fetches only
messages newer than the newest archived one (cheap incremental sync). Edits and
deletions of already-archived messages are NOT re-synced.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import mimetypes
import os
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional
from urllib.parse import urlparse

import discord

SCHEMA_VERSION = 1
TOOL_NAME = "discord-archiver"
TOOL_VERSION = "0.2.0"

log = logging.getLogger("archiver")

# Message types whose human-readable text is the content itself.
PLAIN_MESSAGE_TYPES = {
    discord.MessageType.default,
    discord.MessageType.reply,
    discord.MessageType.chat_input_command,
    discord.MessageType.context_menu_command,
}

_KEEP = object()  # sentinel: "leave the stored value untouched"


# --------------------------------------------------------------------------- #
# Schema
# --------------------------------------------------------------------------- #
SCHEMA_SQL = """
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
    status          TEXT NOT NULL,             -- partial|limited|complete|forbidden|error
    last_message_id INTEGER,
    message_count   INTEGER NOT NULL DEFAULT 0,
    error           TEXT,
    updated_at      TEXT NOT NULL
);
"""


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def snow(value: Any) -> Optional[int]:
    """Snowflake -> int (or None)."""
    return int(value) if value is not None else None


def ename(value: Any) -> Any:
    """Enum -> its name; anything else unchanged."""
    return getattr(value, "name", value)


def jdump(value: Any) -> Optional[str]:
    """JSON-encode a non-empty value, else NULL."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")) if value else None


# --------------------------------------------------------------------------- #
# Serializers (discord.py objects -> plain dicts)
# --------------------------------------------------------------------------- #
def serialize_emoji(e: Any) -> Optional[dict]:
    if e is None:
        return None
    if isinstance(e, str):  # unicode emoji
        return {"id": None, "name": e, "animated": False}
    return {"id": snow(e.id), "name": e.name, "animated": bool(e.animated)}


def serialize_user(u: Any) -> dict:
    return {
        "id": snow(u.id),
        "name": u.name,
        "global_name": getattr(u, "global_name", None),
        "display_name": u.display_name,
        "discriminator": getattr(u, "discriminator", None),
        "bot": bool(u.bot),
        "avatar_hash": u.avatar.key if u.avatar else None,
        "avatar_url": u.avatar.url if u.avatar else None,
    }


def serialize_guild(g: discord.Guild) -> dict:
    # REST guild objects carry no channel cache, so channel references are read
    # from discord.py's private id attributes (stable across 2.x).
    return {
        "id": snow(g.id),
        "name": g.name,
        "description": g.description,
        "owner_id": snow(g.owner_id),
        "created_at": iso(g.created_at),
        "icon_url": g.icon.url if g.icon else None,
        "banner_url": g.banner.url if g.banner else None,
        "splash_url": g.splash.url if g.splash else None,
        "discovery_splash_url": g.discovery_splash.url if g.discovery_splash else None,
        "features": list(g.features),
        "vanity_url_code": g.vanity_url_code,
        "preferred_locale": getattr(g.preferred_locale, "value", g.preferred_locale),
        "verification_level": ename(g.verification_level),
        "default_notifications": ename(g.default_notifications),
        "explicit_content_filter": ename(g.explicit_content_filter),
        "mfa_level": ename(g.mfa_level),
        "nsfw_level": ename(g.nsfw_level),
        "premium_tier": g.premium_tier,
        "premium_subscription_count": g.premium_subscription_count,
        "afk_timeout": g.afk_timeout,
        "afk_channel_id": snow(getattr(g, "_afk_channel_id", None)),
        "system_channel_id": snow(getattr(g, "_system_channel_id", None)),
        "rules_channel_id": snow(getattr(g, "_rules_channel_id", None)),
        "public_updates_channel_id": snow(getattr(g, "_public_updates_channel_id", None)),
        "approximate_member_count": getattr(g, "approximate_member_count", None),
        "max_members": g.max_members,
    }


def serialize_role(r: discord.Role) -> dict:
    tags = r.tags
    return {
        "id": snow(r.id),
        "name": r.name,
        "color": r.color.value,
        "hoist": r.hoist,
        "position": r.position,
        "permissions": str(r.permissions.value),
        "managed": r.managed,
        "mentionable": r.mentionable,
        "is_default": r.is_default(),
        "icon_url": r.icon.url if r.icon else None,
        "unicode_emoji": r.unicode_emoji,
        "created_at": iso(r.created_at),
        "tags": {
            "bot_id": snow(tags.bot_id),
            "integration_id": snow(tags.integration_id),
            "is_booster": tags.is_premium_subscriber(),
        } if tags else None,
    }


def serialize_overwrites(ch: discord.abc.GuildChannel) -> list[dict]:
    out = []
    for target, ow in ch.overwrites.items():
        allow, deny = ow.pair()
        if isinstance(target, discord.Role):
            kind = "role"
        elif isinstance(target, discord.Object):  # not cached -> Object
            kind = "role" if target.type is discord.Role else "member"
        else:
            kind = "member"
        out.append({"id": snow(target.id), "type": kind,
                    "allow": str(allow.value), "deny": str(deny.value)})
    return out


def serialize_channel(ch: discord.abc.GuildChannel) -> dict:
    d: dict[str, Any] = {
        "id": snow(ch.id),
        "name": ch.name,
        "type": ch.type.name,
        "type_value": ch.type.value,
        "position": ch.position,
        "category_id": snow(getattr(ch, "category_id", None)),
        "created_at": iso(ch.created_at),
        "overwrites": serialize_overwrites(ch),
        "rtc_region": str(ch.rtc_region) if getattr(ch, "rtc_region", None) else None,
    }
    for attr in ("topic", "nsfw", "slowmode_delay", "default_auto_archive_duration",
                 "bitrate", "user_limit"):
        d[attr] = getattr(ch, attr, None)
    tags = getattr(ch, "available_tags", None)  # forum channels
    d["available_tags"] = [
        {"id": snow(t.id), "name": t.name, "moderated": t.moderated,
         "emoji": serialize_emoji(t.emoji)} for t in tags
    ] if tags else None
    return d


def serialize_attachment(a: discord.Attachment) -> dict:
    return {
        "id": snow(a.id), "filename": a.filename, "url": a.url,
        "proxy_url": a.proxy_url, "size": a.size, "content_type": a.content_type,
        "width": a.width, "height": a.height, "description": a.description,
        "spoiler": a.is_spoiler(),
    }


def serialize_message(m: discord.Message) -> dict:
    ref = m.reference
    system_content = None
    if m.type not in PLAIN_MESSAGE_TYPES:
        try:
            system_content = m.system_content
        except Exception:  # noqa: BLE001 - best effort only
            pass

    snapshots = []
    for s in getattr(m, "message_snapshots", None) or []:  # forwarded messages
        snapshots.append({
            "content": s.content,
            "created_at": iso(s.created_at),
            "attachments": [serialize_attachment(a) for a in s.attachments],
            "embeds": [e.to_dict() for e in s.embeds],
        })

    return {
        "id": snow(m.id),
        "channel_id": snow(m.channel.id),
        "type": m.type.name,
        "type_value": m.type.value,
        "created_at": iso(m.created_at),
        "edited_at": iso(m.edited_at),
        "author": serialize_user(m.author),
        "webhook_id": snow(m.webhook_id),
        "content": m.content,
        "system_content": system_content,
        "pinned": m.pinned,
        "tts": m.tts,
        "flags": m.flags.value,
        "mention_everyone": m.mention_everyone,
        "mentions": [serialize_user(u) for u in m.mentions],
        "role_mentions": [snow(i) for i in m.raw_role_mentions],
        "channel_mentions": [snow(i) for i in m.raw_channel_mentions],
        "reference": {
            "message_id": snow(ref.message_id),
            "channel_id": snow(ref.channel_id),
            "guild_id": snow(ref.guild_id),
            "type": ename(getattr(ref, "type", None)),
        } if ref else None,
        "attachments": [serialize_attachment(a) for a in m.attachments],
        "embeds": [e.to_dict() for e in m.embeds],
        "stickers": [{"id": snow(s.id), "name": s.name, "format": ename(s.format)}
                     for s in m.stickers],
        "reactions": [{"emoji": serialize_emoji(r.emoji), "count": r.count, "me": r.me}
                      for r in m.reactions],
        "forwarded_snapshots": snapshots,
    }


# --------------------------------------------------------------------------- #
# SQLite layer
# --------------------------------------------------------------------------- #
class Archive:
    """Thin wrapper around the SQLite database."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        # isolation_level=None -> we manage transactions explicitly.
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self._users_seen: dict[int, tuple] = {}
        self._init_schema()

    # -- lifecycle --------------------------------------------------------- #
    def _init_schema(self) -> None:
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            self.db.executescript(SCHEMA_SQL)
            self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self.db.execute("INSERT INTO meta(key, value) VALUES ('created_at', ?)", (now_iso(),))
        elif version > SCHEMA_VERSION:
            raise RuntimeError(
                f"{self.path} uses schema v{version}, newer than this tool (v{SCHEMA_VERSION}).")
        elif version < SCHEMA_VERSION:
            raise RuntimeError(f"{self.path} needs migration from schema v{version}.")

    def close(self) -> None:
        try:
            if self.db.in_transaction:
                self.db.execute("COMMIT")
            self.db.execute("PRAGMA optimize")
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # leave a single .db file
        finally:
            self.db.close()

    # -- transactions ------------------------------------------------------ #
    def begin(self) -> None:
        self.db.execute("BEGIN")

    def commit(self) -> None:
        if self.db.in_transaction:
            self.db.execute("COMMIT")

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        else:
            self.db.execute("COMMIT")

    # -- runs -------------------------------------------------------------- #
    def start_run(self) -> int:
        cur = self.db.execute(
            "INSERT INTO runs(started_at, tool_version, discord_py_version) VALUES (?,?,?)",
            (now_iso(), TOOL_VERSION, discord.__version__))
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, new_messages: int) -> None:
        self.db.execute("UPDATE runs SET finished_at=?, new_messages=? WHERE id=?",
                        (now_iso(), new_messages, run_id))

    # -- structure (replaced wholesale on every run: it's a snapshot) ------ #
    def write_structure(self, guild: dict, roles: list[dict], channels: list[dict],
                        assets: dict[str, Any]) -> None:
        db = self.db
        with self.transaction():
            db.execute("DELETE FROM guild")
            db.execute("""
                INSERT INTO guild VALUES (
                    :id,:name,:description,:owner_id,:created_at,:icon_url,:banner_url,
                    :splash_url,:discovery_splash_url,:vanity_url_code,:preferred_locale,
                    :verification_level,:default_notifications,:explicit_content_filter,
                    :mfa_level,:nsfw_level,:premium_tier,:premium_subscription_count,
                    :afk_timeout,:afk_channel_id,:system_channel_id,:rules_channel_id,
                    :public_updates_channel_id,:approximate_member_count,:max_members,:features)
            """, {**guild, "features": jdump(guild["features"])})

            for kind, value in assets.items():
                if value is _KEEP:          # download failed: keep what we had
                    continue
                if value is None:           # server no longer has this asset
                    db.execute("DELETE FROM guild_assets WHERE kind=?", (kind,))
                else:
                    filename, ctype, data = value
                    db.execute("INSERT OR REPLACE INTO guild_assets VALUES (?,?,?,?)",
                               (kind, filename, ctype, data))

            db.execute("DELETE FROM roles")
            db.executemany("""
                INSERT INTO roles VALUES (
                    :id,:name,:color,:hoist,:position,:permissions,:managed,:mentionable,
                    :is_default,:icon_url,:unicode_emoji,:created_at,:tags)
            """, [{**r, "tags": jdump(r["tags"])} for r in roles])

            db.execute("DELETE FROM channels")  # cascades to channel_overwrites
            for c in channels:
                db.execute("""
                    INSERT INTO channels VALUES (
                        :id,:name,:type,:type_value,:position,:category_id,:topic,:nsfw,
                        :slowmode_delay,:default_auto_archive_duration,:bitrate,:user_limit,
                        :rtc_region,:available_tags,:created_at)
                """, {**c, "available_tags": jdump(c["available_tags"])})
                db.executemany(
                    "INSERT INTO channel_overwrites VALUES (?,?,?,?,?)",
                    [(c["id"], o["id"], o["type"], o["allow"], o["deny"]) for o in c["overwrites"]])

    # -- per-channel resume state ----------------------------------------- #
    def channel_progress(self, channel_id: int) -> tuple[Optional[int], int]:
        """(newest archived message id, archived message count): from the data itself."""
        row = self.db.execute(
            "SELECT MAX(id), COUNT(*) FROM messages WHERE channel_id=?", (channel_id,)).fetchone()
        return row[0], row[1]

    def wipe_channel(self, channel_id: int) -> None:
        with self.transaction():
            self.db.execute("DELETE FROM messages WHERE channel_id=?", (channel_id,))
            self.db.execute("DELETE FROM export_state WHERE channel_id=?", (channel_id,))

    def save_state(self, channel_id: int, name: str, status: str,
                   last_id: Optional[int], count: int, error: Optional[str]) -> None:
        self.db.execute("""
            INSERT INTO export_state(channel_id, channel_name, status, last_message_id,
                                     message_count, error, updated_at)
            VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(channel_id) DO UPDATE SET
                channel_name=excluded.channel_name, status=excluded.status,
                last_message_id=excluded.last_message_id,
                message_count=excluded.message_count, error=excluded.error,
                updated_at=excluded.updated_at
        """, (channel_id, name, status, last_id, count, error, now_iso()))

    # -- messages ---------------------------------------------------------- #
    def _upsert_user(self, u: dict) -> None:
        sig = (u["name"], u["global_name"], u["discriminator"], u["bot"], u["avatar_hash"])
        if self._users_seen.get(u["id"]) == sig:
            return  # unchanged since we last wrote it: skip the write
        self.db.execute("""
            INSERT INTO users(id, name, global_name, discriminator, bot, avatar_hash,
                              avatar_url, updated_at)
            VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, global_name=excluded.global_name,
                discriminator=excluded.discriminator, bot=excluded.bot,
                avatar_hash=excluded.avatar_hash, avatar_url=excluded.avatar_url,
                updated_at=excluded.updated_at
        """, (u["id"], u["name"], u["global_name"], u["discriminator"], int(u["bot"]),
              u["avatar_hash"], u["avatar_url"], now_iso()))
        self._users_seen[u["id"]] = sig

    def insert_message(self, m: dict) -> bool:
        """Insert one message and its children atomically (SAVEPOINT).
        Returns False if the message was already archived (idempotent)."""
        db = self.db
        a, ref = m["author"], m["reference"] or {}
        db.execute("SAVEPOINT msg")
        try:
            cur = db.execute("""
                INSERT OR IGNORE INTO messages VALUES (
                    :id,:channel_id,:type,:type_value,:created_at,:edited_at,:author_id,
                    :author_name,:author_avatar_hash,:author_avatar_url,:author_bot,
                    :webhook_id,:content,:system_content,:pinned,:tts,:flags,
                    :mention_everyone,:ref_message_id,:ref_channel_id,:ref_guild_id,
                    :ref_type,:embeds,:forwarded_snapshots)
            """, {
                "id": m["id"], "channel_id": m["channel_id"], "type": m["type"],
                "type_value": m["type_value"], "created_at": m["created_at"],
                "edited_at": m["edited_at"], "author_id": a["id"],
                "author_name": a["display_name"], "author_avatar_hash": a["avatar_hash"],
                "author_avatar_url": a["avatar_url"], "author_bot": int(a["bot"]),
                "webhook_id": m["webhook_id"], "content": m["content"],
                "system_content": m["system_content"], "pinned": int(m["pinned"]),
                "tts": int(m["tts"]), "flags": m["flags"],
                "mention_everyone": int(m["mention_everyone"]),
                "ref_message_id": ref.get("message_id"), "ref_channel_id": ref.get("channel_id"),
                "ref_guild_id": ref.get("guild_id"), "ref_type": ref.get("type"),
                "embeds": jdump(m["embeds"]),
                "forwarded_snapshots": jdump(m["forwarded_snapshots"]),
            })
            inserted = cur.rowcount == 1
            if inserted:
                mid = m["id"]
                # Webhook "authors" are per-message identities, not real users.
                if m["webhook_id"] is None or m["webhook_id"] != a["id"]:
                    self._upsert_user(a)
                for u in m["mentions"]:
                    self._upsert_user(u)
                db.executemany(
                    "INSERT OR IGNORE INTO message_mentions VALUES (?,?,?)",
                    [(mid, "user", u["id"]) for u in m["mentions"]]
                    + [(mid, "role", i) for i in m["role_mentions"]]
                    + [(mid, "channel", i) for i in m["channel_mentions"]])
                db.executemany(
                    "INSERT OR IGNORE INTO attachments(id, message_id, filename, url, proxy_url,"
                    " size, content_type, width, height, description, spoiler)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    [(x["id"], mid, x["filename"], x["url"], x["proxy_url"], x["size"],
                      x["content_type"], x["width"], x["height"], x["description"],
                      int(x["spoiler"])) for x in m["attachments"]])
                db.executemany(
                    "INSERT OR IGNORE INTO message_stickers VALUES (?,?,?,?)",
                    [(mid, s["id"], s["name"], s["format"]) for s in m["stickers"]])
                db.executemany(
                    "INSERT OR IGNORE INTO message_reactions VALUES (?,?,?,?,?,?,?)",
                    [(mid,
                      f"c:{r['emoji']['id']}" if r["emoji"]["id"] else f"u:{r['emoji']['name']}",
                      r["emoji"]["id"], r["emoji"]["name"], int(r["emoji"]["animated"]),
                      r["count"], int(r["me"])) for r in m["reactions"]])
        except BaseException:
            db.execute("ROLLBACK TO msg")
            db.execute("RELEASE msg")
            self._users_seen.clear()  # cache may reference rolled-back rows
            raise
        db.execute("RELEASE msg")
        return inserted


# --------------------------------------------------------------------------- #
# Exporter
# --------------------------------------------------------------------------- #
async def fetch_asset(asset: Optional[discord.Asset], kind: str) -> Any:
    """-> None (no such asset), _KEEP (download failed), or (filename, ctype, bytes)."""
    if asset is None:
        return None
    try:
        data = await asset.read()
    except discord.DiscordException as exc:
        log.warning("Could not download guild %s: %s", kind, exc)
        return _KEEP
    ext = Path(urlparse(asset.url).path).suffix or ".png"
    ctype = mimetypes.guess_type(f"x{ext}")[0] or "application/octet-stream"
    return (f"{kind}{ext}", ctype, data)


class Exporter:
    def __init__(self, guild: discord.Guild, archive: Archive,
                 only_channels: set[int], checkpoint_every: int, fresh: bool,
                 limit: Optional[int] = None):
        self.guild = guild
        self.arc = archive
        self.only_channels = only_channels
        self.checkpoint_every = checkpoint_every
        self.fresh = fresh
        self.limit = limit  # max archived messages per channel (None = unlimited)

    # -- structure --------------------------------------------------------- #
    async def export_structure(self) -> list[discord.abc.GuildChannel]:
        g = self.guild
        log.info("Exporting guild metadata: %s (%s)", g.name, g.id)
        assets = {
            "icon": await fetch_asset(g.icon, "icon"),
            "banner": await fetch_asset(g.banner, "banner"),
            "splash": await fetch_asset(g.splash, "splash"),
            "discovery_splash": await fetch_asset(g.discovery_splash, "discovery_splash"),
        }
        roles = sorted(await g.fetch_roles(), key=lambda r: r.position)
        channels = sorted(await g.fetch_channels(), key=lambda c: c.position)

        self.arc.write_structure(
            serialize_guild(g),
            [serialize_role(r) for r in roles],
            [serialize_channel(c) for c in channels],
            assets,
        )
        log.info("Exported %d roles, %d channels/categories", len(roles), len(channels))
        return channels

    # -- messages ---------------------------------------------------------- #
    def message_channels(self, channels) -> list[discord.TextChannel]:
        chans = [c for c in channels if isinstance(c, discord.TextChannel)]
        if self.only_channels:
            chans = [c for c in chans if c.id in self.only_channels]
        return sorted(chans, key=lambda c: (c.category_id or 0, c.position))

    async def export_channel(self, ch: discord.TextChannel) -> dict:
        arc = self.arc
        if self.fresh:
            arc.wipe_channel(ch.id)

        last_id, count = arc.channel_progress(ch.id)
        after = discord.Object(id=last_id) if last_id else None
        if last_id:
            log.info("#%s: resuming after message %s (%d archived)", ch.name, last_id, count)

        result = {"id": ch.id, "name": ch.name, "status": "partial",
                  "new_messages": 0, "total_messages": count, "error": None}
        pending = 0
        # With a cap, ask for one message more than we still need: if that extra one
        # exists we know the channel has more history (status 'limited'); if not, the
        # channel is fully archived even though we sit exactly at the cap.
        fetch_cap = None if self.limit is None else max(self.limit - count, 0) + 1
        arc.begin()
        try:
            # discord.py handles 429s / rate-limit buckets internally.
            async for msg in ch.history(limit=fetch_cap, after=after, oldest_first=True):
                if self.limit is not None and count >= self.limit:
                    result["status"] = "limited"
                    log.info("#%s: --limit %d reached, more history exists",
                             ch.name, self.limit)
                    break
                if arc.insert_message(serialize_message(msg)):
                    count += 1
                    result["new_messages"] += 1
                last_id = msg.id
                pending += 1
                if pending >= self.checkpoint_every:
                    arc.save_state(ch.id, ch.name, "partial", last_id, count, None)
                    arc.commit()
                    arc.begin()
                    pending = 0
                    log.info("#%s: %d messages (at %s)", ch.name, count,
                             iso(msg.created_at)[:10])
            else:
                result["status"] = "complete"   # loop ran to the end (no break)
        except discord.Forbidden:
            result["status"] = "forbidden"
            result["error"] = "Missing View Channel / Read Message History"
            log.warning("#%s: skipped, no access", ch.name)
        except discord.HTTPException as exc:
            result["status"] = "error"
            result["error"] = f"{exc.status}: {exc.text}"
            log.error("#%s: HTTP error %s; rerun to resume", ch.name, exc)
        finally:
            # Also runs on Ctrl+C / cancellation: everything inserted so far is
            # whole messages (SAVEPOINTs), so committing is always safe.
            arc.save_state(ch.id, ch.name, result["status"], last_id, count, result["error"])
            arc.commit()

        result["total_messages"] = count
        log.info("#%s: %s (%d new, %d total)", ch.name, result["status"],
                 result["new_messages"], count)
        return result

    # -- orchestration ----------------------------------------------------- #
    async def run(self) -> None:
        run_id = self.arc.start_run()
        channels = await self.export_structure()
        targets = self.message_channels(channels)
        log.info("Exporting messages from %d text channels%s", len(targets),
                 f" (max {self.limit} per channel)" if self.limit else "")

        results: list[dict] = []
        try:
            for i, ch in enumerate(targets, 1):
                log.info("[%d/%d] #%s", i, len(targets), ch.name)
                results.append(await self.export_channel(ch))
        finally:
            self.arc.finish_run(run_id, sum(r["new_messages"] for r in results))

        ok = sum(1 for r in results if r["status"] == "complete")
        total = sum(r["new_messages"] for r in results)
        log.info("Finished: %d/%d channels complete, %d new messages. Database: %s",
                 ok, len(results), total, self.arc.path)
        for r in results:
            if r["status"] == "limited":
                log.info("  #%s: stopped at --limit (older-first); rerun with a higher "
                         "or no --limit to continue", r["name"])
            elif r["status"] != "complete":
                log.warning("  #%s: %s %s", r["name"], r["status"], r["error"] or "")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Export a Discord server to a SQLite database.")
    p.add_argument("--token", help="Bot token (prefer the DISCORD_BOT_TOKEN env var)")
    p.add_argument("--guild-id", type=int, help="ID of the server to export")
    p.add_argument("--out", type=Path, default=Path("archive"),
                   help="Output directory; the database is <out>/<guild_id>.db")
    p.add_argument("--channels", type=int, nargs="+", default=[],
                   help="Only export messages from these channel IDs (separate by a space)")
    p.add_argument("--limit", type=positive_int, default=None, metavar="N",
                   help="Archive at most N messages per channel, oldest first (counting "
                        "already archived ones). Combine with --channels to cap one channel.")
    p.add_argument("--checkpoint-every", type=int, default=200,
                   help="Messages per transaction/checkpoint (default 200)")
    p.add_argument("--fresh", action="store_true",
                   help="Delete and re-export already archived messages of the selected channels")
    p.add_argument("--list-guilds", action="store_true",
                   help="List servers the bot is in, then exit")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args()


async def amain(args: argparse.Namespace) -> int:
    token = os.environ.get("DISCORD_BOT_TOKEN") or args.token
    if not token:
        log.error("No token. Set DISCORD_BOT_TOKEN or pass --token.")
        return 2
    if not args.list_guilds and not args.guild_id:
        log.error("--guild-id is required (or use --list-guilds).")
        return 2

    # REST only: login() without connect() never opens a gateway connection, so
    # intents have no effect. guilds=True (not privileged) just silences
    # discord.py's "Guilds intent seems to be disabled" warning.
    client = discord.Client(intents=discord.Intents(guilds=True))
    try:
        await client.login(token)
    except discord.LoginFailure:
        log.error("Login failed: invalid bot token.")
        return 1

    archive: Optional[Archive] = None
    try:
        if args.list_guilds:
            async for g in client.fetch_guilds(limit=None):
                print(f"{g.id}\t{g.name}")
            return 0

        try:
            guild = await client.fetch_guild(args.guild_id, with_counts=True)
        except (discord.NotFound, discord.Forbidden):
            log.error("Bot cannot see guild %s. Is it invited to that server?", args.guild_id)
            return 1

        archive = Archive(args.out / f"{guild.id}.db")
        exporter = Exporter(guild, archive, set(args.channels),
                            max(1, args.checkpoint_every), args.fresh, args.limit)
        await exporter.run()
        return 0
    finally:
        if archive:
            archive.close()
        await client.close()


def main() -> None:
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    if not args.verbose:
        logging.getLogger("discord").setLevel(logging.WARNING)
    try:
        sys.exit(asyncio.run(amain(args)))
    except KeyboardInterrupt:
        log.warning("Interrupted. Progress was committed; rerun the same command to resume.")
        sys.exit(130)


if __name__ == "__main__":
    main()
