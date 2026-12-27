"""Phase 2 database methods: extras, threads, members, reaction users, the media queue."""
import json
import sqlite3

import pytest

import factories as f
from conftest import write_structure


def count(a, table, where="1=1", *params):
    return a.db.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]


class TestExtras:
    def test_emojis_and_stickers_roundtrip_and_replace(self, arc):
        arc.write_expressions([f.emoji_row(1, "a", role_ids=[5, 6]), f.emoji_row(2, "b", True)],
                              [f.sticker_row(7)])
        row = arc.db.execute("SELECT * FROM emojis WHERE id=1").fetchone()
        assert (row["name"], row["animated"], json.loads(row["role_ids"])) == ("a", 0, [5, 6])
        assert arc.db.execute("SELECT animated FROM emojis WHERE id=2").fetchone()[0] == 1
        assert arc.db.execute("SELECT role_ids FROM emojis WHERE id=2").fetchone()[0] is None

        arc.write_expressions([f.emoji_row(2, "b")], [])       # snapshot: 1 and the sticker are gone
        assert [r[0] for r in arc.db.execute("SELECT id FROM emojis")] == [2]
        assert count(arc, "stickers") == 0

    def test_events_and_webhooks(self, arc):
        ev = dict(id=1, name="Movie", description="d", start_time="2026-02-01T20:00:00+00:00",
                  end_time=None, status="scheduled", entity_type="external",
                  privacy_level="guild_only", channel_id=None, location="couch",
                  creator_id=1, user_count=7, image_url=None)
        arc.write_events([ev])
        assert arc.db.execute("SELECT location, user_count FROM scheduled_events").fetchone()[:] == ("couch", 7)
        arc.write_events([])
        assert count(arc, "scheduled_events") == 0

        arc.write_webhooks([dict(id=5, name="Hook", channel_id=10, type="incoming", creator_id=1,
                                 application_id=None, avatar_url=None)])
        assert count(arc, "webhooks") == 1

    def test_webhooks_table_cannot_hold_credentials(self, arc):
        cols = {r["name"] for r in arc.db.execute("PRAGMA table_info(webhooks)")}
        assert not cols & {"token", "url", "webhook_url"}


class TestThreads:
    def test_upsert_inserts_then_updates(self, arc):
        arc.upsert_threads([f.thread_row(500, 10, "idea", applied_tags=[3, 4])])
        r = arc.db.execute("SELECT * FROM threads WHERE id=500").fetchone()
        assert (r["name"], r["archived"], json.loads(r["applied_tags"])) == ("idea", 0, [3, 4])

        arc.upsert_threads([f.thread_row(500, 10, "idea (done)", archived=True, locked=True,
                                         archived_at="2026-01-09T00:00:00+00:00", message_count=9)])
        r = arc.db.execute("SELECT * FROM threads WHERE id=500").fetchone()
        assert (r["name"], r["archived"], r["locked"], r["message_count"]) == ("idea (done)", 1, 1, 9)
        assert r["applied_tags"] is None
        assert count(arc, "threads") == 1

    def test_thread_messages_use_the_regular_message_tables(self, arc):
        arc.upsert_threads([f.thread_row(500, 10)])
        arc.insert_message(f.message(501, 500))
        assert arc.channel_progress(500) == (501, 1)
        arc.wipe_channel(500)
        assert count(arc, "messages") == 0 and count(arc, "threads") == 1   # metadata kept


class TestMembers:
    def test_snapshot_roundtrip(self, arc):
        arc.replace_members([f.member_dict(1, "alice", roles=(5, 6), nick="Al"),
                             f.member_dict(2, "bob", roles=())])
        m = arc.db.execute("SELECT * FROM members WHERE user_id=1").fetchone()
        assert (m["nick"], m["joined_at"], m["pending"]) == ("Al", "2025-06-01T12:00:00+00:00", 0)
        assert {r[0] for r in arc.db.execute("SELECT role_id FROM member_roles WHERE user_id=1")} == {5, 6}
        assert count(arc, "member_roles", "user_id=2") == 0
        assert {r[0] for r in arc.db.execute("SELECT id FROM users")} == {1, 2}

    def test_replace_drops_members_who_left(self, arc):
        arc.replace_members([f.member_dict(1), f.member_dict(2, "bob")])
        arc.replace_members([f.member_dict(1)])
        assert [r[0] for r in arc.db.execute("SELECT user_id FROM members")] == [1]
        assert count(arc, "member_roles", "user_id=2") == 0
        assert count(arc, "users", "id=2") == 1       # the user record itself is history: kept


