"""The viewer's backend: reading an archive and serving it over HTTP."""
import base64
import json
import re
import sqlite3
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import demo_archive
import view_archive as va
from extract_yuri import Archive


@pytest.fixture
def demo(tmp_path):
    path = tmp_path / "9000.db"
    return path, demo_archive.build(path)


@pytest.fixture
def reader(demo):
    r = va.ArchiveReader(demo[0])
    yield r
    r.close()


def by_id(result):
    return {m["id"]: m for m in result["messages"]}


def message(reader, ids, name, channel=10):
    target = ids[name]
    return by_id(reader.messages(channel, around=target))[str(target)]


# -- opening ------------------------------------------------------------------------
def test_missing_file(tmp_path):
    with pytest.raises(va.ArchiveError, match="No such file"):
        va.ArchiveReader(tmp_path / "nope.db")


def test_not_sqlite(tmp_path):
    path = tmp_path / "x.db"
    path.write_bytes(b"this is not a database" * 100)
    with pytest.raises(va.ArchiveError):
        va.ArchiveReader(path)


def test_not_an_archive(tmp_path):
    path = tmp_path / "x.db"
    sqlite3.connect(path).close()
    with pytest.raises(va.ArchiveError, match="not an archive"):
        va.ArchiveReader(path)


def test_old_schema(demo):
    db = sqlite3.connect(demo[0])
    db.execute("PRAGMA user_version = 1")
    db.close()
    with pytest.raises(va.ArchiveError, match="upgrade"):
        va.ArchiveReader(demo[0])


def test_connection_is_read_only(reader):
    with pytest.raises(sqlite3.OperationalError):
        reader.db.execute("DELETE FROM messages")


# -- server information and channels ---------------------------------------------------
def test_guild(reader):
    g = reader.guild()
    assert (g["id"], g["name"], g["default_channel_id"]) == ("9000", "Demo Server", "10")
    assert g["icon"] and g["has_members"] and g["has_media"]
    assert g["emoji_files"]["99"].startswith("/media/")


def test_channel_tree(demo, reader):
    tree = reader.channels()
    assert [c["name"] for c in tree["categories"]] == ["Text"]
    channels = {c["name"]: c for c in tree["channels"]}
    assert "Lounge" not in channels                                  # empty voice channel
    assert channels["staff"]["private"] and not channels["general"]["private"]
    assert [t["name"] for t in channels["general"]["threads"]] == ["side quest"]
    post = channels["help"]["threads"][0]
    assert post["tags"] == ["solved"] and post["archived"]


# -- paging ---------------------------------------------------------------------------
def test_latest_page(demo, reader):
    page = reader.messages(10)
    assert len(page["messages"]) == 50 and page["has_before"] and not page["has_after"]
    assert page["messages"][-1]["id"] == str(demo[1]["last"])
    ids = [int(m["id"]) for m in page["messages"]]
    assert ids == sorted(ids)


@pytest.mark.parametrize("direction", ["before", "after"])
def test_paging_visits_every_message_once(demo, reader, direction):
    seen = []
    if direction == "before":
        page = reader.messages(10)
        while True:
            seen = [m["id"] for m in page["messages"]] + seen
            if not page["has_before"]:
                break
            page = reader.messages(10, before=int(seen[0]))
    else:
        cursor, more = 0, True
        while more:
            page = reader.messages(10, after=cursor)
            seen += [m["id"] for m in page["messages"]]
            cursor, more = int(seen[-1]), page["has_after"]
    assert len(seen) == len(set(seen)) == demo[1]["general_count"]


def test_around(demo, reader):
    target = demo[1]["embed"]
    page = reader.messages(10, around=target, limit=4)
    assert str(target) in by_id(page)
    assert len(page["messages"]) == 4 and page["has_before"] and page["has_after"]


def test_around_unknown_message_falls_back_to_latest(demo, reader):
    page = reader.messages(10, around=5)
    assert page["messages"][-1]["id"] == str(demo[1]["last"])


@pytest.mark.parametrize("limit,expected", [(0, 1), (1000, 100)])
def test_limit_is_clamped(reader, limit, expected):
    assert len(reader.messages(10, limit=limit)["messages"]) == expected


def test_pins(demo, reader):
    assert [m["id"] for m in reader.messages(10, pinned=True)["messages"]] == [str(demo[1]["pinned"])]


def test_unknown_channel(reader):
    with pytest.raises(va.NotFound):
        reader.messages(424242)


