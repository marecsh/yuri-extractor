"""Exporter orchestration: resume, incremental sync, error handling, interruption."""
import asyncio

import discord
import pytest

import factories as f
from conftest import write_structure
from extract_yuri import _KEEP, Exporter, fetch_asset


def msgs(first: int, n: int, channel_id: int = 10):
    return [f.fake_message(first + i, channel_id) for i in range(n)]


def exporter(arc, every=2, fresh=False, only=()):
    return Exporter(guild=None, archive=arc, only_channels=set(only),
                    checkpoint_every=every, fresh=fresh)


def export(arc, ch, **kw):
    return asyncio.run(exporter(arc, **kw).export_channel(ch))


def state(arc, channel_id=10):
    return arc.db.execute("SELECT * FROM export_state WHERE channel_id=?", (channel_id,)).fetchone()


class TestExportChannel:
    def test_full_export(self, arc):
        ch = f.FakeText(10, "general", msgs(1000, 5))
        r = export(arc, ch)
        assert (r["status"], r["new_messages"], r["total_messages"], r["error"]) == (
            "complete", 5, 5, None)
        assert arc.channel_progress(10) == (1004, 5)
        s = state(arc)
        assert (s["status"], s["last_message_id"], s["message_count"]) == ("complete", 1004, 5)
        assert ch.history_calls == [None]            # first run: no cursor

    def test_empty_channel_is_complete(self, arc):
        r = export(arc, f.FakeText(10, "empty", []))
        assert (r["status"], r["new_messages"]) == ("complete", 0)
        assert state(arc)["last_message_id"] is None

    def test_http_error_keeps_progress_then_resume_finishes(self, arc):
        data = msgs(1000, 5)
        broken = f.FakeText(10, "general", data, fail_after=3,
                            fail_with=f.http_error(discord.HTTPException, 500, "ISE", "boom"))
        r = export(arc, broken, every=2)
        assert r["status"] == "error" and "500" in r["error"]
        assert arc.channel_progress(10) == (1002, 3)              # nothing lost
        assert state(arc)["status"] == "error"

        healthy = f.FakeText(10, "general", data)
        r = export(arc, healthy, every=2)
        assert (r["status"], r["new_messages"], r["total_messages"]) == ("complete", 2, 5)
        assert healthy.history_calls == [1002]                    # resumed after last archived id
        assert arc.channel_progress(10) == (1004, 5)

    def test_forbidden_is_recorded_not_raised(self, arc):
        ch = f.FakeText(10, "secret", msgs(1000, 3), fail_after=0,
                        fail_with=f.http_error(discord.Forbidden, 403, "Forbidden", "Missing Access"))
        r = export(arc, ch)
        assert r["status"] == "forbidden" and "Read Message History" in r["error"]
        assert arc.channel_progress(10) == (None, 0)
        assert state(arc)["status"] == "forbidden"

    def test_incremental_sync_fetches_only_new_messages(self, arc):
        export(arc, f.FakeText(10, "general", msgs(1000, 3)))
        later = f.FakeText(10, "general", msgs(1000, 5))
        r = export(arc, later)
        assert (r["status"], r["new_messages"], r["total_messages"]) == ("complete", 2, 5)
        assert later.history_calls == [1002]

    def test_server_ignoring_cursor_does_not_duplicate(self, arc):
        data = msgs(1000, 4)
        export(arc, f.FakeText(10, "general", data))
        r = export(arc, f.FakeText(10, "general", data, ignore_after=True))
        assert (r["new_messages"], r["total_messages"]) == (0, 4)
        assert arc.channel_progress(10) == (1003, 4)
        assert state(arc)["message_count"] == 4

    def test_fresh_reexports_from_scratch(self, arc):
        data = msgs(1000, 3)
        export(arc, f.FakeText(10, "general", data))
        again = f.FakeText(10, "general", data)
        r = export(arc, again, fresh=True)
        assert (r["new_messages"], r["total_messages"]) == (3, 3)
        assert again.history_calls == [None]

    def test_fresh_only_touches_the_selected_channel(self, arc):
        export(arc, f.FakeText(10, "a", msgs(1000, 2, 10)))
        export(arc, f.FakeText(11, "b", msgs(2000, 2, 11)))
        export(arc, f.FakeText(10, "a", []), fresh=True)
        assert arc.channel_progress(10) == (None, 0)
        assert arc.channel_progress(11) == (2001, 2)

    def test_unexpected_exception_still_commits_whole_messages(self, arc):
        ch = f.FakeText(10, "general", msgs(1000, 5), fail_after=3,
                        fail_with=RuntimeError("bug"))
        with pytest.raises(RuntimeError):
            export(arc, ch, every=100)       # no periodic checkpoint happened yet
        assert not arc.db.in_transaction
        assert arc.channel_progress(10) == (1002, 3)
        s = state(arc)
        assert (s["status"], s["last_message_id"], s["message_count"]) == ("partial", 1002, 3)

    def test_cancellation_commits_progress(self, arc):
        ch = f.FakeText(10, "general", msgs(1000, 50), slow=True)

        async def scenario():
            task = asyncio.create_task(exporter(arc, every=100).export_channel(ch))
            while ch.yielded < 3:
                await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            return ch.yielded

        yielded = asyncio.run(scenario())
        assert not arc.db.in_transaction
        assert arc.channel_progress(10) == (1000 + yielded - 1, yielded)
        assert state(arc)["status"] == "partial"

    def test_resume_after_cancellation_completes_without_gaps(self, arc):
        data = msgs(1000, 20)
        ch = f.FakeText(10, "general", data, slow=True)

        async def interrupted():
            task = asyncio.create_task(exporter(arc, every=100).export_channel(ch))
            while ch.yielded < 7:
                await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(interrupted())
        r = export(arc, f.FakeText(10, "general", data))
        assert r["status"] == "complete"
        ids = [row[0] for row in arc.db.execute("SELECT id FROM messages ORDER BY id")]
        assert ids == [m.id for m in data]


