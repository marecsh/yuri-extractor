"""Builders for test data: plain dicts (DB layer) and fake discord objects (serializers)."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Optional

import discord

from extract_yuri import iso

EPOCH_MS = 1420070400000


def snowflake_at(dt: datetime, seq: int = 0) -> int:
    """A real-looking snowflake for a given moment (so created_at matches the id)."""
    return ((int(dt.timestamp() * 1000) - EPOCH_MS) << 22) | seq


def at(year=2026, month=1, day=1, hour=12, minute=0, second=0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


def stamp(snowflake: int) -> str:
    return iso(discord.utils.snowflake_time(snowflake))


# --------------------------------------------------------------------------- #
# Plain dicts: what the serializers return and Archive consumes
# --------------------------------------------------------------------------- #
def user(id: int = 1, name: str = "alice", bot: bool = False,
         avatar_hash: Optional[str] = "abc") -> dict:
    return {
        "id": id, "name": name, "global_name": name.title(),
        "display_name": name.title(), "discriminator": "0", "bot": bot,
        "avatar_hash": avatar_hash,
        "avatar_url": f"https://cdn.example/{id}/{avatar_hash}.png" if avatar_hash else None,
    }


def message(id: int, channel_id: int = 10, author: Optional[dict] = None, **over: Any) -> dict:
    m = {
        "id": id, "channel_id": channel_id, "type": "default", "type_value": 0,
        "created_at": stamp(id), "edited_at": None,
        "author": author or user(1), "webhook_id": None,
        "content": f"hello {id}", "system_content": None,
        "pinned": False, "tts": False, "flags": 0, "mention_everyone": False,
        "mentions": [], "role_mentions": [], "channel_mentions": [],
        "reference": None, "attachments": [], "embeds": [], "stickers": [],
        "reactions": [], "forwarded_snapshots": [],
    }
    m.update(over)
    return m


def rich_message(id: int, channel_id: int = 10, **over: Any) -> dict:
    """A message with every kind of child row."""
    defaults = dict(
        mentions=[user(2, "bob")], role_mentions=[5], channel_mentions=[11],
        reference={"message_id": id - 1, "channel_id": channel_id, "guild_id": 9000,
                   "type": "default"},
        attachments=[{"id": id + 1, "filename": "a.png", "url": "https://cdn.example/a.png",
                      "proxy_url": "https://proxy.example/a.png", "size": 3,
                      "content_type": "image/png", "width": 1, "height": 1,
                      "description": None, "spoiler": False}],
        embeds=[{"title": "An embed", "type": "rich"}],
        stickers=[{"id": 7, "name": "wave", "format": "png"}],
        reactions=[
            {"emoji": {"id": None, "name": "👍", "animated": False}, "count": 2, "me": False},
            {"emoji": {"id": 99, "name": "party", "animated": True}, "count": 1, "me": True},
        ],
    )
    defaults.update(over)
    return message(id, channel_id, **defaults)


def guild_row(id: int = 9000, **over: Any) -> dict:
    g = {k: None for k in (
        "name", "description", "owner_id", "created_at", "icon_url", "banner_url",
        "splash_url", "discovery_splash_url", "vanity_url_code", "preferred_locale",
        "verification_level", "default_notifications", "explicit_content_filter",
        "mfa_level", "nsfw_level", "premium_tier", "premium_subscription_count",
        "afk_timeout", "afk_channel_id", "system_channel_id", "rules_channel_id",
        "public_updates_channel_id", "approximate_member_count", "max_members")}
    g.update(id=id, name="Test Guild", features=["COMMUNITY"], owner_id=1)
    g.update(over)
    return g


def role_row(id: int, name: str = "role", position: int = 1, is_default: bool = False,
             permissions: str = "0", **over: Any) -> dict:
    r = dict(id=id, name=name, color=0, hoist=False, position=position,
             permissions=permissions, managed=False, mentionable=False,
             is_default=is_default, icon_url=None, unicode_emoji=None,
             created_at=None, tags=None)
    r.update(over)
    return r


def channel_row(id: int, name: str = "general", type: str = "text", position: int = 0,
                category_id: Optional[int] = None, overwrites: Optional[list] = None,
                **over: Any) -> dict:
    c = dict(id=id, name=name, type=type, type_value=0, position=position,
             category_id=category_id, topic=None, nsfw=False, slowmode_delay=0,
             default_auto_archive_duration=None, bitrate=None, user_limit=None,
             rtc_region=None, available_tags=None, created_at=None,
             overwrites=overwrites or [])
    c.update(over)
    return c


def overwrite(target_id: int, type: str = "role", allow: str = "0", deny: str = "0") -> dict:
    return {"id": target_id, "type": type, "allow": allow, "deny": deny}


# --------------------------------------------------------------------------- #
# Fake discord.py objects (for serializer / exporter tests)
# --------------------------------------------------------------------------- #
def fake_user(id: int = 1, name: str = "alice", bot: bool = False,
              avatar_hash: Optional[str] = "abc", display_name: Optional[str] = None,
              discriminator: str = "0") -> SimpleNamespace:
    avatar = SimpleNamespace(key=avatar_hash,
                             url=f"https://cdn.example/{id}/{avatar_hash}.png") if avatar_hash else None
    return SimpleNamespace(id=id, name=name, global_name=name.title(),
                           display_name=display_name or name.title(),
                           discriminator=discriminator, bot=bot, avatar=avatar)


def fake_message(id: int, channel_id: int = 10, **over: Any) -> SimpleNamespace:
    m = SimpleNamespace(
        id=id, channel=SimpleNamespace(id=channel_id),
        type=discord.MessageType.default,
        created_at=discord.utils.snowflake_time(id), edited_at=None,
        author=fake_user(1), webhook_id=None, content=f"hello {id}",
        system_content="", pinned=False, tts=False, flags=SimpleNamespace(value=0),
        mention_everyone=False, mentions=[], raw_role_mentions=[],
        raw_channel_mentions=[], reference=None, attachments=[], embeds=[],
        stickers=[], reactions=[],
    )
    for k, v in over.items():
        setattr(m, k, v)
    return m


class FakeEmbed:
    def __init__(self, **data: Any):
        self._data = data

    def to_dict(self) -> dict:
        return dict(self._data)


class ScriptedHistory:
    """history() that behaves like Discord's: oldest first, honours `after` and `limit`.

    Options
      fail_after   raise `fail_with` once this many messages have been yielded
      ignore_after behave like a server that ignores the `after` cursor
      slow         await between messages so tests can cancel mid-export
    """

    def _script(self, messages, fail_after=None, fail_with=None, ignore_after=False, slow=False):
        self.messages = sorted(messages, key=lambda m: m.id)
        self.fail_after, self.fail_with = fail_after, fail_with
        self.ignore_after, self.slow = ignore_after, slow
        self.history_calls: list[Optional[int]] = []
        self.history_limits: list[Optional[int]] = []
        self.yielded = 0

    async def history(self, limit=None, after=None, oldest_first=True):
        assert oldest_first is True
        self.history_calls.append(after.id if after is not None else None)
        self.history_limits.append(limit)
        if self.fail_after == 0:          # Discord rejects the very first request
            raise self.fail_with
        n = 0
        for m in self.messages:
            if after is not None and not self.ignore_after and m.id <= after.id:
                continue
            if self.fail_after is not None and n >= self.fail_after:
                raise self.fail_with
            if limit is not None and n >= limit:
                return
            if self.slow:
                import asyncio
                await asyncio.sleep(0)
            n += 1
            self.yielded += 1
            yield m


async def _agen(items, error=None):
    if error is not None:
        raise error
    for it in items:
        yield it


class FakeText(ScriptedHistory, discord.TextChannel):
    """A real TextChannel subclass (so isinstance works) with scripted history and threads."""

    def __init__(self, id: int, name: str, messages=(), position: int = 0,
                 category_id: Optional[int] = None, archived=(), archived_private=(),
                 archived_error: Optional[BaseException] = None,
                 private_error: Optional[BaseException] = None, **script):
        # Attributes discord.py's own properties/serializers read.
        self.id, self.name, self.topic, self.nsfw = id, name, None, False
        self.category_id, self.position, self.slowmode_delay = category_id, position, 0
        self.default_auto_archive_duration = 1440
        self._overwrites = []
        self._type = discord.ChannelType.text.value
        self.guild = SimpleNamespace(get_role=lambda i: None, get_member=lambda i: None)
        self._script(messages, **script)
        self._archived, self._archived_private = list(archived), list(archived_private)
        self._archived_error, self._private_error = archived_error, private_error

    def archived_threads(self, *, private=False, joined=False, limit=100, before=None):
        if private:
            return _agen(self._archived_private, self._private_error)
        return _agen(self._archived, self._archived_error)


class FakeForum(ScriptedHistory, discord.ForumChannel):
    """A real ForumChannel subclass: owns threads (posts), has no messages of its own."""

    def __init__(self, id: int, name: str, archived=(), position: int = 0,
                 archived_error: Optional[BaseException] = None):
        self.id, self.name, self.topic, self.nsfw = id, name, None, False
        self.position, self.category_id, self.slowmode_delay = position, None, 0
        self.default_auto_archive_duration = 1440
        self._overwrites, self._available_tags = [], {}
        self._type = discord.ChannelType.forum.value
        self.guild = SimpleNamespace(get_role=lambda i: None, get_member=lambda i: None)
        self._script([])
        self._archived, self._archived_error = list(archived), archived_error

    def archived_threads(self, *, limit=100, before=None):
        return _agen(self._archived, self._archived_error)


class FakeThread(ScriptedHistory):
    def __init__(self, id: int, name: str, parent_id: int, messages=(), archived: bool = False,
                 type=discord.ChannelType.public_thread, applied_tags=None, **script):
        self.id, self.name, self.parent_id, self.type = id, name, parent_id, type
        self.owner_id, self.archived, self.locked = 1, archived, False
        self.archive_timestamp = at(2026, 1, 9) if archived else None
        self.archiver_id = 1 if archived else None
        self.auto_archive_duration, self.message_count, self.member_count = 1440, 3, 2
        self.slowmode_delay, self.invitable = 0, True
        self.flags = SimpleNamespace(value=0)
        self.created_at = discord.utils.snowflake_time(id)
        self._applied_tags = applied_tags
        for m in messages:           # messages fetched from a thread carry the thread's id
            m.channel = SimpleNamespace(id=id)
        self._script(messages, **script)


def http_error(cls, status: int = 500, reason: str = "Server Error", text: str = "boom"):
    return cls(SimpleNamespace(status=status, reason=reason), text)


def fake_role(id: int, name: str = "role", position: int = 1, default: bool = False,
              permissions: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        id=id, name=name, color=SimpleNamespace(value=0), hoist=False, position=position,
        permissions=discord.Permissions(permissions), managed=False, mentionable=False,
        is_default=lambda: default, icon=None, unicode_emoji=None,
        created_at=at(), tags=None)


class FakeGuild(SimpleNamespace):
    def _maybe_raise(self, name):
        exc = self._raises.get(name)
        if exc is not None:
            raise exc

    async def fetch_roles(self):
        return self._roles

    async def fetch_channels(self):
        return self._channels

    async def fetch_emojis(self):
        self._maybe_raise("fetch_emojis")
        return self._emojis

    async def fetch_stickers(self):
        self._maybe_raise("fetch_stickers")
        return self._stickers

    async def fetch_scheduled_events(self, with_counts=True):
        self._maybe_raise("fetch_scheduled_events")
        return self._events

    async def webhooks(self):
        self._maybe_raise("webhooks")
        return self._webhooks

    async def active_threads(self):
        self._maybe_raise("active_threads")
        return self._active_threads

    async def fetch_members(self, limit=None):
        self._maybe_raise("fetch_members")
        for m in self._members:
            yield m


def fake_guild(channels, roles=None, id: int = 9000, name: str = "Test Guild",
               system_channel_id: Optional[int] = None, emojis=(), stickers=(), events=(),
               webhooks=(), active_threads=(), members=(), raises=None) -> FakeGuild:
    return FakeGuild(
        id=id, name=name, description="A guild", owner_id=1, created_at=at(),
        icon=None, banner=None, splash=None, discovery_splash=None,
        features=["COMMUNITY"], vanity_url_code=None,
        preferred_locale=discord.Locale.american_english,
        verification_level=discord.VerificationLevel.low,
        default_notifications=discord.NotificationLevel.only_mentions,
        explicit_content_filter=discord.ContentFilter.disabled,
        mfa_level=discord.MFALevel.disabled, nsfw_level=discord.NSFWLevel.default,
        premium_tier=0, premium_subscription_count=0, afk_timeout=300,
        _afk_channel_id=None, _system_channel_id=system_channel_id,
        _rules_channel_id=None, _public_updates_channel_id=None,
        approximate_member_count=5, max_members=500000,
        _roles=roles if roles is not None else [fake_role(id, "@everyone", 0, True)],
        _channels=list(channels),
        _emojis=list(emojis), _stickers=list(stickers), _events=list(events),
        _webhooks=list(webhooks), _active_threads=list(active_threads),
        _members=list(members), _raises=raises or {},
    )


# --------------------------------------------------------------------------- #
# Phase 2 fakes
# --------------------------------------------------------------------------- #
def fake_guild_emoji(id: int, name: str = "party", animated: bool = False, role_ids=(),
                     creator: Optional[int] = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=id, name=name, animated=animated, available=True, managed=False, require_colons=True,
        roles=[SimpleNamespace(id=r) for r in role_ids], user=fake_user(creator) if creator else None,
        created_at=at(), url=f"https://cdn.example/emojis/{id}.{'gif' if animated else 'png'}")


def fake_guild_sticker(id: int, name: str = "wave") -> SimpleNamespace:
    return SimpleNamespace(
        id=id, name=name, description="waves", emoji="wave", format=discord.StickerFormatType.png,
        available=True, user=None, created_at=at(), url=f"https://cdn.example/stickers/{id}.png")


def fake_event(id: int, name: str = "Movie night") -> SimpleNamespace:
    return SimpleNamespace(
        id=id, name=name, description="popcorn", start_time=at(2026, 2, 1, 20), end_time=None,
        status=discord.EventStatus.scheduled, entity_type=discord.EntityType.external,
        privacy_level=discord.PrivacyLevel.guild_only, channel_id=None, location="the couch",
        creator_id=1, user_count=7, cover_image=None)


def fake_webhook(id: int, name: str = "Hook", channel_id: int = 10) -> SimpleNamespace:
    return SimpleNamespace(id=id, name=name, channel_id=channel_id, type=discord.WebhookType.incoming,
                           user=fake_user(1), application_id=None, avatar=None,
                           token="SECRET-TOKEN", url="https://discord.com/api/webhooks/1/SECRET-TOKEN")


def fake_member(id: int, name: str = "alice", nick=None, role_ids=(), joined=None) -> SimpleNamespace:
    u = fake_user(id, name)
    roles = [SimpleNamespace(id=9000, is_default=lambda: True)] + [
        SimpleNamespace(id=r, is_default=lambda: False) for r in role_ids]
    return SimpleNamespace(
        **vars(u), nick=nick, guild_avatar=None, joined_at=joined or at(2025, 6, 1),
        premium_since=None, pending=False, timed_out_until=None,
        flags=SimpleNamespace(value=0), roles=roles)


class FakeReaction:
    def __init__(self, emoji, users=(), error: Optional[BaseException] = None):
        self.emoji, self._users, self._error = emoji, list(users), error
        self.users_calls = 0

    def users(self, limit=None, after=None, type=None):
        self.users_calls += 1
        return _agen(self._users, self._error)


class FakePartialClient:
    """Stands in for discord.Client.get_partial_messageable(...).fetch_message(...)."""

    def __init__(self, messages: Optional[dict] = None, errors: Optional[dict] = None):
        self.messages = messages or {}       # message_id -> fake message
        self.errors = errors or {}           # message_id -> exception
        self.fetches: list[tuple[int, int]] = []

    def get_partial_messageable(self, channel_id, guild_id=None, type=None):
        outer = self

        class Partial:
            async def fetch_message(self, message_id):
                outer.fetches.append((channel_id, message_id))
                if message_id in outer.errors:
                    raise outer.errors[message_id]
                return outer.messages[message_id]
        return Partial()


# --------------------------------------------------------------------------- #
# Phase 2 dict rows (what the serializers return)
# --------------------------------------------------------------------------- #
def thread_row(id: int, parent_id: int = 10, name: str = "a thread", **over: Any) -> dict:
    t = dict(id=id, parent_id=parent_id, name=name, type="public_thread", owner_id=1,
             archived=False, locked=False, archived_at=None, archiver_id=None,
             auto_archive_duration=1440, created_at=stamp(id), message_count=2, member_count=1,
             slowmode_delay=0, invitable=True, applied_tags=None, flags=0)
    t.update(over)
    return t


def emoji_row(id: int, name: str = "party", animated: bool = False, **over: Any) -> dict:
    e = dict(id=id, name=name, animated=animated, available=True, managed=False,
             require_colons=True, role_ids=[], creator_id=None, created_at=None,
             url=f"https://cdn.example/emojis/{id}.png")
    e.update(over)
    return e


def sticker_row(id: int, name: str = "wave", **over: Any) -> dict:
    st = dict(id=id, name=name, description="d", emoji="wave", format="png", available=True,
              creator_id=None, created_at=None, url=f"https://cdn.example/stickers/{id}.png")
    st.update(over)
    return st


def member_dict(id: int, name: str = "alice", roles=(5,), **over: Any) -> dict:
    m = dict(user=user(id, name), nick=None, guild_avatar_hash=None,
             joined_at="2025-06-01T12:00:00+00:00", premium_since=None, pending=False,
             timed_out_until=None, flags=0, roles=list(roles))
    m.update(over)
    return m
