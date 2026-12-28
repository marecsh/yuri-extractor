"""Argument parsing and amain() flow, with discord.Client replaced by a fake (no network)."""
import argparse
import asyncio
import sqlite3
import sys

import discord
import pytest

import factories as f
import extract_yuri as x
import media


def make_client(guild=None, login_exc=None, fetch_exc=None, guilds=(), partial=None):
    class FakeClient:
        instances = []

        def get_partial_messageable(self, *a, **k):
            return partial.get_partial_messageable(*a, **k)

        def __init__(self, *, intents):
            self.intents, self.closed = intents, False
            FakeClient.instances.append(self)

        async def login(self, token):
            if login_exc:
                raise login_exc
            self.token = token

        async def close(self):
            self.closed = True

        async def fetch_guild(self, guild_id, with_counts=False):
            if fetch_exc:
                raise fetch_exc
            return guild

        async def fetch_guilds(self, limit=None):
            for g in guilds:
                yield g

    return FakeClient


def args(tmp_path, **over):
    ns = dict(token=None, guild_id=9000, out=tmp_path, channels=[], checkpoint_every=2,
              fresh=False, limit=None, list_guilds=False, verbose=False,
              no_threads=False, reactions=False, members=False, media=False,
              media_kinds=media.ALL_KINDS, max_file_size=None, media_concurrency=4,
              everything=False, exclude_channels=[])
    ns.update(over)
    return argparse.Namespace(**ns)


class TestParseArgs:
    def test_defaults(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["prog", "--guild-id", "5"])
        a = x.parse_args()
        assert (a.guild_id, a.channels, a.checkpoint_every, a.fresh, str(a.out), a.limit) == (
            5, [], 200, False, "archive", None)

    def test_all_options(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["prog", "--guild-id", "5", "--channels", "1", "2",
                                          "--out", "o", "--checkpoint-every", "50", "--fresh", "-v"])
        a = x.parse_args()
        assert a.channels == [1, 2] and a.checkpoint_every == 50 and a.fresh and a.verbose


    def test_limit_option(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["prog", "--guild-id", "5", "--limit", "500"])
        assert x.parse_args().limit == 500

    @pytest.mark.parametrize("bad", ["0", "-3", "abc", "1.5"])
    def test_limit_must_be_a_positive_integer(self, monkeypatch, bad, capsys):
        monkeypatch.setattr(sys, "argv", ["prog", "--guild-id", "5", "--limit", bad])
        with pytest.raises(SystemExit) as exc:
            x.parse_args()
        assert exc.value.code == 2
        assert "--limit" in capsys.readouterr().err