class TestLimit:
    """--limit N: at most N archived messages per channel, oldest first, resumable."""

    def limited(self, arc, ch, limit, **kw):
        return asyncio.run(Exporter(None, arc, set(), kw.pop("every", 2), False, limit).export_channel(ch))

    def ids(self, arc, channel_id=10):
        return [r[0] for r in arc.db.execute(
            "SELECT id FROM messages WHERE channel_id=? ORDER BY id", (channel_id,))]

    def test_stops_at_the_limit_with_the_oldest_messages(self, arc):
        ch = f.FakeText(10, "general", msgs(1000, 8))
        r = self.limited(arc, ch, 3)
        assert (r["status"], r["new_messages"], r["total_messages"]) == ("limited", 3, 3)
        assert self.ids(arc) == [1000, 1001, 1002]
        assert state(arc)["status"] == "limited" and state(arc)["last_message_id"] == 1002

    def test_asks_discord_for_one_extra_message_to_detect_more_history(self, arc):
        ch = f.FakeText(10, "general", msgs(1000, 8))
        self.limited(arc, ch, 3)
        assert ch.history_limits == [4]

    def test_exactly_at_the_limit_is_complete_not_limited(self, arc):
        r = self.limited(arc, f.FakeText(10, "general", msgs(1000, 3)), 3)
        assert (r["status"], r["total_messages"]) == ("complete", 3)
        assert state(arc)["status"] == "complete"

    def test_limit_larger_than_channel_is_complete(self, arc):
        r = self.limited(arc, f.FakeText(10, "general", msgs(1000, 3)), 100)
        assert (r["status"], r["total_messages"]) == ("complete", 3)

    def test_raising_the_limit_continues_where_it_stopped(self, arc):
        data = msgs(1000, 8)
        self.limited(arc, f.FakeText(10, "general", data), 3)

        second = f.FakeText(10, "general", data)
        r = self.limited(arc, second, 6)
        assert (r["status"], r["new_messages"], r["total_messages"]) == ("limited", 3, 6)
        assert second.history_calls == [1002]                  # resumed after the cursor
        assert second.history_limits == [4]                    # limit counts the 3 already archived

        r = export(arc, f.FakeText(10, "general", data))        # no limit: finish the job
        assert (r["status"], r["total_messages"]) == ("complete", 8)
        assert self.ids(arc) == [m.id for m in data]

    def test_same_limit_again_is_a_noop(self, arc):
        data = msgs(1000, 8)
        self.limited(arc, f.FakeText(10, "general", data), 3)
        again = f.FakeText(10, "general", data)
        r = self.limited(arc, again, 3)
        assert (r["status"], r["new_messages"], r["total_messages"]) == ("limited", 0, 3)
        assert again.history_limits == [1]                     # just the probe for more history
        assert self.ids(arc) == [1000, 1001, 1002]

    def test_limit_below_what_is_archived_never_deletes(self, arc):
        data = msgs(1000, 6)
        export(arc, f.FakeText(10, "general", data[:5]))
        r = self.limited(arc, f.FakeText(10, "general", data), 2)
        assert (r["status"], r["new_messages"], r["total_messages"]) == ("limited", 0, 5)
        assert self.ids(arc) == [1000, 1001, 1002, 1003, 1004]

    def test_limit_applies_to_each_channel_separately(self, arc):
        a = f.FakeText(10, "a", msgs(1000, 5, 10))
        b = f.FakeText(11, "b", msgs(2000, 5, 11))
        self.limited(arc, a, 2)
        self.limited(arc, b, 2)
        assert (self.ids(arc, 10), self.ids(arc, 11)) == ([1000, 1001], [2000, 2001])

    def test_errors_still_win_over_limited(self, arc):
        ch = f.FakeText(10, "general", msgs(1000, 8), fail_after=1,
                        fail_with=f.http_error(discord.HTTPException, 500, "ISE", "boom"))
        r = self.limited(arc, ch, 5)
        assert r["status"] == "error" and arc.channel_progress(10) == (1000, 1)

    def test_fresh_with_limit_restarts_then_caps(self, arc):
        data = msgs(1000, 8)
        export(arc, f.FakeText(10, "general", data))
        r = asyncio.run(Exporter(None, arc, set(), 2, True, 2).export_channel(f.FakeText(10, "general", data)))
        assert (r["status"], r["total_messages"]) == ("limited", 2)
        assert self.ids(arc) == [1000, 1001]

    def test_run_only_touches_selected_channel_and_logs_limited(self, arc):
        a = f.FakeText(10, "a", msgs(1000, 5, 10), position=0)
        b = f.FakeText(11, "b", msgs(2000, 5, 11), position=1)
        asyncio.run(Exporter(f.fake_guild([a, b]), arc, {11}, 2, False, 3).run())
        assert self.ids(arc, 10) == [] and self.ids(arc, 11) == [2000, 2001, 2002]
        assert {r["channel_id"]: r["status"] for r in arc.db.execute("SELECT * FROM export_state")} == {
            11: "limited"}


