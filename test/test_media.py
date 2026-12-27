"""The media downloader: dedupe, expired links, retries, size limits, resume. No real network."""
import asyncio
import hashlib
from contextlib import asynccontextmanager

import pytest

import factories as f
import media
from conftest import write_structure
from media import MediaDownloader, guess_extension, relative_path


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None, fail_midway=None):
        self.status, self.body, self.headers = status, body, dict(headers or {})
        self.fail_midway = fail_midway

    async def chunks(self, size=3):
        for i in range(0, len(self.body), size):
            if self.fail_midway is not None and i >= 3:
                raise self.fail_midway
            yield self.body[i:i + size]


class FakeHttp:
    """url -> response, or a list of responses consumed one per request."""

    def __init__(self, routes, delay=0.0):
        self.routes, self.calls, self.delay = routes, [], delay
        self.active = self.max_active = 0

    def __call__(self, url):
        return self._open(url)

    @asynccontextmanager
    async def _open(self, url):
        self.calls.append(url)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            r = self.routes[url]
            if isinstance(r, list):
                r = r.pop(0) if len(r) > 1 else r[0]
            if isinstance(r, BaseException):
                raise r
            yield r
        finally:
            self.active -= 1


class Sleeps:
    def __init__(self):
        self.calls = []

    async def __call__(self, seconds):
        self.calls.append(seconds)


@pytest.fixture
def seeded(arc):
    """An archive with an attachment (msg 100, channel 10), an emoji and a sticker."""
    write_structure(arc)
    arc.write_expressions([f.emoji_row(1, url="https://cdn.example/emojis/1.png")],
                          [f.sticker_row(2, url="https://cdn.example/stickers/2.png")])
    arc.insert_message(f.message(100, 10, attachments=[
        {"id": 101, "filename": "a.png", "url": "https://cdn.example/a.png?ex=old", "proxy_url": None,
         "size": 3, "content_type": "image/png", "width": 1, "height": 1,
         "description": None, "spoiler": False}]))
    return arc


def run(arc, http, tmp_path, **kw):
    kw.setdefault("sleep", Sleeps())
    dl = MediaDownloader(arc, tmp_path / "media", opener=http, **kw)
    stats = asyncio.run(dl.run())
    return dl, stats


def item(arc, kind, ref):
    return arc.db.execute("SELECT * FROM media_items WHERE kind=? AND ref=?", (kind, ref)).fetchone()


THREE_KINDS = ("attachment", "emoji", "sticker")   # the fixture also has an avatar: not wanted here
PNG = b"\x89PNG-image-bytes"
SHA = hashlib.sha256(PNG).hexdigest()


class TestHelpers:
    def test_extension(self):
        assert guess_extension("https://x/a/b.PNG?ex=1", None) == ".png"
        assert guess_extension("https://x/a/noext", "image/gif") == ".gif"
        assert guess_extension("https://x/a/noext", "image/png; charset=x") == ".png"
        assert guess_extension("https://x/a/file.verylongext", None) == ""
        assert guess_extension("https://x/a", None) == ""

    def test_relative_path(self):
        assert relative_path("abcdef", ".png") == "ab/abcdef.png"


