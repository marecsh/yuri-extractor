"""Schema v1 -> v2 migration: data survives, a backup is taken, and the result equals a fresh v2."""
import sqlite3
from pathlib import Path

import pytest

import extract_yuri as x
import factories as f
from extract_yuri import Archive

V1_SQL = (Path(__file__).parent / "schema_v1.sql").read_text()


def schema_signature(conn: sqlite3.Connection) -> dict:
    sig = {}
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    for name in names:
        cols = [tuple(r)[1:] for r in conn.execute(f"PRAGMA table_info({name})")]
        fks = sorted(tuple(map(str, tuple(r)[2:])) for r in conn.execute(f"PRAGMA foreign_key_list({name})"))
        idx = sorted(r[1] for r in conn.execute(f"PRAGMA index_list({name})")
                     if not r[1].startswith("sqlite_autoindex"))
        sig[name] = (cols, fks, idx)
    return sig


def make_v1_db(path: Path) -> None:
    """A realistic schema v1 database holding one message with every kind of child row."""
    conn = sqlite3.connect(path)
    conn.executescript(V1_SQL)
    conn.execute("PRAGMA user_version = 1")
    conn.execute("INSERT INTO guild(id, name, features) VALUES (9000, 'Old Guild', '[]')")
    conn.execute("INSERT INTO users VALUES (1, 'alice', 'Alice', '0', 0, 'abc', 'http://a', 't')")
    conn.execute("""INSERT INTO messages VALUES (100, 10, 'default', 0, '2026-01-01T00:00:00+00:00', NULL,
                    1, 'Alice', 'abc', 'http://a', 0, NULL, 'hello', NULL, 0, 0, 0, 0, NULL, NULL,
                    NULL, NULL, NULL, NULL)""")
    conn.execute("INSERT INTO attachments(id, message_id, filename, url, spoiler) VALUES (101, 100, 'a.png', 'u', 0)")
    conn.execute("INSERT INTO message_reactions VALUES (100, 'u:👍', NULL, '👍', 0, 2, 0)")
    conn.execute("INSERT INTO export_state VALUES (10, 'general', 'complete', 100, 1, NULL, 't')")
    conn.commit()
    conn.close()


class TestMigration:
    def test_v1_database_is_upgraded_in_place(self, tmp_path):
        path = tmp_path / "old.db"
        make_v1_db(path)
        a = Archive(path)
        assert a.db.execute("PRAGMA user_version").fetchone()[0] == x.SCHEMA_VERSION == 2
        a.close()

    def test_existing_data_survives(self, tmp_path):
        path = tmp_path / "old.db"
        make_v1_db(path)
        a = Archive(path)
        assert a.db.execute("SELECT name FROM guild").fetchone()[0] == "Old Guild"
        assert a.db.execute("SELECT content FROM messages WHERE id=100").fetchone()[0] == "hello"
        assert a.db.execute("SELECT COUNT(*) FROM attachments").fetchone()[0] == 1
        assert a.channel_progress(10) == (100, 1)
        a.close()

    def test_old_reactions_are_marked_as_needing_users(self, tmp_path):
        path = tmp_path / "old.db"
        make_v1_db(path)
        a = Archive(path)
        assert a.db.execute("SELECT users_fetched FROM message_reactions").fetchone()[0] == 0
        assert [tuple(r) for r in a.reaction_work()] == [(100, "u:👍", 10)]
        a.close()

    def test_result_is_identical_to_a_fresh_v2_database(self, tmp_path):
        old = tmp_path / "old.db"
        make_v1_db(old)
        migrated = Archive(old)
        fresh = Archive(tmp_path / "fresh.db")
        assert schema_signature(migrated.db) == schema_signature(fresh.db)
        migrated.close()
        fresh.close()

    def test_a_backup_of_the_old_database_is_taken(self, tmp_path):
        path = tmp_path / "old.db"
        make_v1_db(path)
        Archive(path).close()
        backup = tmp_path / "old.db.v1.bak"
        assert backup.is_file()
        raw = sqlite3.connect(backup)
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 1
        assert raw.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
        assert raw.execute("SELECT 1 FROM sqlite_master WHERE name='threads'").fetchone() is None
        raw.close()

    def test_reopening_does_not_migrate_or_back_up_again(self, tmp_path):
        path = tmp_path / "old.db"
        make_v1_db(path)
        Archive(path).close()
        backup = tmp_path / "old.db.v1.bak"
        mtime = backup.stat().st_mtime_ns
        a = Archive(path)                     # already v2: nothing to do
        a.close()
        assert backup.stat().st_mtime_ns == mtime

    def test_existing_backup_is_never_overwritten(self, tmp_path):
        path = tmp_path / "old.db"
        make_v1_db(path)
        (tmp_path / "old.db.v1.bak").write_bytes(b"precious")
        Archive(path).close()
        assert (tmp_path / "old.db.v1.bak").read_bytes() == b"precious"

    def test_failed_migration_leaves_the_database_untouched(self, tmp_path, monkeypatch):
        path = tmp_path / "old.db"
        make_v1_db(path)
        monkeypatch.setitem(x.MIGRATIONS, 1,
                            "CREATE TABLE half_done (x);\nTHIS IS NOT SQL;")
        with pytest.raises(sqlite3.Error):
            Archive(path)
        raw = sqlite3.connect(path)
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 1
        assert raw.execute("SELECT 1 FROM sqlite_master WHERE name='half_done'").fetchone() is None
        assert raw.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
        raw.close()

    def test_migrated_archive_accepts_new_data(self, tmp_path):
        path = tmp_path / "old.db"
        make_v1_db(path)
        a = Archive(path)
        a.upsert_threads([f.thread_row(500, 10)])
        a.store_reaction_users(100, {"u:👍": [f.user(1), f.user(2, "bob")]})
        assert a.db.execute("SELECT COUNT(*) FROM reaction_users").fetchone()[0] == 2
        a.insert_message(f.rich_message(f.snowflake_at(f.at())))    # insert with new column default
        a.close()
