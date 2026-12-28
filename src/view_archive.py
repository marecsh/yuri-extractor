#!/usr/bin/env python3
"""
view_archive.py: browse an archive in your web browser, in a minimal Discord-like UI.

    python src/view_archive.py archive/123456789012345678.db
    python src/view_archive.py archive/123.db --port 8080 --open
    python src/view_archive.py archive/123.db --host 0.0.0.0 --password hunter2   # share on your LAN

What you get: the server icon and channel list (categories, threads, forum posts), messages
with avatars, replies, markdown, embeds, attachments (images, video, audio players, files),
stickers, reactions, pins, a member list and search. It is strictly read-only.

How it works: a small standard-library HTTP server that reads the SQLite database (opened
read-only) and the downloaded media folder next to it, and serves the static page in
``src/viewer/``. Nothing is written, nothing is uploaded, and the page needs no internet
(except for remote images in embeds and for media you did not download; use ``--offline`` to
block those).

Security notes
* It binds to 127.0.0.1 by default. The archive contains private messages: only use
  ``--host 0.0.0.0`` on a network you trust, and then set ``--password``.
* Attachments are served with ``nosniff`` and a sandboxing CSP; anything that is not an
  image/audio/video is forced to download, so a malicious .html/.svg uploaded to your server
  cannot run scripts inside the viewer.

Standard library only. Requires an archive of schema version 2 or newer (run extract_yuri.py
once on an older archive to migrate it).
"""
from __future__ import annotations

import argparse
import base64
import hmac
import json
import logging
import mimetypes
import os
import re
import sqlite3
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import parse_qs, quote, unquote, urlparse

import search_index

log = logging.getLogger("viewer")

VIEWER_DIR = Path(__file__).with_name("viewer")
STATIC_FILES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "markdown.js": "text/javascript; charset=utf-8",
    "search.js": "text/javascript; charset=utf-8",
    "theme.js": "text/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
}
MIN_SCHEMA = 2
VIEW_CHANNEL = 1 << 10
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
MENTION_USER_RE = re.compile(r"<@!?(\d+)>")
MENTION_ROLE_RE = re.compile(r"<@&(\d+)>")
MENTION_CHANNEL_RE = re.compile(r"<#(\d+)>")
LISTED_CHANNEL_TYPES = {"text", "news", "forum", "media"}
CDN = "https://cdn.discordapp.com"
_IMAGE = ("png", "jpg", "jpeg", "gif", "webp", "avif", "bmp")
_VIDEO = ("mp4", "webm", "mov", "m4v", "ogv")
_AUDIO = ("mp3", "wav", "ogg", "oga", "m4a", "flac", "opus", "aac")


def _media_condition(prefix: str, extensions: tuple) -> str:
    by_name = " OR ".join(f"a.filename LIKE '%.{e}'" for e in extensions)
    return (f"(COALESCE(a.content_type, '') LIKE '{prefix}/%' "
            f"OR (a.content_type IS NULL AND ({by_name})))")


GALLERY_KINDS = {
    "image": f"({_media_condition('image', _IMAGE)} AND COALESCE(a.content_type, '') NOT LIKE 'image/svg%')",
    "video": _media_condition("video", _VIDEO),
    "audio": _media_condition("audio", _AUDIO),
}


class ArchiveError(Exception):
    """The database is missing, not an archive, or too old."""


class NotFound(Exception):
    pass


class BadRequest(Exception):
    pass


def sid(value: Any) -> Optional[str]:
    """Snowflakes go out as strings: JavaScript numbers lose precision above 2**53."""
    return None if value is None else str(value)


def hex_color(value: Optional[int]) -> Optional[str]:
    return f"#{value:06x}" if value else None


def parse_json(value: Optional[str], default: Any = None) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except ValueError:
        return default


