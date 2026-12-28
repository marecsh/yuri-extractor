"""The SQLite layer (Archive): schema, structure snapshots, message inserts, resume state."""
import json
import sqlite3

import pytest

import factories as f
from conftest import write_structure
from extract_yuri import SCHEMA_VERSION, Archive, _KEEP

EXPECTED_TABLES = {
    "meta", "runs", "guild", "guild_assets", "roles", "channels", "channel_overwrites",
    "users", "messages", "message_mentions", "attachments", "message_stickers",
    "message_reactions", "export_state",
    # schema v2
    "emojis", "stickers", "scheduled_events", "webhooks", "threads", "members",
    "member_roles", "reaction_users", "media_files", "media_items",
}


def count(a: Archive, table: str, where: str = "1=1", *params) -> int:
    return a.db.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]


# --------------------------------------------------------------------------- #
# Schema / lifecycle
# --------------------------------------------------------------------------- #
class TestSchema:
    def test_creates_all_tables(self, arc):
        names = {r[0] for r in arc.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'messages_fts%'")}
        assert names == EXPECTED_TABLES

    def test_pragmas(self, arc):
        assert arc.db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert arc.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert arc.db.execute("PRAGMA foreign_keys").fetchone()[0] == 1

    def test_reopen_existing_database(self, tmp_path):
        path = tmp_path / "x.db"
        a = Archive(path)
        write_structure(a)
        a.close()
        b = Archive(path)
        assert count(b, "channels") == 1
        b.close()

    def test_refuses_newer_schema(self, tmp_path):
        path = tmp_path / "x.db"
        Archive(path).close()
        raw = sqlite3.connect(path)
        raw.execute("PRAGMA user_version = 99")
        raw.commit()
        raw.close()
        with pytest.raises(RuntimeError, match="newer"):
            Archive(path)

    def test_close_leaves_a_single_file(self, tmp_path):
        path = tmp_path / "x.db"
        a = Archive(path)
        write_structure(a)
        a.close()
        wal = tmp_path / "x.db-wal"
        assert not wal.exists() or wal.stat().st_size == 0

    def test_close_commits_open_transaction(self, tmp_path):
        path = tmp_path / "x.db"
        a = Archive(path)
        a.begin()
        a.insert_message(f.message(100))
        a.close()
        b = Archive(path)
        assert count(b, "messages") == 1
        b.close()

    def test_foreign_keys_are_enforced(self, arc):
        with pytest.raises(sqlite3.IntegrityError):
            arc.db.execute("INSERT INTO message_stickers VALUES (999, 1, 'x', 'png')")

    def test_check_constraints(self, arc):
        arc.insert_message(f.message(100))
        with pytest.raises(sqlite3.IntegrityError):
            arc.db.execute("INSERT INTO message_mentions VALUES (100, 'bogus', 1)")


# --------------------------------------------------------------------------- #
# Structure snapshot
# --------------------------------------------------------------------------- #
class TestStructure:
    def test_roundtrip(self, arc):
        write_structure(
            arc,
            guild=f.guild_row(system_channel_id=10),
            roles=[f.role_row(9000, "@everyone", 0, True, "1071698660929"),
                   f.role_row(5, "mods", 1, tags={"bot_id": 3})],
            channels=[f.channel_row(10, "general", overwrites=[
                f.overwrite(9000, "role", "0", "1024"), f.overwrite(7, "member", "2048", "0")])],
        )
        g = arc.db.execute("SELECT * FROM guild").fetchone()
        assert (g["id"], g["name"], g["system_channel_id"]) == (9000, "Test Guild", 10)
        assert json.loads(g["features"]) == ["COMMUNITY"]

        roles = {r["id"]: r for r in arc.db.execute("SELECT * FROM roles")}
        assert roles[9000]["permissions"] == "1071698660929"      # TEXT, not INTEGER
        assert roles[9000]["is_default"] == 1
        assert json.loads(roles[5]["tags"]) == {"bot_id": 3}
        assert roles[9000]["tags"] is None

        ow = {(r["target_id"], r["target_type"]): (r["allow"], r["deny"])
              for r in arc.db.execute("SELECT * FROM channel_overwrites")}
        assert ow == {(9000, "role"): ("0", "1024"), (7, "member"): ("2048", "0")}

    def test_rewrite_is_a_snapshot_not_an_append(self, arc):
        write_structure(arc, channels=[
            f.channel_row(10, overwrites=[f.overwrite(9000)]),
            f.channel_row(11, "gone", overwrites=[f.overwrite(9000)])])
        write_structure(arc, channels=[f.channel_row(10, overwrites=[f.overwrite(9000)])])
        assert [r[0] for r in arc.db.execute("SELECT id FROM channels")] == [10]
        assert count(arc, "channel_overwrites") == 1   # the deleted channel's rows cascaded

    def test_rewrite_does_not_touch_messages(self, arc):
        write_structure(arc)
        arc.insert_message(f.message(100))
        write_structure(arc, channels=[f.channel_row(77, "other")])
        assert count(arc, "messages") == 1

    def test_failed_write_rolls_back_completely(self, arc):
        write_structure(arc, guild=f.guild_row(name="Before"))
        broken_role = f.role_row(1)
        del broken_role["name"]
        with pytest.raises((KeyError, sqlite3.Error)):
            write_structure(arc, guild=f.guild_row(name="After"), roles=[broken_role])
        assert arc.db.execute("SELECT name FROM guild").fetchone()[0] == "Before"
        assert count(arc, "roles") == 1
        assert not arc.db.in_transaction

    def test_forum_tags_stored_as_json(self, arc):
        tags = [{"id": 1, "name": "help", "moderated": False, "emoji": None}]
        write_structure(arc, channels=[f.channel_row(10, "forum", "forum", available_tags=tags)])
        raw = arc.db.execute("SELECT available_tags FROM channels").fetchone()[0]
        assert json.loads(raw) == tags


class TestGuildAssets:
    def test_store_keep_replace_delete(self, arc):
        icon = ("icon.png", "image/png", b"v1")
        write_structure(arc, assets={"icon": icon, "banner": ("banner.gif", "image/gif", b"B")})
        assert count(arc, "guild_assets") == 2

        write_structure(arc, assets={"icon": _KEEP, "banner": _KEEP})    # downloads failed
        assert count(arc, "guild_assets") == 2

        write_structure(arc, assets={"icon": ("icon.webp", "image/webp", b"v2")})
        row = arc.db.execute("SELECT * FROM guild_assets WHERE kind='icon'").fetchone()
        assert (row["filename"], row["data"]) == ("icon.webp", b"v2")

        write_structure(arc, assets={"banner": None})    # server removed its banner
        assert [r[0] for r in arc.db.execute("SELECT kind FROM guild_assets")] == ["icon"]


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #
class TestInsertMessage:
    def test_plain_message_columns(self, arc):
        author = f.user(1, "alice")
        assert arc.insert_message(f.message(100, 10, author, content="héllo ✨", pinned=True,
                                            edited_at="2026-01-02T00:00:00+00:00")) is True
        m = arc.db.execute("SELECT * FROM messages WHERE id=100").fetchone()
        assert m["content"] == "héllo ✨"
        assert (m["channel_id"], m["author_id"], m["author_name"]) == (10, 1, "Alice")
        assert m["pinned"] == 1 and m["author_bot"] == 0
        assert m["edited_at"] == "2026-01-02T00:00:00+00:00"
        assert m["embeds"] is None and m["forwarded_snapshots"] is None
        assert m["ref_message_id"] is None

    def test_children_are_written(self, arc):
        arc.insert_message(f.rich_message(100))
        m = arc.db.execute("SELECT * FROM messages WHERE id=100").fetchone()
        assert json.loads(m["embeds"]) == [{"title": "An embed", "type": "rich"}]
        assert (m["ref_message_id"], m["ref_channel_id"], m["ref_guild_id"], m["ref_type"]) == (
            99, 10, 9000, "default")

        mentions = {tuple(r) for r in arc.db.execute(
            "SELECT kind, target_id FROM message_mentions WHERE message_id=100")}
        assert mentions == {("user", 2), ("role", 5), ("channel", 11)}

        att = arc.db.execute("SELECT * FROM attachments WHERE message_id=100").fetchone()
        assert (att["id"], att["filename"], att["content_type"], att["spoiler"]) == (
            101, "a.png", "image/png", 0)
        assert att["local_path"] is None and att["downloaded_at"] is None

        assert arc.db.execute("SELECT name, format FROM message_stickers").fetchone()[:] == (
            "wave", "png")

        reactions = {r["emoji_key"]: (r["emoji_name"], r["emoji_id"], r["animated"], r["count"], r["me"])
                     for r in arc.db.execute("SELECT * FROM message_reactions")}
        assert reactions == {"u:👍": ("👍", None, 0, 2, 0), "c:99": ("party", 99, 1, 1, 1)}

    def test_is_idempotent(self, arc):
        assert arc.insert_message(f.rich_message(100)) is True
        assert arc.insert_message(f.rich_message(100)) is False
        assert count(arc, "messages") == 1
        assert count(arc, "attachments") == 1
        assert count(arc, "message_reactions") == 2
        assert count(arc, "message_mentions") == 3

    def test_authors_and_mentions_become_users(self, arc):
        arc.insert_message(f.rich_message(100, author=f.user(1, "alice")))
        assert {r[0] for r in arc.db.execute("SELECT id FROM users")} == {1, 2}

    def test_webhook_identity_is_not_a_user(self, arc):
        hook = f.user(555, "Captain Hook", bot=True)
        arc.insert_message(f.message(100, 10, hook, webhook_id=555))
        assert count(arc, "users") == 0
        m = arc.db.execute("SELECT * FROM messages").fetchone()
        assert (m["author_name"], m["webhook_id"], m["author_bot"]) == ("Captain Hook", 555, 1)

    def test_webhook_id_differing_from_author_still_records_user(self, arc):
        arc.insert_message(f.message(100, 10, f.user(1, "alice"), webhook_id=777))
        assert count(arc, "users", "id=1") == 1

    def test_message_keeps_name_at_the_time_while_user_row_follows_latest(self, arc):
        arc.insert_message(f.message(100, 10, f.user(1, "alice")))
        arc.insert_message(f.message(101, 10, f.user(1, "alicia")))
        names = [r[0] for r in arc.db.execute("SELECT author_name FROM messages ORDER BY id")]
        assert names == ["Alice", "Alicia"]
        assert arc.db.execute("SELECT name FROM users WHERE id=1").fetchone()[0] == "alicia"

    def test_unchanged_user_is_not_rewritten(self, arc):
        arc.insert_message(f.message(100, 10, f.user(1, "alice")))
        before = arc.db.execute("SELECT updated_at FROM users WHERE id=1").fetchone()[0]
        arc.insert_message(f.message(101, 10, f.user(1, "alice")))
        after = arc.db.execute("SELECT updated_at FROM users WHERE id=1").fetchone()[0]
        assert before == after

    def test_failure_rolls_back_only_that_message(self, arc):
        arc.begin()
        arc.insert_message(f.rich_message(100))
        bad = f.rich_message(101, reactions=[{"emoji": None, "count": 1, "me": False}])
        with pytest.raises(TypeError):
            arc.insert_message(bad)
        arc.commit()

        assert [r[0] for r in arc.db.execute("SELECT id FROM messages")] == [100]
        assert count(arc, "attachments", "message_id=101") == 0
        assert count(arc, "message_mentions", "message_id=101") == 0
        assert arc._users_seen == {}      # cache invalidated along with the rollback

    def test_archive_stays_usable_after_a_failed_message(self, arc):
        arc.begin()
        with pytest.raises(TypeError):
            arc.insert_message(f.rich_message(101, reactions=[{"emoji": None, "count": 1, "me": False}]))
        assert arc.insert_message(f.rich_message(102)) is True
        arc.commit()
        assert count(arc, "users", "id=2") == 1   # re-upserted, not skipped by a stale cache

    def test_snowflakes_beyond_javascript_precision_survive(self, arc):
        big = f.snowflake_at(f.at(2026, 6, 1), seq=4095)
        assert big > 2 ** 53
        arc.insert_message(f.message(big))
        assert arc.db.execute("SELECT id FROM messages").fetchone()[0] == big


# --------------------------------------------------------------------------- #
# Resume state
# --------------------------------------------------------------------------- #
class TestProgressAndState:
    def test_channel_progress(self, arc):
        assert arc.channel_progress(10) == (None, 0)
        for i in (100, 101, 105):
            arc.insert_message(f.message(i, 10))
        arc.insert_message(f.message(200, 11))
        assert arc.channel_progress(10) == (105, 3)
        assert arc.channel_progress(11) == (200, 1)

    def test_wipe_channel_cascades_and_spares_others(self, arc):
        arc.insert_message(f.rich_message(100, 10))
        arc.insert_message(f.rich_message(200, 11))
        arc.save_state(10, "a", "complete", 100, 1, None)
        arc.save_state(11, "b", "complete", 200, 1, None)
        arc.wipe_channel(10)
        assert arc.channel_progress(10) == (None, 0)
        assert arc.channel_progress(11) == (200, 1)
        assert count(arc, "attachments") == 1 and count(arc, "message_reactions") == 2
        assert [r[0] for r in arc.db.execute("SELECT channel_id FROM export_state")] == [11]

    def test_save_state_upserts(self, arc):
        arc.save_state(10, "general", "partial", 100, 1, None)
        arc.save_state(10, "renamed", "error", 150, 2, "500: boom")
        rows = arc.db.execute("SELECT * FROM export_state").fetchall()
        assert len(rows) == 1
        r = rows[0]
        assert (r["channel_name"], r["status"], r["last_message_id"], r["message_count"],
                r["error"]) == ("renamed", "error", 150, 2, "500: boom")

    def test_runs(self, arc):
        run_id = arc.start_run()
        row = arc.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        assert row["finished_at"] is None and row["tool_version"]
        arc.finish_run(run_id, 42)
        row = arc.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        assert row["finished_at"] and row["new_messages"] == 42