def test_empty_known_channel(reader):
    assert reader.messages(12)["messages"] == []


# -- message contents -------------------------------------------------------------------
def test_reply_and_mentions(demo, reader):
    ids = demo[1]
    page = reader.messages(10, around=ids["reply"])
    ref = by_id(page)[str(ids["reply"])]["reference"]
    assert ref["found"] and ref["message_id"] == str(ids["hello"]) and ref["author"] == "Alice"
    mentions = page["mentions"]
    assert mentions["users"]["1"] == "Alice A."
    assert mentions["roles"]["5"] == {"name": "Mods", "color": "#e91e63"}
    assert mentions["channels"]["11"] == "announcements"


def test_reply_to_missing_message(demo, reader):
    assert message(reader, demo[1], "orphan_reply")["reference"]["found"] is False


def test_reactions(demo, reader):
    reactions = {r["name"]: r for r in message(reader, demo[1], "reply")["reactions"]}
    assert reactions["👍"]["count"] == 2 and len(reactions["👍"]["users"]) == 2
    assert reactions["party"]["me"] and reactions["party"]["file"].startswith("/media/")


def test_attachments(demo, reader):
    files = {a["filename"]: a for a in message(reader, demo[1], "files")["attachments"]}
    assert files["pixel.png"]["file"] == f"/media/{demo[1]['png_sha']}"
    assert files["voice.wav"]["file"] == f"/media/{demo[1]['wav_sha']}"
    assert files["backup.zip"]["file"] is None and files["backup.zip"]["url"]


def test_offline_hides_remote_addresses(demo):
    reader = va.ArchiveReader(demo[0], offline=True)
    files = message(reader, demo[1], "files")["attachments"]
    assert all(a["url"] is None for a in files)


def test_webhook_author_and_embed(demo, reader):
    m = message(reader, demo[1], "embed")
    assert m["author"]["webhook"] and m["author"]["name"] == "Release Notes"
    assert m["embeds"][0]["title"] == "v1.2.0"


def test_ids_are_strings(reader):
    m = reader.messages(10)["messages"][0]
    assert all(isinstance(v, str) for v in (m["id"], m["channel_id"], m["author"]["id"]))


# -- search and members ---------------------------------------------------------------------
@pytest.mark.parametrize("kwargs,name", [
    ({"q": "Hello **world**"}, "hello"), ({"has": "pinned"}, "pinned"),
    ({"has": "image"}, "files"), ({"has": "audio"}, "files"), ({"has": "embed"}, "embed"),
    ({"has": "link"}, "hello"), ({"q": "announcement"}, "ann"),
])
def test_search(demo, reader, kwargs, name):
    assert str(demo[1][name]) in by_id(reader.search(**kwargs))


def test_search_by_author_and_channel(reader):
    found = reader.search(author="bob", channel_id=11)["messages"]
    assert [(m["channel_name"], m["author"]["name"]) for m in found] == [("announcements", "Bob")]


def test_search_pages(reader):
    first = reader.search("filler", limit=50)
    assert first["has_more"]
    second = reader.search("filler", limit=50, before=int(first["messages"][-1]["id"]))
    assert not set(by_id(first)) & set(by_id(second))


@pytest.mark.parametrize("kwargs", [{}, {"q": "   "}, {"has": "poll"}])
def test_bad_search(reader, kwargs):
    with pytest.raises(va.BadRequest):
        reader.search(**kwargs)


def test_members(reader):
    groups = reader.members()["groups"]
    assert [g["name"] for g in groups] == ["Mods", "Members"]
    assert groups[0]["members"][0]["name"] == "Alice A."


# -- media files -------------------------------------------------------------------------------
@pytest.mark.parametrize("sha", ["", "abc", "../etc/passwd", "g" * 64, "0" * 64])
def test_bad_media_id(reader, sha):
    with pytest.raises(va.NotFound):
        reader.media_file(sha)


def test_media_path_cannot_leave_the_folder(demo, tmp_path):
    (tmp_path / "secret.txt").write_text("secret")
    a = Archive(demo[0])
    a.db.execute("UPDATE media_files SET path='../secret.txt'")
    a.close()
    with pytest.raises(va.NotFound):
        va.ArchiveReader(demo[0]).media_file(demo[1]["png_sha"])


@pytest.mark.parametrize("ctype,safe", [
    ("image/png", True), ("audio/wav", True), ("video/mp4", True),
    ("image/svg+xml", False), ("text/html", False), ("application/zip", False)])