class TestDownload:
    def test_downloads_stores_by_hash_and_records(self, seeded, tmp_path):
        http = FakeHttp({"https://cdn.example/a.png?ex=old": FakeResponse(body=PNG, headers={"Content-Type": "image/png"}),
                         "https://cdn.example/emojis/1.png": FakeResponse(body=b"emoji"),
                         "https://cdn.example/stickers/2.png": FakeResponse(body=b"sticker")})
        dl, stats = run(seeded, http, tmp_path, kinds=THREE_KINDS)
        stored = tmp_path / "media" / SHA[:2] / f"{SHA}.png"
        assert stored.read_bytes() == PNG
        it = item(seeded, "attachment", "101")
        assert (it["status"], it["sha256"], it["error"]) == ("ok", SHA, None)
        mf = seeded.db.execute("SELECT * FROM media_files WHERE sha256=?", (SHA,)).fetchone()
        assert (mf["size"], mf["content_type"], mf["path"]) == (len(PNG), "image/png", f"{SHA[:2]}/{SHA}.png")
        assert (stats.downloaded, stats.failed, stats.bytes) == (3, 0, len(PNG) + 5 + 7)
        assert not list((tmp_path / "media" / ".partial").iterdir())

    def test_identical_content_is_stored_once(self, seeded, tmp_path):
        same = FakeResponse(body=b"same bytes")
        http = FakeHttp({"https://cdn.example/a.png?ex=old": same,
                         "https://cdn.example/emojis/1.png": same,
                         "https://cdn.example/stickers/2.png": same})
        dl, stats = run(seeded, http, tmp_path, kinds=THREE_KINDS)
        assert (stats.downloaded, stats.deduplicated) == (1, 2)
        assert seeded.db.execute("SELECT COUNT(*) FROM media_files").fetchone()[0] == 1
        files = [p for p in (tmp_path / "media").rglob("*") if p.is_file()]
        assert len(files) == 1

    def test_only_selected_kinds(self, seeded, tmp_path):
        http = FakeHttp({"https://cdn.example/emojis/1.png": FakeResponse(body=b"e")})
        run(seeded, http, tmp_path, kinds=("emoji",))
        assert http.calls == ["https://cdn.example/emojis/1.png"]
        assert seeded.db.execute("SELECT COUNT(*) FROM media_items").fetchone()[0] == 1

    def test_processes_every_item_across_batches(self, seeded, tmp_path):
        routes = {u: FakeResponse(body=u.encode()) for u in (
            "https://cdn.example/a.png?ex=old", "https://cdn.example/emojis/1.png",
            "https://cdn.example/stickers/2.png")}
        http = FakeHttp(routes)
        run(seeded, http, tmp_path, kinds=THREE_KINDS, batch_size=1)
        assert sorted(http.calls) == sorted(routes)            # each exactly once
        assert seeded.db.execute("SELECT COUNT(*) FROM media_items WHERE status='ok'").fetchone()[0] == 3


class TestFailuresAndRetries:
    def test_permanent_error_is_recorded_without_retries(self, seeded, tmp_path):
        http = FakeHttp({"https://cdn.example/emojis/1.png": FakeResponse(404)})
        dl, stats = run(seeded, http, tmp_path, kinds=("emoji",))
        it = item(seeded, "emoji", "1")
        assert (it["status"], it["error"]) == ("failed", "HTTP 404")
        assert len(http.calls) == 1 and stats.failed == 1

    def test_server_error_is_retried_then_succeeds(self, seeded, tmp_path):
        sleeps = Sleeps()
        http = FakeHttp({"https://cdn.example/emojis/1.png": [FakeResponse(503), FakeResponse(502),
                                                               FakeResponse(body=b"ok")]})
        run(seeded, http, tmp_path, kinds=("emoji",), sleep=sleeps)
        assert item(seeded, "emoji", "1")["status"] == "ok"
        assert len(http.calls) == 3 and sleeps.calls == [1.0, 2.0]       # exponential back-off

    def test_gives_up_after_the_retry_budget(self, seeded, tmp_path):
        http = FakeHttp({"https://cdn.example/emojis/1.png": FakeResponse(500)})
        run(seeded, http, tmp_path, kinds=("emoji",), retries=2)
        assert len(http.calls) == 3
        assert item(seeded, "emoji", "1")["error"] == "HTTP 500"

    def test_rate_limit_honours_retry_after(self, seeded, tmp_path):
        sleeps = Sleeps()
        http = FakeHttp({"https://cdn.example/emojis/1.png": [
            FakeResponse(429, headers={"Retry-After": "7"}), FakeResponse(body=b"x")]})
        run(seeded, http, tmp_path, kinds=("emoji",), sleep=sleeps)
        assert sleeps.calls == [7.0] and item(seeded, "emoji", "1")["status"] == "ok"

    def test_network_errors_are_retried(self, seeded, tmp_path):
        http = FakeHttp({"https://cdn.example/emojis/1.png": [ConnectionResetError("boom"),
                                                               FakeResponse(body=b"x")]})
        run(seeded, http, tmp_path, kinds=("emoji",))
        assert item(seeded, "emoji", "1")["status"] == "ok"

    def test_persistent_network_error_is_recorded(self, seeded, tmp_path):
        http = FakeHttp({"https://cdn.example/emojis/1.png": TimeoutError("slow")})
        run(seeded, http, tmp_path, kinds=("emoji",), retries=1)
        it = item(seeded, "emoji", "1")
        assert it["status"] == "failed" and "TimeoutError" in it["error"]

    def test_unexpected_exception_aborts_but_leaves_no_partial_files(self, seeded, tmp_path):
        http = FakeHttp({"https://cdn.example/emojis/1.png":
                         FakeResponse(body=b"123456789", fail_midway=RuntimeError("bug"))})
        with pytest.raises(RuntimeError):
            run(seeded, http, tmp_path, kinds=("emoji",))
        assert not list((tmp_path / "media" / ".partial").iterdir())
        assert item(seeded, "emoji", "1")["status"] == "pending"          # will be retried


