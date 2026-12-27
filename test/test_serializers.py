"""discord.py objects -> plain dicts. Uses real discord enums/permissions and light fakes."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import discord
import pytest

import factories as f
from extract_yuri import (
    serialize_attachment, serialize_channel, serialize_emoji, serialize_guild,
    serialize_message, serialize_overwrites, serialize_role, serialize_user,
)


# --------------------------------------------------------------------------- #
# Small pieces
# --------------------------------------------------------------------------- #
class TestEmojiAndUser:
    def test_none(self):
        assert serialize_emoji(None) is None

    def test_unicode(self):
        assert serialize_emoji("👍") == {"id": None, "name": "👍", "animated": False}

    def test_custom(self):
        e = discord.PartialEmoji(name="party", id=99, animated=True)
        assert serialize_emoji(e) == {"id": 99, "name": "party", "animated": True}

    def test_partial_unicode_emoji(self):
        assert serialize_emoji(discord.PartialEmoji(name="🔥")) == {
            "id": None, "name": "🔥", "animated": False}

    def test_user(self):
        d = serialize_user(f.fake_user(42, "bob", bot=True, display_name="Bobby"))
        assert d == {"id": 42, "name": "bob", "global_name": "Bob", "display_name": "Bobby",
                     "discriminator": "0", "bot": True, "avatar_hash": "abc",
                     "avatar_url": "https://cdn.example/42/abc.png"}

    def test_user_without_avatar(self):
        d = serialize_user(f.fake_user(avatar_hash=None))
        assert d["avatar_hash"] is None and d["avatar_url"] is None

    def test_attachment(self):
        a = SimpleNamespace(id=1, filename="x.png", url="u", proxy_url="p", size=10,
                            content_type="image/png", width=2, height=3, description="d",
                            is_spoiler=lambda: True)
        assert serialize_attachment(a) == {
            "id": 1, "filename": "x.png", "url": "u", "proxy_url": "p", "size": 10,
            "content_type": "image/png", "width": 2, "height": 3, "description": "d",
            "spoiler": True}


# --------------------------------------------------------------------------- #
# Roles / channels / overwrites / guild
# --------------------------------------------------------------------------- #
class FakeRoleObj(discord.Role):
    """A real discord.Role (so isinstance works) without the connection state."""
    def __init__(self, id):
        self.id = id


class TestOverwrites:
    def test_role_member_and_uncached_targets(self):
        view_off = discord.PermissionOverwrite(view_channel=False)
        send_on = discord.PermissionOverwrite(send_messages=True)
        ch = SimpleNamespace(overwrites={
            FakeRoleObj(1): view_off,                                  # cached role
            discord.Object(id=2, type=discord.Role): view_off,         # uncached role
            discord.Object(id=3, type=discord.Member): send_on,        # uncached member
        })
        out = {o["id"]: o for o in serialize_overwrites(ch)}
        assert out[1]["type"] == "role" and out[2]["type"] == "role"
        assert out[3]["type"] == "member"
        assert out[1]["deny"] == str(discord.Permissions.view_channel.flag) == "1024"
        assert out[1]["allow"] == "0"
        assert out[3]["allow"] == str(discord.Permissions.send_messages.flag)
        assert all(isinstance(o["allow"], str) and isinstance(o["deny"], str) for o in out.values())


class TestRoleChannelGuild:
    def test_role(self):
        r = f.fake_role(5, "mods", 3, permissions=8)
        r.tags = SimpleNamespace(bot_id=77, integration_id=None,
                                 is_premium_subscriber=lambda: False)
        d = serialize_role(r)
        assert (d["id"], d["name"], d["position"], d["permissions"]) == (5, "mods", 3, "8")
        assert d["is_default"] is False
        assert d["tags"] == {"bot_id": 77, "integration_id": None, "is_booster": False}
        assert d["created_at"] == "2026-01-01T12:00:00+00:00"

    def test_role_without_tags(self):
        assert serialize_role(f.fake_role(1))["tags"] is None

    def test_text_channel(self):
        ch = f.FakeText(10, "general", category_id=20, position=2)
        ch.topic = "chat here"
        d = serialize_channel(ch)
        assert (d["id"], d["name"], d["type"], d["category_id"], d["position"]) == (
            10, "general", "text", 20, 2)
        assert d["topic"] == "chat here" and d["overwrites"] == []
        assert d["available_tags"] is None and d["bitrate"] is None

    def test_forum_tags(self):
        ch = f.FakeText(10, "forum")
        ch.available_tags = [SimpleNamespace(id=1, name="help", moderated=True,
                                             emoji=discord.PartialEmoji(name="❓"))]
        assert serialize_channel(ch)["available_tags"] == [
            {"id": 1, "name": "help", "moderated": True,
             "emoji": {"id": None, "name": "❓", "animated": False}}]

    def test_guild(self):
        g = f.fake_guild([], system_channel_id=10)
        g.icon = SimpleNamespace(url="https://cdn.example/icon.png")
        d = serialize_guild(g)
        assert (d["id"], d["name"], d["owner_id"]) == (9000, "Test Guild", 1)
        assert d["icon_url"] == "https://cdn.example/icon.png" and d["banner_url"] is None
        assert d["system_channel_id"] == 10 and d["rules_channel_id"] is None
        assert d["preferred_locale"] == "en-US"
        assert d["verification_level"] == "low"
        assert d["features"] == ["COMMUNITY"]


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #
class TestSerializeMessage:
    def test_plain_message(self):
        d = serialize_message(f.fake_message(1000, 10, content="hi"))
        assert (d["id"], d["channel_id"], d["type"], d["content"]) == (1000, 10, "default", "hi")
        assert d["system_content"] is None
        assert d["reference"] is None and d["attachments"] == [] and d["forwarded_snapshots"] == []
        assert d["author"]["id"] == 1

    def test_timestamps_are_utc(self):
        tokyo = timezone(timedelta(hours=9))
        d = serialize_message(f.fake_message(
            1000, created_at=datetime(2026, 1, 1, 21, 0, tzinfo=tokyo),
            edited_at=datetime(2026, 1, 2, 9, 30, tzinfo=tokyo)))
        assert d["created_at"] == "2026-01-01T12:00:00+00:00"
        assert d["edited_at"] == "2026-01-02T00:30:00+00:00"

    def test_mentions_reference_and_children(self):
        d = serialize_message(f.fake_message(
            1000, 10,
            mentions=[f.fake_user(2, "bob")], raw_role_mentions=[5], raw_channel_mentions=[11],
            mention_everyone=True, pinned=True, flags=SimpleNamespace(value=64),
            reference=SimpleNamespace(message_id=999, channel_id=10, guild_id=9000),
            attachments=[SimpleNamespace(id=1, filename="a.png", url="u", proxy_url="p", size=1,
                                         content_type="image/png", width=1, height=1,
                                         description=None, is_spoiler=lambda: False)],
            embeds=[f.FakeEmbed(title="t")],
            stickers=[SimpleNamespace(id=7, name="wave", format=discord.StickerFormatType.png)],
            reactions=[SimpleNamespace(emoji="👍", count=3, me=True),
                       SimpleNamespace(emoji=discord.PartialEmoji(name="x", id=9, animated=False),
                                       count=1, me=False)],
        ))
        assert d["mentions"][0]["id"] == 2
        assert d["role_mentions"] == [5] and d["channel_mentions"] == [11]
        assert d["mention_everyone"] is True and d["pinned"] is True and d["flags"] == 64
        assert d["reference"] == {"message_id": 999, "channel_id": 10, "guild_id": 9000,
                                  "type": None}
        assert d["attachments"][0]["filename"] == "a.png"
        assert d["embeds"] == [{"title": "t"}]
        assert d["stickers"] == [{"id": 7, "name": "wave", "format": "png"}]
        assert [r["emoji"]["name"] for r in d["reactions"]] == ["👍", "x"]
        assert d["reactions"][0] == {"emoji": {"id": None, "name": "👍", "animated": False},
                                     "count": 3, "me": True}

    @pytest.mark.skipif(not hasattr(discord, "MessageReferenceType"),
                        reason="needs discord.py with forwarding support")
    def test_forward_reference_type(self):
        ref = SimpleNamespace(message_id=1, channel_id=2, guild_id=3,
                              type=discord.MessageReferenceType.forward)
        assert serialize_message(f.fake_message(1000, reference=ref))["reference"]["type"] == "forward"

    def test_forwarded_snapshots(self):
        snap = SimpleNamespace(content="original", created_at=f.at(2025, 12, 31),
                               attachments=[], embeds=[f.FakeEmbed(title="e")])
        d = serialize_message(f.fake_message(1000, message_snapshots=[snap]))
        assert d["forwarded_snapshots"] == [{
            "content": "original", "created_at": "2025-12-31T12:00:00+00:00",
            "attachments": [], "embeds": [{"title": "e"}]}]

    def test_system_message_text_is_kept(self):
        d = serialize_message(f.fake_message(
            1000, type=discord.MessageType.new_member, content="", system_content="alice joined"))
        assert (d["type"], d["system_content"]) == ("new_member", "alice joined")

    def test_system_content_failure_is_swallowed(self):
        class Exploding(SimpleNamespace):
            @property
            def system_content(self):
                raise RuntimeError("needs guild cache")

        m = Exploding(**vars(f.fake_message(1000, type=discord.MessageType.new_member)))
        assert serialize_message(m)["system_content"] is None

    def test_reply_type_is_not_treated_as_system(self):
        d = serialize_message(f.fake_message(1000, type=discord.MessageType.reply,
                                             system_content="should be ignored"))
        assert d["type"] == "reply" and d["system_content"] is None

    def test_output_is_json_serializable(self):
        import json
        json.dumps(serialize_message(f.fake_message(1000, mentions=[f.fake_user(2)])))


# --------------------------------------------------------------------------- #
# Serializer output must fit the database layer (catches key mismatches)
# --------------------------------------------------------------------------- #
class TestSerializerToDatabase:
    def test_full_message_roundtrip(self, arc):
        msg = f.fake_message(
            f.snowflake_at(f.at()), 10,
            mentions=[f.fake_user(2, "bob")], raw_role_mentions=[5],
            attachments=[SimpleNamespace(id=1, filename="a.png", url="u", proxy_url="p", size=1,
                                         content_type="image/png", width=1, height=1,
                                         description=None, is_spoiler=lambda: False)],
            embeds=[f.FakeEmbed(title="t")],
            stickers=[SimpleNamespace(id=7, name="wave", format=discord.StickerFormatType.png)],
            reactions=[SimpleNamespace(emoji="👍", count=3, me=False)],
            reference=SimpleNamespace(message_id=1, channel_id=10, guild_id=9000))
        assert arc.insert_message(serialize_message(msg)) is True
        assert arc.db.execute("SELECT COUNT(*) FROM message_reactions").fetchone()[0] == 1
        assert arc.db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 2

    def test_structure_roundtrip(self, arc):
        ch = f.FakeText(10, "general", category_id=None)
        g = f.fake_guild([ch], roles=[f.fake_role(9000, "@everyone", 0, True, 1071698660929)],
                         system_channel_id=10)
        arc.write_structure(serialize_guild(g), [serialize_role(r) for r in g._roles],
                            [serialize_channel(ch)], {})
        assert arc.db.execute("SELECT permissions FROM roles").fetchone()[0] == "1071698660929"
        assert arc.db.execute("SELECT system_channel_id FROM guild").fetchone()[0] == 10
