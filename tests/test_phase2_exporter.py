"""Exporter phases added in Phase 2: extras, threads/forum posts, members, reaction users, media."""
import asyncio
import hashlib

import discord
import pytest

import factories as f
import media as media_mod
import verify_archive
from extract_yuri import Exporter, Options


def make(arc, guild=None, client=None, only=(), limit=None, **opts):
    return Exporter(guild or f.fake_guild([]), arc, set(only), 2, False, limit,
                    client=client, options=Options(**opts))


def msgs(first, n, channel_id):
    return [f.fake_message(first + i, channel_id) for i in range(n)]


def count(arc, table, where="1=1", *params):
    return arc.db.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]


def http_exc(cls=discord.HTTPException, status=500):
    return f.http_error(cls, status, "reason", "text")


# --------------------------------------------------------------------------- #
class TestExtras:
    def test_everything_is_exported(self, arc):
        g = f.fake_guild([], emojis=[f.fake_guild_emoji(1), f.fake_guild_emoji(2, "b", True)],
                         stickers=[f.fake_guild_sticker(7)], events=[f.fake_event(3)],
                         webhooks=[f.fake_webhook(4)])
        asyncio.run(make(arc, g).export_extras())
        assert (count(arc, "emojis"), count(arc, "stickers"), count(arc, "scheduled_events"),
                count(arc, "webhooks")) == (2, 1, 1, 1)

    def test_one_failing_call_does_not_block_the_others(self, arc):
        g = f.fake_guild([], emojis=[f.fake_guild_emoji(1)], events=[f.fake_event(3)],
                         raises={"fetch_emojis": http_exc(), "webhooks": http_exc(discord.Forbidden, 403)})
        asyncio.run(make(arc, g).export_extras())
        assert count(arc, "emojis") == 0 and count(arc, "scheduled_events") == 1

    def test_webhook_token_never_reaches_the_database(self, arc):
        g = f.fake_guild([], webhooks=[f.fake_webhook(4)])
        asyncio.run(make(arc, g).export_extras())
        dump = "\n".join(arc.db.iterdump())
        assert "SECRET-TOKEN" not in dump