class TestSelectionAndAssets:
    def test_message_channels_filters_and_orders(self, arc):
        a = f.FakeText(10, "a", position=2, category_id=20)
        b = f.FakeText(11, "b", position=1, category_id=20)
        c = f.FakeText(12, "c", position=0, category_id=5)
        voice_like = object()
        e = exporter(arc)
        assert [x.id for x in e.message_channels([a, voice_like, b, c])] == [12, 11, 10]
        only = exporter(arc, only={10, 12})
        assert [x.id for x in only.message_channels([a, voice_like, b, c])] == [12, 10]

    def test_fetch_asset(self):
        class Asset:
            url = "https://cdn.example/icons/1/abc.gif?size=1024"

            def __init__(self, data=b"GIF89a", exc=None):
                self._data, self._exc = data, exc

            async def read(self):
                if self._exc:
                    raise self._exc
                return self._data

        assert asyncio.run(fetch_asset(None, "icon")) is None
        assert asyncio.run(fetch_asset(Asset(), "icon")) == ("icon.gif", "image/gif", b"GIF89a")
        failing = Asset(exc=f.http_error(discord.HTTPException))
        assert asyncio.run(fetch_asset(failing, "icon")) is _KEEP


class TestRun:
    def test_run_exports_structure_and_all_channels(self, arc):
        ok = f.FakeText(10, "general", msgs(1000, 3, 10), position=0)
        locked = f.FakeText(11, "staff", [], position=1, fail_after=0,
                            fail_with=f.http_error(discord.Forbidden, 403, "Forbidden", "no"))
        guild = f.fake_guild([ok, locked], system_channel_id=10)
        asyncio.run(Exporter(guild, arc, set(), 2, False).run())

        assert arc.db.execute("SELECT name FROM guild").fetchone()[0] == "Test Guild"
        assert arc.db.execute("SELECT COUNT(*) FROM roles").fetchone()[0] == 1
        assert arc.db.execute("SELECT COUNT(*) FROM channels").fetchone()[0] == 2
        statuses = {r["channel_id"]: r["status"] for r in arc.db.execute("SELECT * FROM export_state")}
        assert statuses == {10: "complete", 11: "forbidden"}
        run = arc.db.execute("SELECT * FROM runs").fetchone()
        assert run["finished_at"] and run["new_messages"] == 3

    def test_run_records_finish_even_when_a_channel_crashes(self, arc):
        bad = f.FakeText(10, "general", msgs(1000, 2), fail_after=1, fail_with=RuntimeError("bug"))
        with pytest.raises(RuntimeError):
            asyncio.run(Exporter(f.fake_guild([bad]), arc, set(), 2, False).run())
        assert arc.db.execute("SELECT finished_at FROM runs").fetchone()[0] is not None
