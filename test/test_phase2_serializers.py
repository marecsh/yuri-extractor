"""Serializers for emojis, stickers, events, webhooks, threads, members, plus emoji_key."""
import json
from types import SimpleNamespace

import discord

import factories as f
from extract_yuri import (
    emoji_key, serialize_event, serialize_guild_emoji, serialize_guild_sticker,
    serialize_member, serialize_thread, serialize_webhook,
)


class TestExpressions:
    def test_emoji(self):
        d = serialize_guild_emoji(f.fake_guild_emoji(99, "party", True, role_ids=[5, 6], creator=3))
        assert d == {"id": 99, "name": "party", "animated": True, "available": True,
                     "managed": False, "require_colons": True, "role_ids": [5, 6],
                     "creator_id": 3, "created_at": "2026-01-01T12:00:00+00:00",
                     "url": "https://cdn.example/emojis/99.gif"}

    def test_emoji_without_creator_or_roles(self):
        d = serialize_guild_emoji(f.fake_guild_emoji(1))
        assert d["creator_id"] is None and d["role_ids"] == []

    def test_sticker(self):
        d = serialize_guild_sticker(f.fake_guild_sticker(7, "wave"))
        assert (d["id"], d["name"], d["format"], d["emoji"], d["available"]) == (7, "wave", "png", "wave", True)
        assert d["creator_id"] is None and d["url"].endswith("/7.png")


class TestEventAndWebhook:
    def test_event(self):
        d = serialize_event(f.fake_event(1, "Movie night"))
        assert (d["name"], d["status"], d["entity_type"], d["privacy_level"]) == (
            "Movie night", "scheduled", "external", "guild_only")
        assert d["start_time"] == "2026-02-01T20:00:00+00:00" and d["end_time"] is None
        assert (d["location"], d["user_count"], d["image_url"]) == ("the couch", 7, None)

    def test_event_cover_image(self):
        ev = f.fake_event(1)
        ev.cover_image = SimpleNamespace(url="https://cdn.example/cover.png")
        assert serialize_event(ev)["image_url"] == "https://cdn.example/cover.png"

    def test_webhook_keeps_metadata_but_never_the_token(self):
        d = serialize_webhook(f.fake_webhook(5, "Hook", 10))
        assert (d["id"], d["name"], d["channel_id"], d["type"], d["creator_id"]) == (
            5, "Hook", 10, "incoming", 1)
        assert "SECRET" not in json.dumps(d)
        assert not set(d) & {"token", "url"}


class TestThread:
    def test_active_thread(self):
        d = serialize_thread(f.FakeThread(500 << 22, "idea", 10))
        assert (d["parent_id"], d["name"], d["type"], d["archived"], d["locked"]) == (
            10, "idea", "public_thread", False, False)
        assert d["archived_at"] is None and d["applied_tags"] is None
        assert (d["auto_archive_duration"], d["message_count"], d["invitable"]) == (1440, 3, True)

    def test_archived_forum_post_with_tags(self):
        th = f.FakeThread(600 << 22, "post", 7, archived=True, applied_tags=[3, 4])
        d = serialize_thread(th)
        assert d["archived"] is True and d["archived_at"] == "2026-01-09T12:00:00+00:00"
        assert d["archiver_id"] == 1 and d["applied_tags"] == [3, 4]

    def test_created_at_falls_back_to_the_snowflake(self):
        """Threads created before Jan 2022 report no create timestamp."""
        th = f.FakeThread(f.snowflake_at(f.at(2021, 6, 1)), "old", 10)
        th.created_at = None
        assert serialize_thread(th)["created_at"] == "2021-06-01T12:00:00+00:00"

    def test_private_thread_type(self):
        th = f.FakeThread(5 << 22, "secret", 10, type=discord.ChannelType.private_thread)
        assert serialize_thread(th)["type"] == "private_thread"


class TestMember:
    def test_member(self):
        m = f.fake_member(1, "alice", nick="Al", role_ids=(5, 6))
        d = serialize_member(m)
        assert d["user"]["id"] == 1 and d["user"]["name"] == "alice"
        assert (d["nick"], d["joined_at"], d["pending"]) == ("Al", "2025-06-01T12:00:00+00:00", False)
        assert d["roles"] == [5, 6]                       # @everyone is implicit
        assert d["guild_avatar_hash"] is None and d["timed_out_until"] is None

    def test_guild_avatar_and_timeout(self):
        m = f.fake_member(1)
        m.guild_avatar = SimpleNamespace(key="gh1")
        m.timed_out_until = f.at(2026, 3, 1)
        d = serialize_member(m)
        assert d["guild_avatar_hash"] == "gh1" and d["timed_out_until"] == "2026-03-01T12:00:00+00:00"


class TestEmojiKey:
    def test_unicode(self):
        assert emoji_key("👍") == "u:👍"

    def test_custom(self):
        assert emoji_key(discord.PartialEmoji(name="party", id=99, animated=True)) == "c:99"

    def test_partial_unicode(self):
        assert emoji_key(discord.PartialEmoji(name="🔥")) == "u:🔥"


class TestIntoDatabase:
    def test_everything_fits_the_tables(self, arc):
        arc.write_expressions([serialize_guild_emoji(f.fake_guild_emoji(1, role_ids=[5]))],
                              [serialize_guild_sticker(f.fake_guild_sticker(2))])
        arc.write_events([serialize_event(f.fake_event(3))])
        arc.write_webhooks([serialize_webhook(f.fake_webhook(4))])
        arc.upsert_threads([serialize_thread(f.FakeThread(500 << 22, "t", 10, applied_tags=[1]))])
        arc.replace_members([serialize_member(f.fake_member(1, role_ids=(5,)))])
        for table in ("emojis", "stickers", "scheduled_events", "webhooks", "threads", "members",
                      "member_roles"):
            assert arc.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1, table