# --------------------------------------------------------------------------- #
class TestThreads:
    def test_active_thread_messages_are_exported(self, arc):
        parent = f.FakeText(10, "general", [])
        th = f.FakeThread(f.snowflake_at(f.at(2026, 1, 2)), "idea", 10, msgs(5000, 3, 0))
        g = f.fake_guild([parent], active_threads=[th])
        results = asyncio.run(make(arc, g).export_threads([parent]))
        assert [(r["name"], r["status"], r["total_messages"]) for r in results] == [("idea", "complete", 3)]
        assert arc.channel_progress(th.id) == (5002, 3)
        assert count(arc, "threads", "id=? AND parent_id=10", th.id) == 1
        st = arc.db.execute("SELECT * FROM export_state WHERE channel_id=?", (th.id,)).fetchone()
        assert (st["channel_name"], st["status"]) == ("idea", "complete")

    def test_archived_public_private_and_forum_threads_are_found(self, arc):
        a = f.FakeThread(101 << 22, "archived public", 10, msgs(6000, 1, 0), archived=True)
        b = f.FakeThread(102 << 22, "archived private", 10, msgs(6100, 1, 0), archived=True,
                         type=discord.ChannelType.private_thread)
        c = f.FakeThread(103 << 22, "forum post", 7, msgs(6200, 2, 0), archived=True)
        text = f.FakeText(10, "general", [], archived=[a], archived_private=[b])
        forum = f.FakeForum(7, "help", archived=[c])
        results = asyncio.run(make(arc, f.fake_guild([text, forum])).export_threads([text, forum]))
        assert sorted(r["name"] for r in results) == ["archived private", "archived public", "forum post"]
        assert {r[0] for r in arc.db.execute("SELECT type FROM threads")} == {
            "public_thread", "private_thread"}
        assert count(arc, "messages") == 4

    def test_thread_listed_as_active_and_archived_is_exported_once(self, arc):
        th = f.FakeThread(101 << 22, "dup", 10, msgs(6000, 2, 0))
        text = f.FakeText(10, "general", [], archived=[th])
        g = f.fake_guild([text], active_threads=[th])
        results = asyncio.run(make(arc, g).export_threads([text]))
        assert len(results) == 1 and count(arc, "threads") == 1

    def test_missing_private_thread_permission_is_tolerated(self, arc):
        pub = f.FakeThread(101 << 22, "public", 10, msgs(6000, 1, 0), archived=True)
        text = f.FakeText(10, "general", [], archived=[pub],
                          private_error=http_exc(discord.Forbidden, 403))
        results = asyncio.run(make(arc, f.fake_guild([text])).export_threads([text]))
        assert [r["name"] for r in results] == ["public"]

    def test_unreadable_archive_listing_is_tolerated(self, arc):
        text = f.FakeText(10, "general", [], archived_error=http_exc(discord.Forbidden, 403))
        ok = f.FakeText(11, "ok", [], archived=[f.FakeThread(101 << 22, "t", 11, msgs(6000, 1, 0), archived=True)])
        results = asyncio.run(make(arc, f.fake_guild([text, ok])).export_threads([text, ok]))
        assert [r["name"] for r in results] == ["t"]

    def test_active_thread_listing_failure_is_tolerated(self, arc):
        text = f.FakeText(10, "general", [], archived=[f.FakeThread(101 << 22, "t", 10, msgs(6000, 1, 0))])
        g = f.fake_guild([text], raises={"active_threads": http_exc()})
        assert len(asyncio.run(make(arc, g).export_threads([text]))) == 1

    def test_channels_filter_selects_by_parent(self, arc):
        t10 = f.FakeThread(101 << 22, "in ten", 10, msgs(6000, 1, 0), archived=True)
        t11 = f.FakeThread(102 << 22, "in eleven", 11, msgs(6100, 1, 0), archived=True)
        active11 = f.FakeThread(103 << 22, "active eleven", 11, msgs(6200, 1, 0))
        a, b = f.FakeText(10, "a", [], archived=[t10]), f.FakeText(11, "b", [], archived=[t11])
        g = f.fake_guild([a, b], active_threads=[active11])
        results = asyncio.run(make(arc, g, only={10}).export_threads([a, b]))
        assert [r["name"] for r in results] == ["in ten"]

    def test_a_thread_can_be_selected_directly(self, arc):
        active = f.FakeThread(103 << 22, "wanted", 11, msgs(6200, 1, 0))
        g = f.fake_guild([], active_threads=[active])
        results = asyncio.run(make(arc, g, only={103 << 22}).export_threads([]))
        assert [r["name"] for r in results] == ["wanted"]

    def test_limit_applies_to_each_thread(self, arc):
        th = f.FakeThread(103 << 22, "long", 10, msgs(6200, 5, 0))
        g = f.fake_guild([], active_threads=[th])
        results = asyncio.run(make(arc, g, limit=2).export_threads([]))
        assert (results[0]["status"], results[0]["total_messages"]) == ("limited", 2)

    def test_rerun_updates_thread_metadata_and_fetches_only_new_messages(self, arc):
        data = msgs(6200, 2, 0)
        th = f.FakeThread(103 << 22, "t", 10, data)
        asyncio.run(make(arc, f.fake_guild([], active_threads=[th])).export_threads([]))
        later = f.FakeThread(103 << 22, "t (closed)", 10, data + msgs(6300, 1, 0), archived=True)
        asyncio.run(make(arc, f.fake_guild([], active_threads=[later])).export_threads([]))
        row = arc.db.execute("SELECT name, archived FROM threads").fetchone()
        assert (row["name"], row["archived"]) == ("t (closed)", 1)
        assert later.history_calls == [6201] and arc.channel_progress(103 << 22) == (6300, 3)

    def test_run_exports_threads_unless_disabled(self, arc):
        def build():
            parent = f.FakeText(10, "general", msgs(1000, 2, 10))
            th = f.FakeThread(103 << 22, "t", 10, msgs(6200, 2, 0))
            return f.fake_guild([parent], active_threads=[th])

        asyncio.run(make(arc, build()).run())
        assert count(arc, "threads") == 1 and count(arc, "messages") == 4

    def test_no_threads_option(self, arc):
        parent = f.FakeText(10, "general", msgs(1000, 2, 10))
        g = f.fake_guild([parent], raises={"active_threads": AssertionError("must not be called")})
        asyncio.run(make(arc, g, threads=False).run())
        assert count(arc, "threads") == 0 and count(arc, "messages") == 2


