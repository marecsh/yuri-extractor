"""Phase 4: search index, media gallery, jump-to-date."""
import json
import sqlite3
import threading
import urllib.error
import urllib.request

import pytest

import demo_archive
import search_index
import view_archive as va
from extract_yuri import Archive


@pytest.fixture
def demo(tmp_path):
    path = tmp_path / "9000.db"
    return path, demo_archive.build(path)


def hits(reader, q, **kw):
    return [m["content"] for m in reader.search(q, **kw)["messages"]]


def drop_index(path):
    db = sqlite3.connect(path)
    for suffix in ("insert", "delete", "update"):
        db.execute(f"DROP TRIGGER messages_fts_{suffix}")
    db.execute("DROP TABLE messages_fts")
    db.commit()
    db.close()


def assert_index_consistent(db):
    db.execute("INSERT INTO messages_fts(messages_fts, rank) VALUES ('integrity-check', 1)")


@pytest.mark.parametrize("query", ["world", "ORLD", "a=1&b=2", "**world**", '"', 'say "hi"',
                                   "OR", "lo", "%", "filler message 11", "NEAR(a b)"])
def test_index_and_scan_agree(demo, query):
    path, _ = demo
    indexed = va.ArchiveReader(path)
    assert indexed.has_search_index
    with_index = hits(indexed, query, limit=50)
    indexed.close()
    drop_index(path)
    scanning = va.ArchiveReader(path)
    assert not scanning.has_search_index
    assert hits(scanning, query, limit=50) == with_index


def test_index_handles_japanese_substrings(demo):
    path, ids = demo
    a = Archive(path)
    a.db.execute("UPDATE messages SET content='今日は図書館に行きます' WHERE id=?", (ids["hello"],))
    assert_index_consistent(a.db)
    a.close()
    reader = va.ArchiveReader(path)
    assert hits(reader, "図書館") == ["今日は図書館に行きます"]
    assert hits(reader, "図書") == ["今日は図書館に行きます"]      # too short for trigrams: scanned
    assert hits(reader, "world") == []


def test_deletes_update_the_index(demo):
    path, _ = demo
    a = Archive(path)
    a.db.execute("DELETE FROM messages WHERE channel_id=10")
    assert_index_consistent(a.db)
    a.close()
    assert hits(va.ArchiveReader(path), "filler") == []


def test_existing_archive_is_backfilled(demo):
    path, _ = demo
    drop_index(path)
    assert search_index.main([str(path)]) == 0
    db = sqlite3.connect(path)
    assert_index_consistent(db)
    assert db.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH '\"filler\"'").fetchone()[0] == 120
    db.close()


def test_cli_rejects_non_archives(tmp_path):
    empty = tmp_path / "x.db"
    sqlite3.connect(empty).close()
    assert search_index.main([str(empty)]) == 2
    assert search_index.main([str(tmp_path / "missing.db")]) == 2


def test_gallery(demo):
    path, ids = demo
    reader = va.ArchiveReader(path)
    items = reader.gallery(10)["items"]
    assert [i["kind"] for i in items] == ["audio", "image"]          # newest first, no zip
    assert all(i["file"].startswith("/media/") for i in items)
    assert [i["kind"] for i in reader.gallery(10, "image")["items"]] == ["image"]
    first = reader.gallery(10, limit=1)
    assert first["has_more"]
    rest = reader.gallery(10, limit=1, before=int(first["items"][0]["id"]))
    assert not rest["has_more"] and rest["items"][0]["id"] == str(ids["att_png"])
    assert reader.gallery(11) == {"items": [], "has_more": False}
    with pytest.raises(va.BadRequest):
        reader.gallery(10, "zip")
    with pytest.raises(va.NotFound):
        reader.gallery(424242)


def test_gallery_of_a_forum_includes_its_posts(demo):
    path, ids = demo
    a = Archive(path)
    a.db.execute("INSERT INTO attachments(id, message_id, filename, url, spoiler) "
                 "VALUES (5, ?, 'shot.PNG', 'https://cdn.example/s', 1)", (ids["post"],))
    a.close()
    items = va.ArchiveReader(path, offline=True).gallery(13)["items"]
    assert [(i["filename"], i["kind"], i["spoiler"], i["url"]) for i in items] == [
        ("shot.PNG", "image", True, None)]


def test_jump(demo):
    path, ids = demo
    reader = va.ArchiveReader(path)
    assert reader.first_message_from(10, 0)["message_id"] == str(ids["join"])
    assert reader.first_message_from(10, ids["embed"])["message_id"] == str(ids["embed"])
    assert reader.first_message_from(10, ids["embed"] + 1)["message_id"] == str(ids["files"])
    assert reader.first_message_from(10, 2**62)["message_id"] == str(ids["last"])
    assert reader.first_message_from(12, 0) == {"message_id": None}
    with pytest.raises(va.NotFound):
        reader.first_message_from(424242, 0)


def test_http_routes(demo):
    path, _ = demo
    server = va.make_server(va.ArchiveReader(path), port=0)
    assert isinstance(server, va.ViewerServer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def get(route):
        try:
            with urllib.request.urlopen(base + route) as res:
                return res.status, res.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    try:
        assert len(json.loads(get("/api/channels/10/media")[1])["items"]) == 2
        assert json.loads(get("/api/channels/10/jump?from=0")[1])["message_id"]
        assert get("/api/channels/10/jump")[0] == 400
        assert get(f"/api/channels/10/jump?from={'9' * 20}")[0] == 400
        assert get("/static/theme.js")[0] == 200
    finally:
        server.shutdown()
        server.server_close()


def test_search_filters(demo):
    path, ids = demo
    reader = va.ArchiveReader(path)
    found = reader.search(mentions="alice")["messages"]
    assert [m["id"] for m in found] == [str(ids["reply"])]
    window = reader.search(min_id=ids["embed"], max_id=ids["files"] + 1)["messages"]
    assert [m["id"] for m in window] == [str(ids["files"]), str(ids["embed"])]
    assert reader.search(channel_id=11)["messages"][0]["id"] == str(ids["ann"])
    assert {a["name"] for a in reader.authors()["authors"]} >= {"Alice", "Bob"}
    with pytest.raises(va.BadRequest):
        reader.search()
