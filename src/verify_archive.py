#!/usr/bin/env python3
"""
verify_archive.py: sanity-check an archive produced by the exporter.

Opens the SQLite database read-only and runs a set of SQL checks. Every check is
a query that returns the *offending* rows, so zero rows means the check passed.

    python src/verify_archive.py archive/123456789012345678.db
    python src/verify_archive.py archive/123.db --samples 10 --strict
    python src/verify_archive.py archive/123.db --deep   # also re-hash every downloaded file
    python src/verify_archive.py --sql > checks.sql   # the same queries, to run by hand

Levels
------
error  the archive is internally inconsistent or corrupt           -> exit code 1
warn   probably something to look at (partial export, missing intent, ...)
       -> exit code 1 only with --strict
info   facts worth knowing (e.g. replies to messages that were deleted)

Exit codes: 0 ok, 1 failed checks, 2 file missing / not an archive.
Standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

EXPECTED_SCHEMA_VERSION = 2
DISCORD_EPOCH_MS = 1420070400000

ERROR, WARN, INFO = "error", "warn", "info"

TABLES = [
    "guild", "guild_assets", "roles", "channels", "channel_overwrites", "users",
    "messages", "message_mentions", "attachments", "message_stickers",
    "message_reactions", "reaction_users", "emojis", "stickers", "scheduled_events",
    "webhooks", "threads", "members", "member_roles", "media_items", "media_files",
    "export_state", "runs",
]


@dataclass(frozen=True)
class Check:
    name: str
    level: str
    description: str
    sql: str  # returns one row per problem


@dataclass
class Result:
    name: str
    level: str
    description: str
    count: int
    samples: list[tuple] = field(default_factory=list)
    sql: str = ""

    @property
    def passed(self) -> bool:
        return self.count == 0


CHECKS: list[Check] = [
    # ---- structure ---------------------------------------------------------
    Check("guild_single_row", ERROR,
          "The guild table must contain exactly one row.",
          "SELECT n AS rows FROM (SELECT COUNT(*) AS n FROM guild) WHERE n != 1"),
    Check("default_role_present", ERROR,
          "The @everyone role (id == guild id) must exist and be flagged is_default.",
          """SELECT 'missing @everyone role' AS problem
             WHERE NOT EXISTS (SELECT 1 FROM roles r JOIN guild g ON g.id = r.id
                               WHERE r.is_default = 1)"""),
    Check("category_parents_exist", ERROR,
          "Every channel's category_id must point at an archived category channel.",
          """SELECT c.id, c.name, c.category_id FROM channels c
             WHERE c.category_id IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM channels p
                               WHERE p.id = c.category_id AND p.type = 'category')"""),
    Check("permissions_are_numeric", ERROR,
          "Permission bitfields must be non-empty decimal strings.",
          """SELECT 'roles' AS tbl, id, permissions AS value FROM roles
               WHERE permissions = '' OR permissions GLOB '*[^0-9]*'
             UNION ALL
             SELECT 'channel_overwrites', channel_id || '/' || target_id, allow
               FROM channel_overwrites WHERE allow = '' OR allow GLOB '*[^0-9]*'
             UNION ALL
             SELECT 'channel_overwrites', channel_id || '/' || target_id, deny
               FROM channel_overwrites WHERE deny = '' OR deny GLOB '*[^0-9]*'"""),
    Check("json_columns_valid", ERROR,
          "JSON columns must contain valid JSON.",
          """SELECT 'messages.embeds' AS col, id FROM messages
               WHERE embeds IS NOT NULL AND NOT json_valid(embeds)
             UNION ALL
             SELECT 'messages.forwarded_snapshots', id FROM messages
               WHERE forwarded_snapshots IS NOT NULL AND NOT json_valid(forwarded_snapshots)
             UNION ALL
             SELECT 'guild.features', id FROM guild
               WHERE features IS NOT NULL AND NOT json_valid(features)
             UNION ALL
             SELECT 'roles.tags', id FROM roles
               WHERE tags IS NOT NULL AND NOT json_valid(tags)
             UNION ALL
             SELECT 'channels.available_tags', id FROM channels
               WHERE available_tags IS NOT NULL AND NOT json_valid(available_tags)
             UNION ALL
             SELECT 'threads.applied_tags', id FROM threads
               WHERE applied_tags IS NOT NULL AND NOT json_valid(applied_tags)
             UNION ALL
             SELECT 'emojis.role_ids', id FROM emojis
               WHERE role_ids IS NOT NULL AND NOT json_valid(role_ids)"""),
    Check("overwrite_roles_exist", WARN,
          "Role permission overwrites should reference roles that exist.",
          """SELECT o.channel_id, o.target_id FROM channel_overwrites o
             WHERE o.target_type = 'role'
               AND NOT EXISTS (SELECT 1 FROM roles r WHERE r.id = o.target_id)"""),
    Check("special_channels_exist", WARN,
          "System/rules/AFK/updates channel ids on the guild should exist in channels.",
          """SELECT 'system_channel_id' AS field, system_channel_id AS id FROM guild
               WHERE system_channel_id IS NOT NULL
                 AND system_channel_id NOT IN (SELECT id FROM channels)
             UNION ALL
             SELECT 'rules_channel_id', rules_channel_id FROM guild
               WHERE rules_channel_id IS NOT NULL
                 AND rules_channel_id NOT IN (SELECT id FROM channels)
             UNION ALL
             SELECT 'afk_channel_id', afk_channel_id FROM guild
               WHERE afk_channel_id IS NOT NULL
                 AND afk_channel_id NOT IN (SELECT id FROM channels)
             UNION ALL
             SELECT 'public_updates_channel_id', public_updates_channel_id FROM guild
               WHERE public_updates_channel_id IS NOT NULL
                 AND public_updates_channel_id NOT IN (SELECT id FROM channels)"""),

    # ---- messages ----------------------------------------------------------
    Check("message_time_matches_snowflake", ERROR,
          "created_at must equal the timestamp encoded in the message id.",
          f"""SELECT id, created_at FROM messages
              WHERE substr(replace(created_at, 'T', ' '), 1, 19)
                 != datetime(((id >> 22) + {DISCORD_EPOCH_MS}) / 1000, 'unixepoch')"""),
    Check("authors_in_users", ERROR,
          "Every non-webhook author must have a row in users.",
          """SELECT DISTINCT m.author_id FROM messages m
             WHERE (m.webhook_id IS NULL OR m.webhook_id != m.author_id)
               AND NOT EXISTS (SELECT 1 FROM users u WHERE u.id = m.author_id)"""),
    Check("mentioned_users_in_users", ERROR,
          "Every mentioned user must have a row in users.",
          """SELECT DISTINCT mm.target_id FROM message_mentions mm
             WHERE mm.kind = 'user'
               AND NOT EXISTS (SELECT 1 FROM users u WHERE u.id = mm.target_id)"""),
    Check("attachments_sane", ERROR,
          "Attachments need a URL and a non-negative size.",
          "SELECT id, message_id FROM attachments WHERE url = '' OR size < 0"),
    Check("reactions_sane", ERROR,
          "Reactions need count >= 1 and me in (0, 1).",
          "SELECT message_id, emoji_key FROM message_reactions "
          "WHERE count < 1 OR me NOT IN (0, 1)"),
    Check("state_matches_messages", ERROR,
          "export_state's message_count / last_message_id must match the messages table.",
          """SELECT s.channel_id, s.channel_name, s.message_count AS recorded,
                    COALESCE(m.n, 0) AS actual
             FROM export_state s
             LEFT JOIN (SELECT channel_id, COUNT(*) AS n, MAX(id) AS mx
                        FROM messages GROUP BY channel_id) m ON m.channel_id = s.channel_id
             WHERE s.message_count != COALESCE(m.n, 0)
                OR s.last_message_id IS NOT m.mx"""),
    Check("edited_after_created", WARN,
          "edited_at should not be earlier than created_at.",
          "SELECT id, created_at, edited_at FROM messages "
          "WHERE edited_at IS NOT NULL AND julianday(edited_at) < julianday(created_at)"),
    Check("archive_not_empty", WARN,
          "The archive contains no messages at all.",
          "SELECT 'no messages' AS problem WHERE NOT EXISTS (SELECT 1 FROM messages)"),
    Check("channels_fully_exported", WARN,
          "Channels whose last export did not finish (partial / limited by --limit / forbidden / "
          "error). Rerun the exporter to resume, or fix the bot's permissions.",
          "SELECT channel_id, channel_name, status, error FROM export_state "
          "WHERE status != 'complete'"),
    Check("text_channels_have_state", WARN,
          "Text channels with no export record (not exported yet, or excluded by --channels).",
          """SELECT c.id, c.name FROM channels c
             WHERE c.type IN ('text', 'news')
               AND NOT EXISTS (SELECT 1 FROM export_state s WHERE s.channel_id = c.id)"""),
    Check("messages_in_known_channels", WARN,
          "Messages whose channel/thread is no longer in channels or threads (deleted since export?).",
          "SELECT DISTINCT channel_id FROM messages "
          "WHERE channel_id NOT IN (SELECT id FROM channels UNION SELECT id FROM threads)"),
    Check("empty_message_ratio", WARN,
          "More than 20% of normal messages are completely empty: the bot's Message "
          "Content Intent is probably disabled.",
          """SELECT empty, total FROM (
               SELECT
                 (SELECT COUNT(*) FROM messages m
                  WHERE m.type = 'default' AND m.content = ''
                    AND m.embeds IS NULL AND m.forwarded_snapshots IS NULL
                    AND NOT EXISTS (SELECT 1 FROM attachments a WHERE a.message_id = m.id)
                    AND NOT EXISTS (SELECT 1 FROM message_stickers s WHERE s.message_id = m.id)
                 ) AS empty,
                 (SELECT COUNT(*) FROM messages WHERE type = 'default') AS total
             ) WHERE total > 0 AND empty * 5 > total"""),


    # ---- phase 2 -------------------------------------------------------------
    Check("members_in_users", ERROR,
          "Every member must have a row in users.",
          "SELECT user_id FROM members WHERE user_id NOT IN (SELECT id FROM users)"),
    Check("reaction_users_in_users", ERROR,
          "Every user who reacted must have a row in users.",
          "SELECT DISTINCT user_id FROM reaction_users WHERE user_id NOT IN (SELECT id FROM users)"),
    Check("media_items_have_files", ERROR,
          "Every media item marked ok must point at a stored file.",
          """SELECT kind, ref FROM media_items
             WHERE status = 'ok'
               AND (sha256 IS NULL OR sha256 NOT IN (SELECT sha256 FROM media_files))"""),
    Check("media_not_downloaded", WARN,
          "Media that is still pending, failed or skipped. Rerun with --media to retry.",
          """SELECT kind, status, COUNT(*) AS items FROM media_items
             WHERE status != 'ok' GROUP BY kind, status"""),
    Check("threads_have_state", WARN,
          "Threads whose messages were not exported (no export record).",
          """SELECT t.id, t.name FROM threads t
             WHERE NOT EXISTS (SELECT 1 FROM export_state s WHERE s.channel_id = t.id)"""),
    Check("threads_parent_known", WARN,
          "Threads whose parent channel is not in channels.",
          "SELECT id, parent_id FROM threads WHERE parent_id NOT IN (SELECT id FROM channels)"),
    Check("member_roles_exist", WARN,
          "Member role assignments that point at roles that no longer exist.",
          """SELECT DISTINCT role_id FROM member_roles
             WHERE role_id NOT IN (SELECT id FROM roles)"""),
    Check("reaction_users_incomplete", WARN,
          "Reactions whose reactor list is still missing although --reactions was used. "
          "Rerun with --reactions to finish.",
          """SELECT message_id, emoji_key FROM message_reactions
             WHERE users_fetched = 0
               AND EXISTS (SELECT 1 FROM message_reactions WHERE users_fetched = 1)"""),

    # ---- informational -----------------------------------------------------
    Check("reply_targets_archived", INFO,
          "Replies whose target message is not in the archive (deleted, or in another channel).",
          """SELECT m.id, m.ref_message_id FROM messages m
             WHERE m.ref_message_id IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM messages t WHERE t.id = m.ref_message_id)"""),
    Check("reaction_users_match_counts", INFO,
          "Reactions whose listed users differ from the reaction count (people reacted or "
          "un-reacted between the message export and the reactor export).",
          """SELECT r.message_id, r.emoji_key, r.count AS count_at_export,
                    (SELECT COUNT(*) FROM reaction_users u
                     WHERE u.message_id = r.message_id AND u.emoji_key = r.emoji_key) AS listed
             FROM message_reactions r WHERE r.users_fetched = 1 AND r.count != listed"""),
    Check("mentioned_roles_exist", INFO,
          "Role mentions that point at roles that no longer exist.",
          """SELECT DISTINCT mm.target_id FROM message_mentions mm
             WHERE mm.kind = 'role'
               AND NOT EXISTS (SELECT 1 FROM roles r WHERE r.id = mm.target_id)"""),
]


# --------------------------------------------------------------------------- #
# Running checks
# --------------------------------------------------------------------------- #
def _run(conn: sqlite3.Connection, check: Check, samples: int) -> Result:
    count = conn.execute(f"SELECT COUNT(*) FROM ({check.sql})").fetchone()[0]
    rows = []
    if count:
        rows = [tuple(r) for r in conn.execute(f"SELECT * FROM ({check.sql}) LIMIT ?", (samples,))]
    return Result(check.name, check.level, check.description, count, rows, check.sql)


def pragma_results(conn: sqlite3.Connection, samples: int = 5) -> list[Result]:
    out = []
    bad = [r[0] for r in conn.execute("PRAGMA integrity_check") if r[0] != "ok"]
    out.append(Result("sqlite_integrity", ERROR, "PRAGMA integrity_check must report ok.",
                      len(bad), [(b,) for b in bad[:samples]], "PRAGMA integrity_check"))

    fk = [tuple(r) for r in conn.execute("PRAGMA foreign_key_check")]
    out.append(Result("foreign_keys", ERROR, "PRAGMA foreign_key_check must be empty.",
                      len(fk), fk[:samples], "PRAGMA foreign_key_check"))

    version = conn.execute("PRAGMA user_version").fetchone()[0]
    ok = version == EXPECTED_SCHEMA_VERSION
    out.append(Result("schema_version", ERROR,
                      f"Schema version must be {EXPECTED_SCHEMA_VERSION}.",
                      0 if ok else 1, [] if ok else [(version,)], "PRAGMA user_version"))
    return out


def media_file_results(conn: sqlite3.Connection, media_dir: Optional[Path],
                       deep: bool = False, samples: int = 5) -> list[Result]:
    """Downloaded files must exist with the recorded size (and, with deep, hash)."""
    problems: list[tuple] = []
    rows = conn.execute("SELECT sha256, size, path FROM media_files").fetchall()
    if rows and media_dir is None:
        return []
    for sha, size, rel in rows:
        f = media_dir / rel
        if not f.is_file():
            problems.append((sha[:12], rel, "missing"))
        elif f.stat().st_size != size:
            problems.append((sha[:12], rel, f"size {f.stat().st_size} != {size}"))
        elif deep and hashlib.sha256(f.read_bytes()).hexdigest() != sha:
            problems.append((sha[:12], rel, "content does not match its hash"))
    desc = "Every downloaded file must exist with the recorded size" + (
        " and SHA-256." if deep else " (use --deep to also re-hash).")
    return [Result("media_files_on_disk", ERROR, desc, len(problems), problems[:samples],
                   "(filesystem check)")]


def run_checks(conn: sqlite3.Connection, samples: int = 5,
               media_dir: Optional[Path] = None, deep: bool = False) -> list[Result]:
    return (pragma_results(conn, samples) + [_run(conn, c, samples) for c in CHECKS]
            + media_file_results(conn, media_dir, deep, samples))


def collect_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    g = conn.execute("SELECT id, name FROM guild").fetchone()
    rng = conn.execute("SELECT MIN(created_at), MAX(created_at) FROM messages").fetchone()
    per_channel = [tuple(r) for r in conn.execute("""
        SELECT COALESCE(c.name, t.name, '(unknown ' || m.channel_id || ')') AS channel,
               COUNT(*) AS messages, substr(MIN(m.created_at), 1, 10) AS first,
               substr(MAX(m.created_at), 1, 10) AS last,
               COALESCE(s.status, '-') AS status
        FROM messages m
        LEFT JOIN channels c ON c.id = m.channel_id
        LEFT JOIN threads t ON t.id = m.channel_id
        LEFT JOIN export_state s ON s.channel_id = m.channel_id
        GROUP BY m.channel_id ORDER BY messages DESC, channel""")]
    return {
        "guild": tuple(g) if g else None,
        "counts": {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES},
        "first_message": rng[0], "last_message": rng[1],
        "per_channel": per_channel,
    }


def open_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def sql_script() -> str:
    parts = []
    for c in CHECKS:
        body = " ".join(c.sql.split())
        parts.append(f"-- [{c.level}] {c.name}: {c.description}\n{body};\n")
    return "\n".join(parts)


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Verify a discord-archiver SQLite database.")
    p.add_argument("database", nargs="?", type=Path, help="path to <guild_id>.db")
    p.add_argument("--samples", type=int, default=5, help="rows to show per failed check")
    p.add_argument("--strict", action="store_true", help="treat warnings as failures")
    p.add_argument("--deep", action="store_true",
                   help="also re-hash every downloaded media file (slow on big archives)")
    p.add_argument("--sql", action="store_true", help="print all check queries and exit")
    args = p.parse_args(argv)

    if args.sql:
        print(sql_script())
        return 0
    if not args.database:
        p.error("database path required (or use --sql)")
    if not args.database.is_file():
        print(f"No such file: {args.database}", file=sys.stderr)
        return 2

    try:
        conn = open_readonly(args.database)
        conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone() is None:
            raise sqlite3.DatabaseError("no 'messages' table")
    except sqlite3.DatabaseError as exc:
        print(f"{args.database} is not a discord-archiver database: {exc}", file=sys.stderr)
        return 2

    with conn:
        stats = collect_stats(conn)
        media_dir = args.database.with_name(f"{args.database.stem}_media")
        results = run_checks(conn, args.samples, media_dir, args.deep)

    g = stats["guild"]
    print(f"Archive: {args.database}")
    print(f"Server:  {g[1]} ({g[0]})" if g else "Server:  (no guild row)")
    print("Rows:    " + ", ".join(f"{t}={n}" for t, n in stats["counts"].items() if n))
    if stats["first_message"]:
        print(f"Range:   {stats['first_message'][:10]} .. {stats['last_message'][:10]}")
    if stats["per_channel"]:
        print("\nChannel            messages  first       last        status")
        for name, n, first, last, status in stats["per_channel"][:25]:
            print(f"  {name[:16]:<16} {n:>9}  {first}  {last}  {status}")
        if len(stats["per_channel"]) > 25:
            print(f"  ... and {len(stats['per_channel']) - 25} more channels")

    print()
    label = {ERROR: "FAIL", WARN: "WARN", INFO: "INFO"}
    for r in results:
        tag = "PASS" if r.passed else label[r.level]
        suffix = "" if r.passed else f"  ({r.count} problem{'s' if r.count != 1 else ''})"
        print(f"[{tag}] {r.name}{suffix}")
        if not r.passed:
            print(f"       {r.description}")
            for row in r.samples:
                print(f"       - {row}")

    failed = [r for r in results if not r.passed and r.level == ERROR]
    warned = [r for r in results if not r.passed and r.level == WARN]
    print(f"\n{len(failed)} error(s), {len(warned)} warning(s).")
    return 1 if failed or (args.strict and warned) else 0


if __name__ == "__main__":
    sys.exit(main())