# --------------------------------------------------------------------------- #
class TestMembers:
    def test_snapshot(self, arc):
        g = f.fake_guild([], members=[f.fake_member(1, "alice", role_ids=(5,)), f.fake_member(2, "bob")])
        asyncio.run(make(arc, g).export_members())
        assert count(arc, "members") == 2 and count(arc, "member_roles") == 1
        assert count(arc, "users") == 2

    @pytest.mark.parametrize("exc", [discord.ClientException("Intents.members must be enabled"),
                                     http_exc(discord.Forbidden, 403)])
    def test_missing_intent_keeps_the_previous_snapshot(self, arc, exc):
        arc.replace_members([f.member_dict(1)])
        g = f.fake_guild([], raises={"fetch_members": exc})
        asyncio.run(make(arc, g).export_members())
        assert count(arc, "members") == 1

    def test_only_when_enabled(self, arc):
        parent = f.FakeText(10, "general", msgs(1000, 1, 10))
        g = f.fake_guild([parent], members=[f.fake_member(1)],
                         raises={})
        asyncio.run(make(arc, g).run())
        assert count(arc, "members") == 0
        asyncio.run(make(arc, g, members=True).run())
        assert count(arc, "members") == 1


# --------------------------------------------------------------------------- #
class TestReactionUsers:
    def seed(self, arc):
        arc.insert_message(f.rich_message(100, 10))     # reactions: 👍 and custom 99
        arc.insert_message(f.message(101, 10))          # none

    def client(self, **kw):
        like = f.FakeReaction("👍", [f.fake_user(1), f.fake_user(3, "carol")])
        party = f.FakeReaction(discord.PartialEmoji(name="party", id=99, animated=True),
                               [f.fake_user(2, "bob")])
        msg = f.fake_message(100, 10, reactions=[like, party])
        return f.FakePartialClient({100: msg}, **kw), like, party

    def test_fetches_and_stores_users(self, arc):
        self.seed(arc)
        client, like, party = self.client()
        asyncio.run(make(arc, client=client).export_reaction_users())
        got = {(r["emoji_key"], r["user_id"]) for r in arc.db.execute("SELECT * FROM reaction_users")}
        assert got == {("u:👍", 1), ("u:👍", 3), ("c:99", 2)}
        assert client.fetches == [(10, 100)]                      # one fetch per message
        assert count(arc, "message_reactions", "users_fetched = 1") == 2

    def test_second_run_does_nothing(self, arc):
        self.seed(arc)
        client, like, party = self.client()
        e = make(arc, client=client)
        asyncio.run(e.export_reaction_users())
        asyncio.run(e.export_reaction_users())
        assert client.fetches == [(10, 100)] and like.users_calls == 1

    def test_deleted_message_is_recorded(self, arc):
        self.seed(arc)
        client = f.FakePartialClient(errors={100: http_exc(discord.NotFound, 404)})
        asyncio.run(make(arc, client=client).export_reaction_users())
        assert count(arc, "message_reactions", "users_fetched = 2") == 2
        asyncio.run(make(arc, client=client).export_reaction_users())
        assert len(client.fetches) == 1                            # not asked again

    def test_reaction_removed_since_export_leaves_no_users(self, arc):
        self.seed(arc)
        like = f.FakeReaction("👍", [f.fake_user(1)])
        client = f.FakePartialClient({100: f.fake_message(100, 10, reactions=[like])})   # party gone
        asyncio.run(make(arc, client=client).export_reaction_users())
        assert count(arc, "reaction_users", "emoji_key='c:99'") == 0
        assert count(arc, "message_reactions", "emoji_key='c:99' AND users_fetched = 1") == 1

    def test_api_error_leaves_the_message_pending_for_the_next_run(self, arc):
        self.seed(arc)
        broken = f.FakeReaction("👍", error=http_exc())
        client = f.FakePartialClient({100: f.fake_message(100, 10, reactions=[broken])})
        asyncio.run(make(arc, client=client).export_reaction_users())
        assert count(arc, "message_reactions", "users_fetched = 0") == 2
        assert count(arc, "reaction_users") == 0

    def test_no_access_leaves_the_message_pending(self, arc):
        self.seed(arc)
        client = f.FakePartialClient(errors={100: http_exc(discord.Forbidden, 403)})
        asyncio.run(make(arc, client=client).export_reaction_users())
        assert count(arc, "message_reactions", "users_fetched = 0") == 2

    def test_channel_filter(self, arc):
        arc.insert_message(f.rich_message(100, 10))
        arc.insert_message(f.rich_message(200, 11))
        arc.upsert_threads([f.thread_row(300, parent_id=10)])
        arc.insert_message(f.rich_message(301, 300))
        msgs_by_id = {i: f.fake_message(i, c, reactions=[]) for i, c in ((100, 10), (200, 11), (301, 300))}
        client = f.FakePartialClient(msgs_by_id)
        asyncio.run(make(arc, client=client, only={10}).export_reaction_users())
        assert sorted(client.fetches) == [(10, 100), (300, 301)]    # channel 10 and its thread

    def test_needs_a_client(self, arc):
        self.seed(arc)
        asyncio.run(make(arc, client=None).export_reaction_users())
        assert count(arc, "message_reactions", "users_fetched = 0") == 2

    def test_run_wires_the_phase_in_only_when_enabled(self, arc):
        parent = f.FakeText(10, "general", [f.fake_message(1000, 10, reactions=[
            SimpleReaction("👍")])])
        client, like, party = self.client()
        client.messages = {1000: f.fake_message(1000, 10, reactions=[f.FakeReaction("👍", [f.fake_user(5, "eve")])])}
        asyncio.run(make(arc, f.fake_guild([parent]), client=client).run())
        assert count(arc, "reaction_users") == 0
        asyncio.run(make(arc, f.fake_guild([parent]), client=client, reactions=True).run())
        assert count(arc, "reaction_users") == 1