class TestReactionUsers:
    def seed(self, arc):
        arc.insert_message(f.rich_message(100, 10))
        arc.insert_message(f.rich_message(200, 11))

    def test_work_lists_unfetched_reactions_with_their_channel(self, arc):
        self.seed(arc)
        work = [tuple(r) for r in arc.reaction_work()]
        assert work == [(100, "c:99", 10), (100, "u:👍", 10), (200, "c:99", 11), (200, "u:👍", 11)]
        assert {r["channel_id"] for r in arc.reaction_work({11})} == {11}

    def test_store_records_users_and_marks_done(self, arc):
        self.seed(arc)
        arc.store_reaction_users(100, {"u:👍": [f.user(1), f.user(3, "carol")], "c:99": []})
        assert {r[0] for r in arc.db.execute(
            "SELECT user_id FROM reaction_users WHERE message_id=100 AND emoji_key='u:👍'")} == {1, 3}
        assert count(arc, "users", "id=3") == 1
        states = {r["emoji_key"]: r["users_fetched"] for r in arc.db.execute(
            "SELECT emoji_key, users_fetched FROM message_reactions WHERE message_id=100")}
        assert states == {"u:👍": 1, "c:99": 1}
        assert {r["message_id"] for r in arc.reaction_work()} == {200}      # 100 is finished

    def test_storing_again_replaces_the_list(self, arc):
        self.seed(arc)
        arc.store_reaction_users(100, {"u:👍": [f.user(1), f.user(3, "carol")]})
        arc.store_reaction_users(100, {"u:👍": [f.user(1)]})
        assert [r[0] for r in arc.db.execute(
            "SELECT user_id FROM reaction_users WHERE message_id=100 AND emoji_key='u:👍'")] == [1]

    def test_message_gone_is_recorded_as_such(self, arc):
        self.seed(arc)
        arc.store_reaction_users(100, {"u:👍": None, "c:99": None})
        assert count(arc, "reaction_users") == 0
        assert count(arc, "message_reactions", "message_id=100 AND users_fetched=2") == 2
        assert {r["message_id"] for r in arc.reaction_work()} == {200}

    def test_deleting_messages_removes_their_reaction_users(self, arc):
        self.seed(arc)
        arc.store_reaction_users(100, {"u:👍": [f.user(1)]})
        arc.wipe_channel(10)
        assert count(arc, "reaction_users") == 0

    def test_reaction_users_need_an_existing_reaction(self, arc):
        with pytest.raises(sqlite3.IntegrityError):
            arc.db.execute("INSERT INTO reaction_users VALUES (1, 'u:x', 1)")