def like_pattern(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def snowflake_arg(value: Optional[str], name: str) -> Optional[int]:
    if value in (None, ""):
        return None
    if not re.fullmatch(r"\d{1,20}", value):
        raise BadRequest(f"{name} must be a number")
    number = int(value)
    if number >= 2**63:
        raise BadRequest(f"{name} is out of range")
    return number


# --------------------------------------------------------------------------- #
# Reading the archive
# --------------------------------------------------------------------------- #
class ArchiveReader:
    """Read-only view of an archive database. Safe to use from several threads."""

    def __init__(self, db_path: Path, media_dir: Optional[Path] = None, offline: bool = False):
        self.db_path = Path(db_path)
        if not self.db_path.is_file():
            raise ArchiveError(f"No such file: {self.db_path}")
        self.media_dir = Path(media_dir) if media_dir else self.db_path.with_name(
            f"{self.db_path.stem}_media")
        self.offline = offline
        self._local = threading.local()
        try:
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            has_messages = self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone()
        except sqlite3.DatabaseError as exc:
            raise ArchiveError(f"{self.db_path} is not a SQLite database: {exc}") from exc
        if not has_messages:
            raise ArchiveError(f"{self.db_path} is not an archive made by extract_yuri.py")
        if version < MIN_SCHEMA:
            raise ArchiveError(
                f"{self.db_path} uses schema v{version}; run extract_yuri.py once on it to "
                f"upgrade it to v{MIN_SCHEMA}.")
        self._guild_id: Optional[int] = None
        self.has_search_index = self._usable_search_index()

    def _usable_search_index(self) -> bool:
        try:
            self.db.execute(f"SELECT rowid FROM {search_index.TABLE} LIMIT 0")
        except sqlite3.OperationalError:     # no index, or this SQLite cannot read it
            return False
        return True

    # -- connections ---------------------------------------------------------- #
    @property
    def db(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(f"{self.db_path.resolve().as_uri()}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def one(self, sql: str, params: Iterable = ()) -> Optional[sqlite3.Row]:
        return self.db.execute(sql, tuple(params)).fetchone()

    def all(self, sql: str, params: Iterable = ()) -> list[sqlite3.Row]:
        return self.db.execute(sql, tuple(params)).fetchall()

    # -- guild ------------------------------------------------------------------ #
    def guild(self) -> dict:
        g = self.one("SELECT * FROM guild")
        if g is None:
            raise ArchiveError("The archive has no server information (guild table is empty).")
        self._guild_id = g["id"]
        has_icon = self.one("SELECT 1 FROM guild_assets WHERE kind='icon'") is not None
        counts = {
            "messages": self.one("SELECT COUNT(*) FROM messages")[0],
            "threads": self.one("SELECT COUNT(*) FROM threads")[0],
            "members": self.one("SELECT COUNT(*) FROM members")[0],
        }
        return {
            "id": sid(g["id"]), "name": g["name"], "description": g["description"],
            "icon": "/api/guild/icon" if has_icon else None,
            "banner_url": g["banner_url"] if not self.offline else None,
            "has_media": self.media_dir.is_dir(), "offline": self.offline,
            "has_members": counts["members"] > 0, "counts": counts,
            "default_channel_id": self._default_channel(g),
            "emoji_files": self._emoji_files(),
        }

    def _emoji_files(self) -> dict:
        """Downloaded custom emojis: id -> /media/<sha>, so message text can use local copies."""
        return {
            sid(r["id"]): self._media_url(r["sha"]) for r in self.all(
            """SELECT e.id, i.sha256 AS sha FROM emojis e JOIN media_items i
               ON i.kind='emoji' AND i.ref = CAST(e.id AS TEXT) AND i.status='ok'""")
        }

    def _default_channel(self, g: sqlite3.Row) -> Optional[str]:
        for cid in (g["system_channel_id"], g["rules_channel_id"]):
            if cid and self.one("SELECT 1 FROM messages WHERE channel_id=? LIMIT 1", (cid,)):
                return sid(cid)
        row = self.one("""SELECT channel_id FROM messages GROUP BY channel_id
                          ORDER BY COUNT(*) DESC LIMIT 1""")
        return sid(row[0]) if row else None

    def guild_icon(self) -> Optional[tuple[bytes, str]]:
        row = self.one("SELECT data, content_type FROM guild_assets WHERE kind='icon'")
        return (bytes(row["data"]), row["content_type"]) if row else None

    # -- channel tree ------------------------------------------------------------ #
    def channels(self) -> dict:
        g = self.one("SELECT id FROM guild")
        guild_id = g["id"] if g else 0
        state = {r["channel_id"]: r for r in self.all("SELECT * FROM export_state")}
        private = {r["channel_id"] for r in self.all(
            "SELECT channel_id, deny FROM channel_overwrites WHERE target_type='role' AND target_id=?",
            (guild_id,)) if int(r["deny"] or 0) & VIEW_CHANNEL}

        threads_by_parent: dict[int, list[dict]] = {}
        tag_names: dict[int, dict[int, str]] = {}
        for c in self.all("SELECT id, available_tags FROM channels WHERE available_tags IS NOT NULL"):
            tag_names[c["id"]] = {int(t["id"]): t["name"] for t in parse_json(c["available_tags"], [])}
        for t in self.all("SELECT * FROM threads ORDER BY id DESC"):
            st = state.get(t["id"])
            names = tag_names.get(t["parent_id"], {})
            threads_by_parent.setdefault(t["parent_id"], []).append({
                "id": sid(t["id"]), "name": t["name"], "parent_id": sid(t["parent_id"]),
                "archived": bool(t["archived"]), "locked": bool(t["locked"]),
                "created_at": t["created_at"],
                "message_count": st["message_count"] if st else 0,
                "tags": [names.get(int(i), str(i)) for i in parse_json(t["applied_tags"], [])],
            })

        categories, channels = [], []
        for c in self.all("SELECT * FROM channels ORDER BY position, id"):
            if c["type"] == "category":
                categories.append({"id": sid(c["id"]), "name": c["name"], "position": c["position"]})
                continue
            st = state.get(c["id"])
            count = st["message_count"] if st else 0
            threads = threads_by_parent.get(c["id"], [])
            if c["type"] not in LISTED_CHANNEL_TYPES and not count:
                continue                      # voice/stage channels with nothing to show
            channels.append({
                "id": sid(c["id"]), "name": c["name"], "type": c["type"],
                "category_id": sid(c["category_id"]), "position": c["position"],
                "topic": c["topic"], "nsfw": bool(c["nsfw"]), "private": c["id"] in private,
                "message_count": count, "status": st["status"] if st else None,
                "threads": threads,
            })
        return {"categories": categories, "channels": channels}

    # -- messages ----------------------------------------------------------------- #
    _MESSAGE_SELECT = """
        SELECT m.*, (SELECT i.sha256 FROM media_items i WHERE i.kind='avatar'
                     AND i.ref = m.author_avatar_hash AND i.status='ok') AS avatar_sha
        FROM messages m"""

    def messages(self, channel_id: int, before: Optional[int] = None, after: Optional[int] = None,
                 around: Optional[int] = None, limit: int = 50, pinned: bool = False) -> dict:
        limit = max(1, min(int(limit), 100))
        known = self.one("SELECT 1 FROM messages WHERE channel_id=? LIMIT 1", (channel_id,))
        if known is None and not self._channel_exists(channel_id):
            raise NotFound(f"Unknown channel {channel_id}")
        sel = self._MESSAGE_SELECT
        if pinned:
            rows = self.all(f"{sel} WHERE m.channel_id=? AND m.pinned=1 ORDER BY m.id DESC LIMIT 100",
                            (channel_id,))
            has_before = has_after = False
            rows = rows[::-1]
        elif around is not None and self.one(
                "SELECT 1 FROM messages WHERE id=? AND channel_id=?", (around, channel_id)):
            half = limit // 2                      # the target + `half` older, the rest newer
            n_newer = limit - half - 1
            older = self.all(f"{sel} WHERE m.channel_id=? AND m.id<=? ORDER BY m.id DESC LIMIT ?",
                             (channel_id, around, half + 2))
            newer = self.all(f"{sel} WHERE m.channel_id=? AND m.id>? ORDER BY m.id ASC LIMIT ?",
                             (channel_id, around, n_newer + 1))
            has_before, has_after = len(older) > half + 1, len(newer) > n_newer
            rows = older[:half + 1][::-1] + newer[:n_newer]
        elif before is not None:
            rows = self.all(f"{sel} WHERE m.channel_id=? AND m.id<? ORDER BY m.id DESC LIMIT ?",
                            (channel_id, before, limit + 1))
            has_before, has_after = len(rows) > limit, True
            rows = rows[:limit][::-1]
        elif after is not None:
            rows = self.all(f"{sel} WHERE m.channel_id=? AND m.id>? ORDER BY m.id ASC LIMIT ?",
                            (channel_id, after, limit + 1))
            has_before, has_after = True, len(rows) > limit
            rows = rows[:limit]
        else:
            rows = self.all(f"{sel} WHERE m.channel_id=? ORDER BY m.id DESC LIMIT ?",
                            (channel_id, limit + 1))
            has_before, has_after = len(rows) > limit, False
            rows = rows[:limit][::-1]
        out = self._serialize(rows)
        out.update(has_before=has_before, has_after=has_after)
        return out

    def first_message_from(self, channel_id: int, start: int) -> dict:
        """The first message at or after snowflake `start`, else the newest one."""
        row = (self.one("SELECT id FROM messages WHERE channel_id=? AND id>=? ORDER BY id LIMIT 1",
                        (channel_id, start))
               or self.one("SELECT id FROM messages WHERE channel_id=? ORDER BY id DESC LIMIT 1",
                           (channel_id,)))
        if row is None and not self._channel_exists(channel_id):
            raise NotFound(f"Unknown channel {channel_id}")
        return {"message_id": sid(row["id"]) if row else None}

    def gallery(self, channel_id: int, kind: str = "", before: Optional[int] = None,
                limit: int = 60) -> dict:
        """Images, video and audio of a channel, newest first. A forum includes its posts."""
        if kind and kind not in GALLERY_KINDS:
            raise BadRequest("kind must be image, video or audio")
        if not self._channel_exists(channel_id) and self.one(
                "SELECT 1 FROM messages WHERE channel_id=? LIMIT 1", (channel_id,)) is None:
            raise NotFound(f"Unknown channel {channel_id}")
        limit = max(1, min(int(limit), 100))
        wanted = [kind] if kind else list(GALLERY_KINDS)
        where = [f"(m.channel_id = ? OR m.channel_id IN (SELECT t.id FROM threads t "
                 f"JOIN channels c ON c.id = t.parent_id "
                 f"WHERE c.id = ? AND c.type IN ('forum', 'media')))",
                 "(" + " OR ".join(GALLERY_KINDS[k] for k in wanted) + ")"]
        params: list = [channel_id, channel_id]
        if before is not None:
            where.append("a.id < ?")
            params.append(before)
        cases = " ".join(f"WHEN {GALLERY_KINDS[k]} THEN '{k}'" for k in GALLERY_KINDS)
        rows = self.all(
            f"""SELECT a.id, a.message_id, m.channel_id, a.filename, a.url, a.spoiler,
                       CASE {cases} END AS kind,
                       (SELECT i.sha256 FROM media_items i WHERE i.kind='attachment'
                        AND i.ref = CAST(a.id AS TEXT) AND i.status='ok') AS sha
                FROM attachments a JOIN messages m ON m.id = a.message_id
                WHERE {' AND '.join(where)} ORDER BY a.id DESC LIMIT ?""", (*params, limit + 1))
        items = [{
            "id": sid(r["id"]), "message_id": sid(r["message_id"]), "channel_id": sid(r["channel_id"]),
            "filename": r["filename"], "kind": r["kind"], "spoiler": bool(r["spoiler"]),
            "file": self._media_url(r["sha"]), "url": self._remote(r["url"]),
        } for r in rows[:limit]]
        return {"items": items, "has_more": len(rows) > limit}

    def _channel_exists(self, channel_id: int) -> bool:
        return bool(self.one("SELECT 1 FROM channels WHERE id=? UNION SELECT 1 FROM threads WHERE id=?",
                             (channel_id, channel_id)))

    def search(self, q: str = "", channel_id: Optional[int] = None, author: str = "",
               has: str = "", before: Optional[int] = None, limit: int = 25,
               mentions: str = "", min_id: Optional[int] = None, max_id: Optional[int] = None) -> dict:
        q, author, mentions = q.strip(), author.strip(), mentions.strip()
        if not (q or author or has or mentions or channel_id is not None
                or min_id is not None or max_id is not None):
            raise BadRequest("Give a search term or a filter")
        if has and has not in ("attachment", "image", "video", "audio", "embed", "link", "pinned"):
            raise BadRequest("has must be attachment, image, video, audio, embed, link or pinned")
        limit = max(1, min(int(limit), 50))
        where, params = [], []
        if q and self.has_search_index and len(q) >= search_index.MIN_QUERY:
            where.append(f"m.id IN (SELECT rowid FROM {search_index.TABLE} "
                         f"WHERE {search_index.TABLE} MATCH ?)")
            params.append(search_index.match_query(q))
        elif q:
            where.append("m.content LIKE ? ESCAPE '\\'")
            params.append(like_pattern(q))
        if author:
            where.append("m.author_name LIKE ? ESCAPE '\\'")
            params.append(like_pattern(author))
        if channel_id is not None:
            where.append("m.channel_id = ?")
            params.append(channel_id)
        if before is not None:
            where.append("m.id < ?")
            params.append(before)
        if min_id is not None:
            where.append("m.id >= ?")
            params.append(min_id)
        if max_id is not None:
            where.append("m.id < ?")
            params.append(max_id)
        if mentions:
            where.append(
                "EXISTS (SELECT 1 FROM message_mentions mm JOIN users u ON u.id = mm.target_id "
                "LEFT JOIN members mb ON mb.user_id = u.id "
                "WHERE mm.message_id = m.id AND mm.kind = 'user' AND (u.name LIKE ? ESCAPE '\\' "
                "OR u.global_name LIKE ? ESCAPE '\\' OR mb.nick LIKE ? ESCAPE '\\'))")
            params += [like_pattern(mentions)] * 3
        att = "EXISTS (SELECT 1 FROM attachments a WHERE a.message_id = m.id{})"
        where.append({
            "": "1", "attachment": att.format(""),
            "image": att.format(" AND a.content_type LIKE 'image/%'"),
            "video": att.format(" AND a.content_type LIKE 'video/%'"),
            "audio": att.format(" AND a.content_type LIKE 'audio/%'"),
            "embed": "m.embeds IS NOT NULL", "link": "m.content LIKE '%http%'",
            "pinned": "m.pinned = 1"}[has])
        rows = self.all(f"{self._MESSAGE_SELECT} WHERE {' AND '.join(where)} "
                        f"ORDER BY m.id DESC LIMIT ?", (*params, limit + 1))
        has_more = len(rows) > limit
        out = self._serialize(rows[:limit])
        names = self._channel_names({int(m["channel_id"]) for m in out["messages"]})
        for m in out["messages"]:
            m["channel_name"] = names.get(int(m["channel_id"]), "unknown")
        out["has_more"] = has_more
        return out

    def authors(self) -> dict:
        """Names that have posted, busiest first: the suggestions for from: and mentions:."""
        rows = self.all("SELECT author_name AS name FROM messages GROUP BY author_name "
                        "ORDER BY COUNT(*) DESC, author_name")
        return {"authors": [{"name": r["name"]} for r in rows]}

    def _channel_names(self, ids: set[int]) -> dict[int, str]:
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        names = {r["id"]: r["name"] for r in self.all(
            f"SELECT id, name FROM channels WHERE id IN ({marks})", tuple(ids))}
        names.update({r["id"]: r["name"] for r in self.all(
            f"SELECT id, name FROM threads WHERE id IN ({marks})", tuple(ids))})
        return names

    # -- serialising messages with everything they point at ------------------------- #
    def _in(self, sql: str, ids: Iterable[int]) -> list[sqlite3.Row]:
        ids = list(ids)
        if not ids:
            return []
        return self.all(sql.replace("{marks}", ",".join("?" * len(ids))), ids)

    def _media_url(self, sha: Optional[str]) -> Optional[str]:
        return f"/media/{sha}" if sha else None

    def _remote(self, url: Optional[str]) -> Optional[str]:
        return None if self.offline else url

    def _serialize(self, rows: list[sqlite3.Row]) -> dict:
        ids = [r["id"] for r in rows]
        attachments: dict[int, list] = {}
        for a in self._in("""SELECT a.*, (SELECT i.sha256 FROM media_items i WHERE i.kind='attachment'
                             AND i.ref = CAST(a.id AS TEXT) AND i.status='ok') AS sha
                             FROM attachments a WHERE a.message_id IN ({marks}) ORDER BY a.id""", ids):
            attachments.setdefault(a["message_id"], []).append({
                "id": sid(a["id"]), "filename": a["filename"], "size": a["size"],
                "content_type": a["content_type"], "width": a["width"], "height": a["height"],
                "description": a["description"], "spoiler": bool(a["spoiler"]),
                "file": self._media_url(a["sha"]), "url": self._remote(a["url"]),
            })
        stickers: dict[int, list] = {}
        for s in self._in("""SELECT s.*, (SELECT i.sha256 FROM media_items i WHERE i.kind='sticker'
                             AND i.ref = CAST(s.sticker_id AS TEXT) AND i.status='ok') AS sha
                             FROM message_stickers s WHERE s.message_id IN ({marks})""", ids):
            stickers.setdefault(s["message_id"], []).append({
                "id": sid(s["sticker_id"]), "name": s["name"], "format": s["format"],
                "file": self._media_url(s["sha"]),
                "url": self._remote(f"https://media.discordapp.net/stickers/{s['sticker_id']}.png"),
            })
        reactions = self._reactions(ids)

        # mentions, resolved to names for the whole batch
        user_ids, role_ids, channel_ids = set(), set(), set()
        for m in self._in("SELECT * FROM message_mentions WHERE message_id IN ({marks})", ids):
            {"user": user_ids, "role": role_ids, "channel": channel_ids}[m["kind"]].add(m["target_id"])
        for r in rows:
            text = r["content"] or ""
            user_ids.update(int(x) for x in MENTION_USER_RE.findall(text))
            role_ids.update(int(x) for x in MENTION_ROLE_RE.findall(text))
            channel_ids.update(int(x) for x in MENTION_CHANNEL_RE.findall(text))
        refs = self._references(rows)
        author_ids = {r["author_id"] for r in rows if r["webhook_id"] is None}
        colors = self._author_colors(author_ids)

        out = []
        for r in rows:
            ref = None
            if r["ref_message_id"]:
                ref = refs.get(r["ref_message_id"]) or {
                    "message_id": sid(r["ref_message_id"]), "found": False,
                    "forward": r["ref_type"] == "forward"}
            avatar = self._media_url(r["avatar_sha"]) or self._remote(r["author_avatar_url"])
            out.append({
                "id": sid(r["id"]), "channel_id": sid(r["channel_id"]), "type": r["type"],
                "created_at": r["created_at"], "edited_at": r["edited_at"],
                "author": {"id": sid(r["author_id"]), "name": r["author_name"],
                           "bot": bool(r["author_bot"]), "webhook": r["webhook_id"] is not None,
                           "avatar": avatar, "color": colors.get(r["author_id"])},
                "content": r["content"], "system_content": r["system_content"],
                "pinned": bool(r["pinned"]), "mention_everyone": bool(r["mention_everyone"]),
                "reference": ref, "attachments": attachments.get(r["id"], []),
                "embeds": self._embeds(parse_json(r["embeds"], [])),
                "stickers": stickers.get(r["id"], []), "reactions": reactions.get(r["id"], []),
                "forwarded": parse_json(r["forwarded_snapshots"]),
            })
        return {"messages": out, "mentions": self._mention_names(user_ids, role_ids, channel_ids)}

    def _embeds(self, embeds: list) -> list:
        if not self.offline:
            return embeds
        for e in embeds:      # offline: remove remote media so nothing is requested
            for key in ("image", "thumbnail", "video"):
                e.pop(key, None)
            if isinstance(e.get("author"), dict):
                e["author"].pop("icon_url", None)
            if isinstance(e.get("footer"), dict):
                e["footer"].pop("icon_url", None)
        return embeds

    def _emoji_source(self, emoji_id: int, animated: bool) -> dict:
        row = self.one("""SELECT (SELECT i.sha256 FROM media_items i WHERE i.kind='emoji'
                          AND i.ref = CAST(e.id AS TEXT) AND i.status='ok') AS sha
                          FROM emojis e WHERE e.id=?""", (emoji_id,))
        local = self._media_url(row["sha"]) if row else None
        remote = self._remote(f"{CDN}/emojis/{emoji_id}.{'gif' if animated else 'png'}")
        return {"file": local, "url": remote}

    def _reactions(self, ids: list[int]) -> dict[int, list]:
        by_msg: dict[int, list] = {}
        users: dict[tuple, list] = {}
        for u in self._in("""SELECT ru.message_id, ru.emoji_key,
                             COALESCE(mb.nick, us.global_name, us.name) AS name
                             FROM reaction_users ru JOIN users us ON us.id = ru.user_id
                             LEFT JOIN members mb ON mb.user_id = us.id
                             WHERE ru.message_id IN ({marks}) ORDER BY us.name""", ids):
            users.setdefault((u["message_id"], u["emoji_key"]), []).append(u["name"])
        for r in self._in("""SELECT * FROM message_reactions WHERE message_id IN ({marks})
                             ORDER BY message_id, count DESC, emoji_key""", ids):
            item = {"key": r["emoji_key"], "name": r["emoji_name"], "count": r["count"],
                    "me": bool(r["me"]), "emoji_id": sid(r["emoji_id"]),
                    "animated": bool(r["animated"]), "file": None, "url": None,
                    "users": users.get((r["message_id"], r["emoji_key"]), [])[:12]}
            if r["emoji_id"]:
                item.update(self._emoji_source(r["emoji_id"], bool(r["animated"])))
            by_msg.setdefault(r["message_id"], []).append(item)
        return by_msg

    def _references(self, rows: list[sqlite3.Row]) -> dict[int, dict]:
        wanted = {r["ref_message_id"] for r in rows if r["ref_message_id"]}
        out: dict[int, dict] = {}
        for t in self._in("""SELECT t.id, t.channel_id, t.author_id, t.author_name, t.content,
                             t.author_avatar_url, t.webhook_id,
                             (SELECT i.sha256 FROM media_items i WHERE i.kind='avatar'
                              AND i.ref = t.author_avatar_hash AND i.status='ok') AS avatar_sha,
                             EXISTS (SELECT 1 FROM attachments a WHERE a.message_id = t.id) AS has_att
                             FROM messages t WHERE t.id IN ({marks})""", wanted):
            snippet = " ".join((t["content"] or "").split())
            out[t["id"]] = {
                "message_id": sid(t["id"]), "channel_id": sid(t["channel_id"]), "found": True,
                "author": t["author_name"], "author_id": sid(t["author_id"]),
                "avatar": self._media_url(t["avatar_sha"]) or self._remote(t["author_avatar_url"]),
                "snippet": snippet[:140], "has_attachment": bool(t["has_att"]),
            }
        return out

    def _author_colors(self, user_ids: set[int]) -> dict[int, str]:
        colors: dict[int, str] = {}
        for r in self._in("""SELECT mr.user_id, r.color FROM member_roles mr
                             JOIN roles r ON r.id = mr.role_id
                             WHERE mr.user_id IN ({marks}) AND r.color != 0
                             ORDER BY r.position DESC""", user_ids):
            colors.setdefault(r["user_id"], hex_color(r["color"]))
        return colors

    def _mention_names(self, users: set[int], roles: set[int], channels: set[int]) -> dict:
        user_map = {sid(r["id"]): r["name"] for r in self._in(
            """SELECT u.id, COALESCE(mb.nick, u.global_name, u.name) AS name FROM users u
               LEFT JOIN members mb ON mb.user_id = u.id WHERE u.id IN ({marks})""", users)}
        role_map = {sid(r["id"]): {"name": r["name"], "color": hex_color(r["color"])}
                    for r in self._in("SELECT id, name, color FROM roles WHERE id IN ({marks})", roles)}
        channel_map = {sid(k): v for k, v in self._channel_names(channels).items()}
        return {"users": user_map, "roles": role_map, "channels": channel_map}

    # -- members -------------------------------------------------------------------------- #
    def members(self) -> dict:
        roles = {r["id"]: r for r in self.all("SELECT * FROM roles")}
        member_roles: dict[int, list[int]] = {}
        for r in self.all("SELECT user_id, role_id FROM member_roles"):
            member_roles.setdefault(r["user_id"], []).append(r["role_id"])
        groups: dict[Optional[int], list[dict]] = {}
        for m in self.all("""SELECT m.user_id, m.nick, u.name, u.global_name, u.bot, u.avatar_hash,
                             u.avatar_url,
                             (SELECT i.sha256 FROM media_items i WHERE i.kind='avatar'
                              AND i.ref = u.avatar_hash AND i.status='ok') AS avatar_sha
                             FROM members m JOIN users u ON u.id = m.user_id"""):
            mine = [roles[i] for i in member_roles.get(m["user_id"], []) if i in roles]
            mine.sort(key=lambda r: -r["position"])
            hoisted = next((r["id"] for r in mine if r["hoist"]), None)
            color = next((hex_color(r["color"]) for r in mine if r["color"]), None)
            groups.setdefault(hoisted, []).append({
                "id": sid(m["user_id"]), "name": m["nick"] or m["global_name"] or m["name"],
                "bot": bool(m["bot"]), "color": color,
                "avatar": self._media_url(m["avatar_sha"]) or self._remote(m["avatar_url"]),
            })
        ordered = sorted((k for k in groups if k is not None), key=lambda k: -roles[k]["position"])
        out = [{"id": sid(k), "name": roles[k]["name"], "color": hex_color(roles[k]["color"]),
                "members": sorted(groups[k], key=lambda x: x["name"].lower())} for k in ordered]
        if None in groups:
            out.append({"id": None, "name": "Members",  "color": None,
                        "members": sorted(groups[None], key=lambda x: x["name"].lower())})
        return {"groups": out}

    # -- media ------------------------------------------------------------------------------- #
    def media_file(self, sha: str) -> tuple[Path, str]:
        if not SHA_RE.match(sha):
            raise NotFound("bad media id")
        row = self.one("SELECT path, content_type FROM media_files WHERE sha256=?", (sha,))
        if row is None:
            raise NotFound("unknown media")
        root = self.media_dir.resolve()
        path = (root / row["path"]).resolve()
        if root not in path.parents or not path.is_file():      # never leave the media folder
            raise NotFound("file missing")
        ctype = row["content_type"] or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return path, ctype.split(";")[0].strip().lower()


def inline_safe(content_type: str) -> bool:
    """Types a browser may display in place. Everything else is forced to download."""
    if content_type == "image/svg+xml":
        return False
    return content_type.startswith(("image/", "audio/", "video/"))


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def csp(offline: bool) -> str:
    remote = "" if offline else " https:"
    return ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            f"img-src 'self' data:{remote}; media-src 'self'{remote}; connect-src 'self'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def parse_range(header: str, size: int) -> Optional[tuple[int, int]]:
    """'bytes=a-b' -> (start, end) inclusive, or None when unsatisfiable."""
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not m or (m.group(1) == "" and m.group(2) == ""):
        return None
    if m.group(1) == "":                       # suffix: last N bytes
        n = int(m.group(2))
        return (max(size - n, 0), size - 1) if n else None
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else size - 1
    if start >= size or end < start:
        return None
    return start, min(end, size - 1)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "archive-viewer"
    reader: ArchiveReader
    password: Optional[str] = None

    # -- plumbing ---------------------------------------------------------------------- #
    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _headers(self, status: int, ctype: str, length: int, extra: Optional[dict] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _send(self, status: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
        self._headers(status, ctype, len(body), extra)
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data: Any, status: int = 200) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", {"Cache-Control": "no-cache"})

    def _error(self, status: int, message: str) -> None:
        self._json({"error": message}, status)

    def _authorised(self) -> bool:
        if not self.password:
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                given = base64.b64decode(header[6:]).decode("utf-8").partition(":")[2]
            except (ValueError, UnicodeDecodeError):
                given = ""
            if hmac.compare_digest(given.encode(), self.password.encode()):
                return True
        self._send(401, b"Password required", "text/plain; charset=utf-8",
                   {"WWW-Authenticate": 'Basic realm="archive", charset="UTF-8"'})
        return False

    # -- routing --------------------------------------------------------------------------- #
    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        try:
            if not self._authorised():
                return
            url = urlparse(self.path)
            path, query = url.path, parse_qs(url.query)
            q = lambda name, default="": query.get(name, [default])[0]   # noqa: E731
            if path == "/":
                return self._static("index.html")
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])
            if path == "/favicon.ico":
                return self._send(204, b"", "image/x-icon")
            if path.startswith("/media/"):
                return self._media(path[len("/media/"):])
            if path.startswith("/api/"):
                return self._api(path[len("/api/"):], q)
            self._error(404, "Not found")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:                      # noqa: BLE001 - never kill the server thread
            log.exception("Unhandled error for %s", self.path)
            try:
                self._error(500, "Internal error")
            except OSError:
                pass

    def _api(self, route: str, q) -> None:
        r = self.reader
        try:
            if route == "guild":
                return self._json(r.guild())
            if route == "guild/icon":
                icon = r.guild_icon()
                if icon is None:
                    return self._error(404, "No icon")
                return self._send(200, icon[0], icon[1], {"Cache-Control": "max-age=3600"})
            if route == "channels":
                return self._json(r.channels())
            if route == "members":
                return self._json(r.members())
            if route == "search":
                return self._json(r.search(
                    q("q"), snowflake_arg(q("channel_id"), "channel_id"), q("author"), q("has"),
                    snowflake_arg(q("before"), "before"), int(q("limit", "25") or 25),
                    q("mentions"), snowflake_arg(q("min_id"), "min_id"),
                    snowflake_arg(q("max_id"), "max_id")))
            if route == "authors":
                return self._json(r.authors())
            m = re.fullmatch(r"channels/(\d+)/messages", route)
            if m:
                return self._json(r.messages(
                    int(m.group(1)), snowflake_arg(q("before"), "before"),
                    snowflake_arg(q("after"), "after"), snowflake_arg(q("around"), "around"),
                    int(q("limit", "50") or 50), q("pinned") == "1"))
            m = re.fullmatch(r"channels/(\d+)/media", route)
            if m:
                return self._json(r.gallery(
                    int(m.group(1)), q("kind"), snowflake_arg(q("before"), "before"),
                    int(q("limit", "60") or 60)))
            m = re.fullmatch(r"channels/(\d+)/jump", route)
            if m:
                start = snowflake_arg(q("from"), "from")
                if start is None:
                    raise BadRequest("from is required")
                return self._json(r.first_message_from(int(m.group(1)), start))
            self._error(404, "Unknown API route")
        except BadRequest as exc:
            self._error(400, str(exc))
        except NotFound as exc:
            self._error(404, str(exc))
        except ValueError:
            self._error(400, "Invalid number")

    def _static(self, name: str) -> None:
        ctype = STATIC_FILES.get(name)
        file = VIEWER_DIR / name
        if ctype is None or not file.is_file():
            return self._error(404, "Not found")
        extra = {"Cache-Control": "no-cache"}
        if name == "index.html":
            extra["Content-Security-Policy"] = csp(self.reader.offline)
        self._send(200, file.read_bytes(), ctype, extra)

    def _media(self, sha: str) -> None:
        try:
            path, ctype = self.reader.media_file(unquote(sha))
        except NotFound as exc:
            return self._error(404, str(exc))
        size = path.stat().st_size
        extra = {
            "Accept-Ranges": "bytes", "Cache-Control": "private, max-age=31536000, immutable",
            # A hostile upload must not be able to run script on this origin.
            "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'; "
                                       "media-src 'self'; img-src 'self'",
            "Cross-Origin-Resource-Policy": "same-origin",
        }
        if not inline_safe(ctype):
            ctype = "application/octet-stream"
            extra["Content-Disposition"] = "attachment"
        status, start, end = 200, 0, size - 1
        rng = self.headers.get("Range")
        if rng:
            parsed = parse_range(rng, size)
            if parsed is None:
                return self._send(416, b"", "text/plain", {"Content-Range": f"bytes */{size}"})
            (start, end), status = parsed, 206
            extra["Content-Range"] = f"bytes {start}-{end}/{size}"
        length = end - start + 1
        self._headers(status, ctype, length, extra)
        if self.command == "HEAD":
            return
        with open(path, "rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)


class ViewerServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        """Browsers reset idle keep-alive connections all the time (reload, closed tab):
        that is normal, not an error worth a stack trace."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            log.debug("Connection from %s ended: %s", client_address[0], exc)
            return
        super().handle_error(request, client_address)


def make_server(reader: ArchiveReader, host: str = "127.0.0.1", port: int = 8000,
                password: Optional[str] = None) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"reader": reader, "password": password})
    return ViewerServer((host, port), handler)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Browse an archive in your web browser.")
    p.add_argument("database", type=Path, help="path to <guild_id>.db")
    p.add_argument("--host", default="127.0.0.1",
                   help="address to listen on (default 127.0.0.1: this computer only)")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--password", default=os.environ.get("VIEWER_PASSWORD"),
                   help="require this password (any username); also read from VIEWER_PASSWORD")
    p.add_argument("--media-dir", type=Path, help="media folder (default: <db name>_media next to the db)")
    p.add_argument("--offline", action="store_true",
                   help="never load anything from the internet (no remote embed images, avatars or emojis)")
    p.add_argument("--open", action="store_true", help="open the page in your browser")
    p.add_argument("-v", "--verbose", action="store_true", help="log every request")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(message)s")

    try:
        reader = ArchiveReader(args.database, args.media_dir, args.offline)
        info = reader.guild()
    except ArchiveError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not reader.media_dir.is_dir():
        log.warning("No media folder at %s: attachments will show as 'not downloaded' "
                    "(run extract_yuri.py with --media).", reader.media_dir)
    try:
        server = make_server(reader, args.host, args.port, args.password)
    except OSError as exc:
        print(f"error: cannot listen on {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 1
    shown = "localhost" if args.host in ("127.0.0.1", "0.0.0.0", "::") else args.host
    url = f"http://{shown}:{server.server_address[1]}/"
    if args.host not in ("127.0.0.1", "localhost", "::1") and not args.password:
        log.warning("WARNING: listening on %s without a password: anyone who can reach this "
                    "computer can read the archive. Use --password.", args.host)
    log.info("Serving '%s' (%d messages) at %s   (Ctrl+C to stop)", info["name"],
             info["counts"]["messages"], url)
    if args.open:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Stopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