class SimpleReaction:
    """A reaction as it appears on a message from history(): emoji, count, me."""
    def __init__(self, emoji):
        self.emoji, self.count, self.me = emoji, 1, False


# --------------------------------------------------------------------------- #
class TestMediaPhase:
    PNG = b"\x89PNG-bytes"

    def http(self, mapping):
        from test_media import FakeHttp, FakeResponse
        return FakeHttp({u: FakeResponse(body=b) if isinstance(b, bytes) else b for u, b in mapping.items()})

    def seed(self, arc):
        arc.insert_message(f.message(100, 10, attachments=[
            {"id": 101, "filename": "a.png", "url": "https://cdn.example/a.png?ex=old", "proxy_url": None,
             "size": 3, "content_type": "image/png", "width": 1, "height": 1,
             "description": None, "spoiler": False}]))

    def test_download_media_uses_the_archive_media_folder(self, arc, tmp_path):
        self.seed(arc)
        http = self.http({"https://cdn.example/a.png?ex=old": self.PNG})
        e = make(arc, media=True, media_kinds=("attachment",), media_opener=http)
        asyncio.run(e.download_media())
        sha = hashlib.sha256(self.PNG).hexdigest()
        assert (arc.media_dir / sha[:2] / f"{sha}.png").read_bytes() == self.PNG
        assert arc.media_dir == arc.path.with_name("test_media")

    def test_expired_attachment_is_refreshed_through_discord(self, arc):
        from test_media import FakeResponse
        self.seed(arc)
        fresh = f.fake_message(100, 10, attachments=[
            __import__("types").SimpleNamespace(id=101, url="https://cdn.example/a.png?ex=new")])
        client = f.FakePartialClient({100: fresh})
        http = self.http({"https://cdn.example/a.png?ex=old": FakeResponse(404),
                          "https://cdn.example/a.png?ex=new": self.PNG})
        e = make(arc, client=client, media=True, media_kinds=("attachment",), media_opener=http)
        asyncio.run(e.download_media())
        assert client.fetches == [(10, 100)]
        assert arc.db.execute("SELECT status FROM media_items").fetchone()[0] == "ok"

    def test_refresh_when_the_message_is_gone(self, arc):
        from test_media import FakeResponse
        self.seed(arc)
        client = f.FakePartialClient(errors={100: http_exc(discord.NotFound, 404)})
        http = self.http({"https://cdn.example/a.png?ex=old": FakeResponse(404)})
        e = make(arc, client=client, media=True, media_kinds=("attachment",), media_opener=http)
        asyncio.run(e.download_media())
        assert arc.db.execute("SELECT status FROM media_items").fetchone()[0] == "failed"