class TestExpiredAttachmentLinks:
    def test_expired_link_is_refreshed_once(self, seeded, tmp_path):
        asked = []

        async def refresh(channel_id, message_id, attachment_id):
            asked.append((channel_id, message_id, attachment_id))
            return "https://cdn.example/a.png?ex=new"

        http = FakeHttp({"https://cdn.example/a.png?ex=old": FakeResponse(403),
                         "https://cdn.example/a.png?ex=new": FakeResponse(body=PNG)})
        dl, stats = run(seeded, http, tmp_path, kinds=("attachment",), refresh=refresh)
        assert asked == [(10, 100, 101)]
        assert http.calls == ["https://cdn.example/a.png?ex=old", "https://cdn.example/a.png?ex=new"]
        it = item(seeded, "attachment", "101")
        assert (it["status"], it["url"]) == ("ok", "https://cdn.example/a.png?ex=new")
        assert stats.refreshed == 1

    def test_refresh_is_attempted_only_once(self, seeded, tmp_path):
        calls = []

        async def refresh(*ids):
            calls.append(ids)
            return "https://cdn.example/a.png?ex=new"

        http = FakeHttp({"https://cdn.example/a.png?ex=old": FakeResponse(404),
                         "https://cdn.example/a.png?ex=new": FakeResponse(404)})
        run(seeded, http, tmp_path, kinds=("attachment",), refresh=refresh)
        assert len(calls) == 1
        assert item(seeded, "attachment", "101")["error"] == "HTTP 404"

    def test_message_deleted_means_failed(self, seeded, tmp_path):
        async def refresh(*ids):
            return None

        http = FakeHttp({"https://cdn.example/a.png?ex=old": FakeResponse(404)})
        run(seeded, http, tmp_path, kinds=("attachment",), refresh=refresh)
        assert item(seeded, "attachment", "101")["status"] == "failed"

    def test_refresh_failure_does_not_abort_the_run(self, seeded, tmp_path):
        async def refresh(*ids):
            raise RuntimeError("api down")

        http = FakeHttp({"https://cdn.example/a.png?ex=old": FakeResponse(403)})
        run(seeded, http, tmp_path, kinds=("attachment",), refresh=refresh)
        assert item(seeded, "attachment", "101")["status"] == "failed"

    def test_non_attachments_are_never_refreshed(self, seeded, tmp_path):
        async def refresh(*ids):
            raise AssertionError("emoji urls do not expire")

        http = FakeHttp({"https://cdn.example/emojis/1.png": FakeResponse(403)})
        run(seeded, http, tmp_path, kinds=("emoji",), refresh=refresh)
        assert item(seeded, "emoji", "1")["error"] == "HTTP 403"