class TestMediaQueue:
    def seed(self, arc):
        write_structure(arc, roles=[
            f.role_row(9000, "@everyone", 0, True),
            f.role_row(5, "mod", icon_url="https://cdn.example/role-icons/5/abc.png?size=64")])
        arc.write_expressions([f.emoji_row(1)], [f.sticker_row(2)])
        arc.insert_message(f.rich_message(100, 10, author=f.user(1, "alice", avatar_hash="h1")))
        arc.insert_message(f.message(101, 10, f.user(3, "carol", avatar_hash="h1")))   # same avatar
        arc.insert_message(f.message(102, 10, f.user(4, "dave", avatar_hash=None)))    # no avatar

    ALL = ("attachment", "emoji", "sticker", "avatar", "role_icon")

    def items(self, arc):
        return {(r["kind"], r["ref"]): r["url"] for r in arc.db.execute("SELECT * FROM media_items")}

    def test_enqueue_registers_every_kind(self, arc):
        self.seed(arc)
        added = arc.enqueue_media(self.ALL)
        items = self.items(arc)
        assert added == len(items)
        assert set(items) == {
            ("attachment", "101"), ("emoji", "1"), ("sticker", "2"),
            ("avatar", "h1"), ("avatar", "abc"),                    # alice h1 / bob (mention) abc
            ("role_icon", "https://cdn.example/role-icons/5/abc.png")}
        assert items[("role_icon", "https://cdn.example/role-icons/5/abc.png")].endswith("?size=64")

    def test_avatars_are_deduplicated_by_hash(self, arc):
        self.seed(arc)
        arc.enqueue_media(("avatar",))
        assert count(arc, "media_items", "kind='avatar' AND ref='h1'") == 1

    def test_enqueue_respects_kinds_and_is_idempotent(self, arc):
        self.seed(arc)
        assert arc.enqueue_media(("emoji",)) == 1
        assert arc.enqueue_media(("emoji",)) == 0
        assert {k for k, _ in self.items(arc)} == {"emoji"}

    def test_enqueue_never_resets_finished_items(self, arc):
        self.seed(arc)
        arc.enqueue_media(("emoji",))
        arc.media_ok("emoji", "1", "a" * 64, 3, "image/png", "aa/x.png")
        arc.enqueue_media(("emoji",))
        assert arc.db.execute("SELECT status FROM media_items").fetchone()[0] == "ok"

    def test_batch_is_keyset_paginated_and_skips_finished(self, arc):
        self.seed(arc)
        arc.enqueue_media(self.ALL)
        arc.media_ok("emoji", "1", "a" * 64, 3, None, "aa/x")
        first = arc.media_batch(self.ALL, limit=2)
        second = arc.media_batch(self.ALL, (first[-1]["kind"], first[-1]["ref"]), limit=2)
        seen = [(r["kind"], r["ref"]) for r in first + second]
        assert len(seen) == len(set(seen)) == 4                     # no repeats, emoji excluded
        assert ("emoji", "1") not in seen
        assert seen == sorted(seen)

    def test_attachment_rows_carry_their_message_and_channel(self, arc):
        self.seed(arc)
        arc.enqueue_media(("attachment",))
        row = arc.media_batch(("attachment",))[0]
        assert (row["channel_id"], row["message_id"]) == (10, 100)

    def test_identical_content_shares_one_file_row(self, arc):
        self.seed(arc)
        arc.enqueue_media(("emoji", "sticker"))
        sha = "b" * 64
        arc.media_ok("emoji", "1", sha, 5, "image/png", "bb/file.png")
        arc.media_ok("sticker", "2", sha, 5, "image/png", "bb/file.png")
        assert count(arc, "media_files") == 1
        assert count(arc, "media_items", "sha256=?", sha) == 2
        assert arc.media_file_path(sha) == "bb/file.png"
        assert arc.media_file_path("c" * 64) is None

    def test_failures_and_url_refresh(self, arc):
        self.seed(arc)
        arc.enqueue_media(("emoji",))
        arc.media_fail("emoji", "1", "failed", "HTTP 404")
        r = arc.db.execute("SELECT status, error FROM media_items").fetchone()
        assert (r["status"], r["error"]) == ("failed", "HTTP 404")
        arc.media_set_url("emoji", "1", "https://new")
        assert arc.db.execute("SELECT url FROM media_items").fetchone()[0] == "https://new"
        arc.media_ok("emoji", "1", "d" * 64, 1, None, "dd/f")
        r = arc.db.execute("SELECT status, error FROM media_items").fetchone()
        assert (r["status"], r["error"]) == ("ok", None)

    def test_status_is_constrained(self, arc):
        self.seed(arc)
        arc.enqueue_media(("emoji",))
        with pytest.raises(sqlite3.IntegrityError):
            arc.db.execute("UPDATE media_items SET status='weird'")

    def test_ok_item_needs_a_real_file_row(self, arc):
        self.seed(arc)
        arc.enqueue_media(("emoji",))
        with pytest.raises(sqlite3.IntegrityError):
            arc.db.execute("UPDATE media_items SET sha256='nope'")