# --------------------------------------------------------------------------- #
def test_full_run_with_every_option_produces_a_verified_archive(arc, tmp_path, capsys):
    """Everything on at once, then the verifier must find nothing wrong."""
    from test_media import FakeHttp, FakeResponse

    t0 = f.snowflake_at(f.at(2026, 1, 1), 1)
    t1 = f.snowflake_at(f.at(2026, 1, 2), 2)
    parent = f.FakeText(10, "general", [
        f.fake_message(t0, 10, reactions=[SimpleReaction("👍")],
                       attachments=[__import__("types").SimpleNamespace(
                           id=t0 + 1, filename="a.png", url="https://cdn.example/a.png", proxy_url=None,
                           size=9, content_type="image/png", width=1, height=1, description=None,
                           is_spoiler=lambda: False)])])
    thread = f.FakeThread(t1 + 8, "side quest", 10, [f.fake_message(t1, t1 + 8)])
    guild = f.fake_guild([parent], system_channel_id=10, active_threads=[thread],
                         emojis=[f.fake_guild_emoji(1)], stickers=[f.fake_guild_sticker(7)],
                         members=[f.fake_member(1, "alice")])
    client = f.FakePartialClient({t0: f.fake_message(t0, 10, reactions=[
        f.FakeReaction("👍", [f.fake_user(1), f.fake_user(2, "bob")])])})
    body = {"https://cdn.example/a.png": b"attachment!", "https://cdn.example/emojis/1.png": b"emoji!",
            "https://cdn.example/stickers/7.png": b"sticker!", "https://cdn.example/1/abc.png": b"avatar!"}
    http = FakeHttp({u: FakeResponse(body=b) for u, b in body.items()})
    opts = Options(reactions=True, members=True, media=True, media_opener=http)
    asyncio.run(Exporter(guild, arc, set(), 2, False, client=client, options=opts).run())
    arc.close()

    import sqlite3
    conn = verify_archive.open_readonly(arc.path)
    results = verify_archive.run_checks(conn, media_dir=arc.media_dir, deep=True)
    conn.close()
    bad = [(r.name, r.samples) for r in results if not r.passed and r.level != verify_archive.INFO]
    assert bad == []
    conn = sqlite3.connect(arc.path)
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2          # channel + thread
    assert conn.execute("SELECT COUNT(*) FROM reaction_users").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM media_items WHERE status='ok'").fetchone()[0] == 4
    conn.close()


def test_excluded_channels_and_their_threads_are_skipped(tmp_path):
    keep = f.FakeText(10, "general", [])
    skip = f.FakeText(11, "secret", [])
    threads = [f.FakeThread(100, "kept", 10, []), f.FakeThread(101, "hidden", 11, []),
               f.FakeThread(102, "excluded by id", 10, [])]
    guild = f.fake_guild([keep, skip], active_threads=threads)
    from extract_yuri import Archive
    arc = Archive(tmp_path / "x.db")
    exporter = Exporter(guild, arc, set(), 2, False, exclude_channels={11, 102})
    assert [c.id for c in exporter.message_channels([keep, skip])] == [10]
    assert set(asyncio.run(exporter.discover_threads([keep, skip]))) == {100}
    arc.close()