class TestSizeLimit:
    def test_declared_size_over_the_limit_is_skipped_without_downloading(self, seeded, tmp_path):
        http = FakeHttp({"https://cdn.example/emojis/1.png":
                         FakeResponse(body=b"x" * 50, headers={"Content-Length": "50"})})
        dl, stats = run(seeded, http, tmp_path, kinds=("emoji",), max_bytes=10)
        it = item(seeded, "emoji", "1")
        assert it["status"] == "skipped" and "exceeds" in it["error"]
        assert stats.skipped == 1 and seeded.db.execute("SELECT COUNT(*) FROM media_files").fetchone()[0] == 0
        assert not [p for p in (tmp_path / "media").rglob("*") if p.is_file()]

    def test_undeclared_size_is_enforced_while_streaming(self, seeded, tmp_path):
        http = FakeHttp({"https://cdn.example/emojis/1.png": FakeResponse(body=b"x" * 50)})
        run(seeded, http, tmp_path, kinds=("emoji",), max_bytes=10)
        assert item(seeded, "emoji", "1")["status"] == "skipped"
        assert not list((tmp_path / "media" / ".partial").iterdir())

    def test_skipped_items_are_retried_when_the_limit_is_raised(self, seeded, tmp_path):
        route = {"https://cdn.example/emojis/1.png": FakeResponse(body=b"x" * 50)}
        run(seeded, FakeHttp(route), tmp_path, kinds=("emoji",), max_bytes=10)
        run(seeded, FakeHttp(route), tmp_path, kinds=("emoji",), max_bytes=None)
        assert item(seeded, "emoji", "1")["status"] == "ok"


class TestResumeAndConcurrency:
    def test_second_run_only_fetches_what_is_not_done(self, seeded, tmp_path):
        routes = {"https://cdn.example/emojis/1.png": FakeResponse(body=b"e"),
                  "https://cdn.example/stickers/2.png": FakeResponse(404)}
        run(seeded, FakeHttp(routes), tmp_path, kinds=("emoji", "sticker"))
        routes["https://cdn.example/stickers/2.png"] = FakeResponse(body=b"s")
        http = FakeHttp(routes)
        run(seeded, http, tmp_path, kinds=("emoji", "sticker"))
        assert http.calls == ["https://cdn.example/stickers/2.png"]          # emoji not re-fetched
        assert seeded.db.execute("SELECT COUNT(*) FROM media_items WHERE status='ok'").fetchone()[0] == 2

    def test_concurrency_is_bounded(self, arc, tmp_path):
        write_structure(arc)
        arc.write_expressions([f.emoji_row(i, url=f"https://cdn.example/e/{i}.png") for i in range(1, 9)], [])
        http = FakeHttp({f"https://cdn.example/e/{i}.png": FakeResponse(body=bytes([i])) for i in range(1, 9)},
                        delay=0.01)
        run(arc, http, tmp_path, kinds=("emoji",), concurrency=3)
        assert 1 < http.max_active <= 3
        assert arc.db.execute("SELECT COUNT(*) FROM media_items WHERE status='ok'").fetchone()[0] == 8


class TestRealHttp:
    """The aiohttp adapter against a throw-away local server."""

    def test_downloads_over_real_http(self, arc, tmp_path):
        pytest.importorskip("aiohttp")
        from aiohttp import web

        async def scenario():
            async def ok(request):
                return web.Response(body=PNG, content_type="image/png")

            async def gone(request):
                return web.Response(status=404)

            async def big(request):
                return web.Response(body=b"x" * 5000, content_type="application/octet-stream")

            app = web.Application()
            app.add_routes([web.get("/ok.png", ok), web.get("/gone.png", gone), web.get("/big.bin", big)])
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
            write_structure(arc)
            arc.write_expressions([f.emoji_row(1, url=f"{base}/ok.png"),
                                   f.emoji_row(2, url=f"{base}/gone.png"),
                                   f.emoji_row(3, url=f"{base}/big.bin")], [])
            dl = MediaDownloader(arc, tmp_path / "media", kinds=("emoji",), max_bytes=1000,
                                 sleep=Sleeps())
            try:
                return await dl.run()
            finally:
                await runner.cleanup()

        stats = asyncio.run(scenario())
        assert (stats.downloaded, stats.failed, stats.skipped) == (1, 1, 1)
        assert (tmp_path / "media" / SHA[:2] / f"{SHA}.png").read_bytes() == PNG
        statuses = {r["ref"]: r["status"] for r in arc.db.execute("SELECT * FROM media_items")}
        assert statuses == {"1": "ok", "2": "failed", "3": "skipped"}