def test_inline_safe(ctype, safe):
    assert va.inline_safe(ctype) is safe


@pytest.mark.parametrize("header,expected", [
    ("bytes=0-9", (0, 9)), ("bytes=90-", (90, 99)), ("bytes=-10", (90, 99)),
    ("bytes=0-500", (0, 99)), ("bytes=100-", None), ("bytes=5-2", None),
    ("bytes=-0", None), ("bytes=-", None), ("chunks=0-1", None)])
def test_parse_range(header, expected):
    assert va.parse_range(header, 100) == expected


# -- HTTP ------------------------------------------------------------------------------------------
@pytest.fixture
def serve():
    servers = []

    def start(reader, password=None):
        server = va.make_server(reader, port=0, password=password)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def get(route, headers=None, method="GET"):
            request = urllib.request.Request(base + route, headers=headers or {}, method=method)
            try:
                with urllib.request.urlopen(request, timeout=5) as res:
                    return res.status, res.headers, res.read()
            except urllib.error.HTTPError as exc:
                return exc.code, exc.headers, exc.read()
        return get

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("route", [
    "/", "/static/app.js", "/api/guild", "/api/guild/icon", "/api/channels", "/api/members",
    "/api/authors", "/api/channels/10/messages", "/api/search?q=hello"])
def test_routes(serve, reader, route):
    status, headers, body = serve(reader)(route)
    assert status == 200 and body
    assert headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.parametrize("route,status", [
    ("/nope", 404), ("/static/../view_archive.py", 404), ("/api/nope", 404),
    ("/api/channels/424242/messages", 404), ("/api/search", 400),
    ("/api/channels/10/messages?before=abc", 400), ("/api/channels/10/messages?limit=abc", 400)])
def test_errors_are_json(serve, reader, route, status):
    code, _, body = serve(reader)(route)
    assert code == status and "error" in json.loads(body)


def test_head_has_no_body(serve, reader):
    status, headers, body = serve(reader)("/api/guild", method="HEAD")
    assert status == 200 and int(headers["Content-Length"]) > 0 and body == b""


def test_audio_range_request(serve, demo, reader):
    get = serve(reader)
    status, headers, body = get(f"/media/{demo[1]['wav_sha']}", {"Range": "bytes=0-3"})
    assert status == 206 and body == b"RIFF" and headers["Content-Range"].startswith("bytes 0-3/")
    assert get(f"/media/{demo[1]['wav_sha']}", {"Range": "bytes=999999-"})[0] == 416


@pytest.mark.parametrize("ctype", ["text/html", "image/svg+xml"])
def test_active_content_is_downloaded(serve, demo, ctype):
    a = Archive(demo[0])
    a.db.execute("UPDATE media_files SET content_type=? WHERE sha256=?", (ctype, demo[1]["png_sha"]))
    a.close()
    _, headers, _ = serve(va.ArchiveReader(demo[0]))(f"/media/{demo[1]['png_sha']}")
    assert headers["Content-Disposition"] == "attachment"
    assert headers["Content-Type"] == "application/octet-stream"
    assert headers["Content-Security-Policy"].startswith("sandbox")


def test_password(serve, reader):
    get = serve(reader, password="hunter2")
    auth = lambda pw: {"Authorization": "Basic " + base64.b64encode(f"me:{pw}".encode()).decode()}
    assert get("/api/guild")[0] == 401
    assert get("/api/guild", auth("wrong"))[0] == 401
    assert get("/api/guild", {"Authorization": "Basic !!!"})[0] == 401
    assert get("/api/guild", auth("hunter2"))[0] == 200


@pytest.mark.parametrize("offline", [False, True])
def test_csp(serve, demo, offline):
    _, headers, _ = serve(va.ArchiveReader(demo[0], offline=offline))("/")
    policy = headers["Content-Security-Policy"]
    assert "script-src 'self';" in policy and ("https:" in policy) is not offline


def test_page_works_under_the_csp():
    page = (va.VIEWER_DIR / "index.html").read_text(encoding="utf-8")
    assert not re.search(r"<script(?![^>]*\bsrc=)", page)          # no inline scripts
    assert not re.search(r"\son\w+=", page)                        # no inline handlers
    scripts = re.findall(r'<script src="/static/([^"]+)"', page)
    assert scripts and all(name in va.STATIC_FILES and (va.VIEWER_DIR / name).is_file() for name in scripts)