class TestAmain:
    def test_requires_token(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
        assert asyncio.run(x.amain(args(tmp_path))) == 2

    def test_requires_guild_id_unless_listing(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
        assert asyncio.run(x.amain(args(tmp_path, guild_id=None))) == 2

    def test_env_token_wins_over_flag(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "from-env")
        client = make_client(guild=f.fake_guild([]))
        monkeypatch.setattr(discord, "Client", client)
        assert asyncio.run(x.amain(args(tmp_path, token="from-flag"))) == 0
        assert client.instances[0].token == "from-env"

    def test_bad_token(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "bad")
        client = make_client(login_exc=discord.LoginFailure("nope"))
        monkeypatch.setattr(discord, "Client", client)
        assert asyncio.run(x.amain(args(tmp_path))) == 1
        assert not list(tmp_path.glob("*.db"))               # nothing created

    @pytest.mark.parametrize("exc_cls,status", [(discord.NotFound, 404), (discord.Forbidden, 403)])
    def test_bot_not_in_guild(self, monkeypatch, tmp_path, exc_cls, status):
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
        client = make_client(fetch_exc=f.http_error(exc_cls, status, "x", "x"))
        monkeypatch.setattr(discord, "Client", client)
        assert asyncio.run(x.amain(args(tmp_path))) == 1
        assert client.instances[0].closed

    def test_list_guilds(self, monkeypatch, tmp_path, capsys):
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
        client = make_client(guilds=[f.FakeGuild(id=1, name="One"), f.FakeGuild(id=2, name="Two")])
        monkeypatch.setattr(discord, "Client", client)
        assert asyncio.run(x.amain(args(tmp_path, guild_id=None, list_guilds=True))) == 0
        assert capsys.readouterr().out.splitlines() == ["1\tOne", "2\tTwo"]

    def test_guilds_intent_is_enabled(self, monkeypatch, tmp_path):
        """Regression: discord.py warns 'Guilds intent seems to be disabled' otherwise."""
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
        client = make_client(guild=f.fake_guild([]))
        monkeypatch.setattr(discord, "Client", client)
        asyncio.run(x.amain(args(tmp_path)))
        assert client.instances[0].intents.guilds is True

    def test_end_to_end_creates_database(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
        ch = f.FakeText(10, "general", [f.fake_message(1000 + i, 10) for i in range(5)])
        guild = f.fake_guild([ch], system_channel_id=10)
        client = make_client(guild=guild)
        monkeypatch.setattr(discord, "Client", client)

        assert asyncio.run(x.amain(args(tmp_path / "out"))) == 0
        assert client.instances[0].closed

        db = sqlite3.connect(tmp_path / "out" / "9000.db")
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 5
        assert db.execute("SELECT status FROM export_state").fetchone()[0] == "complete"
        db.close()
        wal = tmp_path / "out" / "9000.db-wal"
        assert not wal.exists() or wal.stat().st_size == 0

    def test_channels_option_limits_export(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
        a = f.FakeText(10, "a", [f.fake_message(1000, 10)], position=0)
        b = f.FakeText(11, "b", [f.fake_message(2000, 11)], position=1)
        monkeypatch.setattr(discord, "Client", make_client(guild=f.fake_guild([a, b])))
        assert asyncio.run(x.amain(args(tmp_path, channels=[11]))) == 0
        db = sqlite3.connect(tmp_path / "9000.db")
        assert [r[0] for r in db.execute("SELECT DISTINCT channel_id FROM messages")] == [11]
        db.close()


def test_exporter_output_passes_verification(monkeypatch, tmp_path, capsys):
    """Whole pipeline: fake Discord -> amain -> database -> verify_archive."""
    import verify_archive

    monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
    ch = f.FakeText(10, "general", [
        f.fake_message(f.snowflake_at(f.at(2026, 1, d), d), 10,
                       mentions=[f.fake_user(2, "bob")]) for d in (1, 2, 3)])
    monkeypatch.setattr(discord, "Client", make_client(guild=f.fake_guild([ch], system_channel_id=10)))
    assert asyncio.run(x.amain(args(tmp_path))) == 0

    capsys.readouterr()
    assert verify_archive.main([str(tmp_path / "9000.db"), "--strict"]) == 0
    assert "0 error(s), 0 warning(s)." in capsys.readouterr().out


def test_limit_one_channel_end_to_end(monkeypatch, tmp_path, capsys):
    """`--channels 11 --limit 3`: only that channel, only 3 messages, flagged as limited."""
    import verify_archive

    monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
    a = f.FakeText(10, "a", [f.fake_message(1000 + i, 10) for i in range(6)], position=0)
    b = f.FakeText(11, "b", [f.fake_message(2000 + i, 11) for i in range(6)], position=1)
    monkeypatch.setattr(discord, "Client", make_client(guild=f.fake_guild([a, b])))

    assert asyncio.run(x.amain(args(tmp_path, channels=[11], limit=3))) == 0

    db = sqlite3.connect(tmp_path / "9000.db")
    assert [tuple(r) for r in db.execute("SELECT id FROM messages ORDER BY id")] == [
        (2000,), (2001,), (2002,)]                              # the *oldest* 3 of channel 11
    assert db.execute("SELECT status FROM export_state").fetchall() == [("limited",)]
    db.close()

    # The verifier calls it out as a warning (not an error): history is incomplete.
    capsys.readouterr()
    assert verify_archive.main([str(tmp_path / "9000.db")]) == 0
    out = capsys.readouterr().out
    assert "[WARN] channels_fully_exported" in out and "limited" in out
    assert verify_archive.main([str(tmp_path / "9000.db"), "--strict"]) == 1


# --------------------------------------------------------------------------- #
# Phase 2 flags
# --------------------------------------------------------------------------- #
class TestPhase2Args:
    def parse(self, monkeypatch, *argv):
        monkeypatch.setattr(sys, "argv", ["prog", "--guild-id", "5", *argv])
        return x.parse_args()

    def test_defaults(self, monkeypatch):
        a = self.parse(monkeypatch)
        assert (a.no_threads, a.reactions, a.members, a.media, a.everything) == (
            False, False, False, False, False)
        assert a.media_kinds == media.ALL_KINDS and a.max_file_size is None
        assert a.media_concurrency == 4

    def test_all_flags(self, monkeypatch):
        a = self.parse(monkeypatch, "--no-threads", "--reactions", "--members", "--media",
                       "--media-kinds", "attachment, emoji", "--max-file-size", "2.5",
                       "--media-concurrency", "8", "--all")
        assert (a.no_threads, a.reactions, a.members, a.media, a.everything) == (True,) * 5
        assert a.media_kinds == ("attachment", "emoji")
        assert (a.max_file_size, a.media_concurrency) == (2.5, 8)

    @pytest.mark.parametrize("flag,bad", [("--media-kinds", "attachments"), ("--media-kinds", ""),
                                          ("--max-file-size", "0"), ("--max-file-size", "-1"),
                                          ("--media-concurrency", "0")])
    def test_invalid_values_are_rejected(self, monkeypatch, capsys, flag, bad):
        with pytest.raises(SystemExit) as exc:
            self.parse(monkeypatch, flag, bad)
        assert exc.value.code == 2 and flag in capsys.readouterr().err


class TestPhase2Wiring:
    @pytest.fixture
    def spy(self, monkeypatch):
        seen = {}
        real = x.Exporter

        class Spy(real):
            def __init__(self, *a, **kw):
                seen["args"], seen["kw"] = a, kw
                super().__init__(*a, **kw)

        monkeypatch.setattr(x, "Exporter", Spy)
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
        return seen

    def run_amain(self, monkeypatch, tmp_path, **over):
        client = make_client(guild=f.fake_guild([f.FakeText(10, "a", [])]))
        monkeypatch.setattr(discord, "Client", client)
        assert asyncio.run(x.amain(args(tmp_path, **over))) == 0
        return client.instances[0]

    def test_defaults_export_threads_only(self, monkeypatch, tmp_path, spy):
        c = self.run_amain(monkeypatch, tmp_path)
        o = spy["kw"]["options"]
        assert (o.threads, o.reactions, o.members, o.media) == (True, False, False, False)
        assert c.intents.members is False and spy["kw"]["client"] is c

    def test_all_enables_everything_and_the_members_intent(self, monkeypatch, tmp_path, spy):
        c = self.run_amain(monkeypatch, tmp_path, everything=True, media_kinds=("attachment",))
        o = spy["kw"]["options"]
        assert (o.reactions, o.members, o.media) == (True, True, True)
        assert c.intents.members is True

    def test_members_flag_alone_sets_the_intent(self, monkeypatch, tmp_path, spy):
        c = self.run_amain(monkeypatch, tmp_path, members=True)
        assert c.intents.members is True and spy["kw"]["options"].members is True

    def test_no_threads_and_media_options(self, monkeypatch, tmp_path, spy):
        self.run_amain(monkeypatch, tmp_path, no_threads=True, max_file_size=2.5,
                       media_kinds=("emoji",), media_concurrency=7)
        o = spy["kw"]["options"]
        assert o.threads is False
        assert (o.max_file_bytes, o.media_kinds, o.media_concurrency) == (
            int(2.5 * 1048576), ("emoji",), 7)


def test_end_to_end_with_everything(monkeypatch, tmp_path, capsys):
    """--all through amain: threads, members, reaction users and media, then verified."""
    import types
    import verify_archive
    from test_media import FakeHttp, FakeResponse

    monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
    t0 = f.snowflake_at(f.at(2026, 1, 1), 1)
    attachment = types.SimpleNamespace(
        id=t0 + 1, filename="a.png", url="https://cdn.example/a.png", proxy_url=None, size=9,
        content_type="image/png", width=1, height=1, description=None, is_spoiler=lambda: False)
    parent = f.FakeText(10, "general", [f.fake_message(
        t0, 10, attachments=[attachment],
        reactions=[types.SimpleNamespace(emoji="👍", count=1, me=False)])])
    thread = f.FakeThread(f.snowflake_at(f.at(2026, 1, 2), 5), "side quest", 10,
                          [f.fake_message(f.snowflake_at(f.at(2026, 1, 2), 6), 0)])
    guild = f.fake_guild([parent], system_channel_id=10, active_threads=[thread],
                         members=[f.fake_member(1, "alice")], emojis=[f.fake_guild_emoji(1)])
    partial = f.FakePartialClient({t0: f.fake_message(t0, 10, reactions=[
        f.FakeReaction("👍", [f.fake_user(2, "bob")])])})
    monkeypatch.setattr(discord, "Client", make_client(guild=guild, partial=partial))
    http = FakeHttp({"https://cdn.example/a.png": FakeResponse(body=b"png!"),
                     "https://cdn.example/emojis/1.png": FakeResponse(body=b"emoji!")})
    monkeypatch.setattr(media, "aiohttp_opener", lambda session: http)

    ns = args(tmp_path, everything=True, media_kinds=("attachment", "emoji"))
    assert asyncio.run(x.amain(ns)) == 0

    db = sqlite3.connect(tmp_path / "9000.db")
    assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2
    assert db.execute("SELECT user_id FROM reaction_users").fetchall() == [(2,)]
    assert db.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM media_items WHERE status='ok'").fetchone()[0] == 2
    db.close()
    capsys.readouterr()
    assert verify_archive.main([str(tmp_path / "9000.db"), "--strict", "--deep"]) == 0
