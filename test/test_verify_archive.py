"""The verification queries: a good archive passes, each kind of corruption is caught."""
import sqlite3

import pytest

import verify_archive as v


def open_rw(path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys=OFF")   # let us create inconsistent data on purpose
    return conn


def media_dir(db_path):
    return db_path.with_name(f"{db_path.stem}_media")


def failed(path, level=None, deep=False):
    conn = v.open_readonly(path)
    try:
        return {r.name for r in v.run_checks(conn, media_dir=media_dir(path), deep=deep)
                if not r.passed and (level is None or r.level == level)}
    finally:
        conn.close()


def corrupt(path, *statements):
    conn = open_rw(path)
    for s in statements:
        conn.execute(s)
    conn.commit()
    conn.close()


class TestGoodArchive:
    def test_no_errors_or_warnings(self, good_db):
        conn = v.open_readonly(good_db)
        results = v.run_checks(conn, media_dir=media_dir(good_db))
        conn.close()
        problems = [(r.name, r.samples) for r in results if not r.passed and r.level != v.INFO]
        assert problems == []

    def test_every_check_has_a_unique_name_and_valid_level(self):
        names = [c.name for c in v.CHECKS]
        assert len(names) == len(set(names))
        assert {c.level for c in v.CHECKS} <= {v.ERROR, v.WARN, v.INFO}

    def test_every_check_query_executes_on_a_good_archive(self, good_db):
        conn = v.open_readonly(good_db)
        for c in v.CHECKS:
            conn.execute(f"SELECT COUNT(*) FROM ({c.sql})").fetchone()   # no syntax/column errors
        conn.close()

    def test_info_check_notices_unarchived_reply_target(self, good_db):
        # The first reply in the fixture points at an archived message; make one that doesn't.
        corrupt(good_db, "UPDATE messages SET ref_message_id = 1 WHERE id = (SELECT MAX(id) FROM messages)")
        assert failed(good_db) == {"reply_targets_archived"}

    def test_stats(self, good_db):
        conn = v.open_readonly(good_db)
        s = v.collect_stats(conn)
        conn.close()
        assert s["guild"] == (9000, "Test Guild")
        assert s["counts"]["messages"] == 6 and s["counts"]["roles"] == 2
        assert s["counts"]["threads"] == 1 and s["counts"]["members"] == 2
        assert s["first_message"].startswith("2026-01-01") and s["last_message"].startswith("2026-01-04")
        assert [(c[0], c[1]) for c in s["per_channel"]] == [
            ("general", 3), ("side quest", 2), ("memes", 1)]       # thread named via threads table


CORRUPTIONS = [
    # (id, statements, check that must fail)
    ("wrong_timestamp",
     ["UPDATE messages SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = (SELECT MIN(id) FROM messages)"],
     "message_time_matches_snowflake"),
    ("missing_author_row",
     ["DELETE FROM users WHERE id = 1"],
     "authors_in_users"),
    ("missing_mentioned_user",
     ["DELETE FROM users WHERE id = 2", "UPDATE messages SET author_id = 1 WHERE author_id = 2"],
     "mentioned_users_in_users"),
    ("state_count_off",
     ["UPDATE export_state SET message_count = 99 WHERE channel_id = 10"],
     "state_matches_messages"),
    ("state_last_id_off",
     ["UPDATE export_state SET last_message_id = 123 WHERE channel_id = 11"],
     "state_matches_messages"),
    ("orphan_attachment",
     ["INSERT INTO attachments(id, message_id, filename, url, spoiler) VALUES (1, 999, 'x', 'u', 0)"],
     "foreign_keys"),
    ("attachment_without_url",
     ["UPDATE attachments SET url = ''"],
     "attachments_sane"),
    ("reaction_count_zero",
     ["UPDATE message_reactions SET count = 0"],
     "reactions_sane"),
    ("invalid_embed_json",
     ["UPDATE messages SET embeds = '{not json' WHERE embeds IS NOT NULL"],
     "json_columns_valid"),
    ("non_numeric_permissions",
     ["UPDATE roles SET permissions = '12ab' WHERE id = 5"],
     "permissions_are_numeric"),
    ("missing_everyone_role",
     ["UPDATE roles SET is_default = 0"],
     "default_role_present"),
    ("two_guild_rows",
     ["INSERT INTO guild(id, name) VALUES (1, 'extra')"],
     "guild_single_row"),
    ("orphan_category",
     ["UPDATE channels SET category_id = 4040 WHERE id = 11"],
     "category_parents_exist"),
    ("wrong_schema_version",
     ["PRAGMA user_version = 7"],
     "schema_version"),
    ("member_without_user",
     ["DELETE FROM users WHERE id = 2", "UPDATE messages SET author_id = 1 WHERE author_id = 2"],
     "members_in_users"),
    ("reactor_without_user",
     ["DELETE FROM users WHERE id = 2", "UPDATE messages SET author_id = 1 WHERE author_id = 2"],
     "reaction_users_in_users"),
    ("ok_media_without_file_row",
     ["DELETE FROM media_files"],
     "media_items_have_files"),
    ("ok_media_without_hash",
     ["UPDATE media_items SET sha256 = NULL WHERE kind = 'emoji'"],
     "media_items_have_files"),
    ("invalid_thread_tags_json",
     ["UPDATE threads SET applied_tags = 'nope'"],
     "json_columns_valid"),
]


@pytest.mark.parametrize("name,statements,expected", CORRUPTIONS, ids=[c[0] for c in CORRUPTIONS])
def test_error_level_corruption_is_detected(good_db, name, statements, expected):
    corrupt(good_db, *statements)
    assert expected in failed(good_db, v.ERROR)


WARNINGS = [
    ("partial_channel",
     ["UPDATE export_state SET status = 'partial' WHERE channel_id = 11"],
     "channels_fully_exported"),
    ("limited_channel",
     ["UPDATE export_state SET status = 'limited' WHERE channel_id = 11"],
     "channels_fully_exported"),
    ("forbidden_channel",
     ["UPDATE export_state SET status = 'forbidden', error = 'no access' WHERE channel_id = 11"],
     "channels_fully_exported"),
    ("channel_never_exported",
     ["DELETE FROM export_state WHERE channel_id = 11"],
     "text_channels_have_state"),
    ("deleted_channel_still_has_messages",
     ["DELETE FROM channels WHERE id = 11"],
     "messages_in_known_channels"),
    ("edited_before_created",
     ["UPDATE messages SET edited_at = '2000-01-01T00:00:00+00:00' WHERE id = (SELECT MIN(id) FROM messages)"],
     "edited_after_created"),
    ("overwrite_for_missing_role",
     ["INSERT INTO channel_overwrites VALUES (10, 31337, 'role', '0', '0')"],
     "overwrite_roles_exist"),
    ("dangling_system_channel",
     ["UPDATE guild SET system_channel_id = 31337"],
     "special_channels_exist"),
    ("media_failed",
     ["UPDATE media_items SET status = 'failed', sha256 = NULL, error = 'HTTP 404' WHERE kind = 'emoji'"],
     "media_not_downloaded"),
    ("media_pending",
     ["UPDATE media_items SET status = 'pending', sha256 = NULL WHERE kind = 'attachment'"],
     "media_not_downloaded"),
    ("thread_not_exported",
     ["DELETE FROM export_state WHERE channel_id = (SELECT id FROM threads)"],
     "threads_have_state"),
    ("thread_with_unknown_parent",
     ["UPDATE threads SET parent_id = 4040"],
     "threads_parent_known"),
    ("member_with_deleted_role",
     ["INSERT INTO member_roles VALUES (1, 31337)"],
     "member_roles_exist"),
    ("reaction_users_half_done",
     ["UPDATE message_reactions SET users_fetched = 0 WHERE emoji_key = 'c:99'"],
     "reaction_users_incomplete"),
    ("no_messages_at_all",
     ["DELETE FROM messages", "DELETE FROM export_state"],
     "archive_not_empty"),
]


@pytest.mark.parametrize("name,statements,expected", WARNINGS, ids=[c[0] for c in WARNINGS])
def test_warning_level_issues_are_detected(good_db, name, statements, expected):
    corrupt(good_db, *statements)
    assert expected in failed(good_db, v.WARN)


def test_missing_message_content_intent_is_flagged(good_db):
    """All text blanked, as happens when the Message Content Intent is off."""
    corrupt(good_db, "UPDATE messages SET content = '', embeds = NULL",
            "DELETE FROM attachments", "DELETE FROM message_stickers")
    assert "empty_message_ratio" in failed(good_db, v.WARN)


def test_a_few_empty_messages_are_fine(tmp_path):
    from extract_yuri import Archive
    import factories as f
    path = tmp_path / "x.db"
    a = Archive(path)
    a.begin()
    base = f.snowflake_at(f.at())
    for i in range(10):
        a.insert_message(f.message(base + i, 10, content="" if i == 0 else "text"))
    a.commit()
    a.close()
    assert "empty_message_ratio" not in failed(path)


def test_sample_rows_are_limited_but_count_is_complete(good_db):
    corrupt(good_db, "UPDATE messages SET created_at = '2001-01-01T00:00:00+00:00'")
    conn = v.open_readonly(good_db)
    r = next(x for x in v.run_checks(conn, samples=2) if x.name == "message_time_matches_snowflake")
    conn.close()
    assert r.count == 6 and len(r.samples) == 2


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
class TestCli:
    def test_ok_exit_code_and_report(self, good_db, capsys):
        assert v.main([str(good_db)]) == 0
        out = capsys.readouterr().out
        assert "Test Guild (9000)" in out and "general" in out
        assert "[PASS] message_time_matches_snowflake" in out
        assert "0 error(s), 0 warning(s)." in out

    def test_error_gives_exit_1_and_shows_samples(self, good_db, capsys):
        corrupt(good_db, "DELETE FROM users WHERE id = 1")
        assert v.main([str(good_db)]) == 1
        out = capsys.readouterr().out
        assert "[FAIL] authors_in_users" in out and "- (1,)" in out

    def test_warnings_only_fail_with_strict(self, good_db):
        corrupt(good_db, "UPDATE export_state SET status = 'partial' WHERE channel_id = 11")
        assert v.main([str(good_db)]) == 0
        assert v.main([str(good_db), "--strict"]) == 1

    def test_missing_file(self, tmp_path, capsys):
        assert v.main([str(tmp_path / "nope.db")]) == 2
        assert "No such file" in capsys.readouterr().err

    def test_not_an_archive(self, tmp_path, capsys):
        p = tmp_path / "other.db"
        sqlite3.connect(p).executescript("CREATE TABLE t(x);")
        assert v.main([str(p)]) == 2
        p2 = tmp_path / "junk.db"
        p2.write_bytes(b"this is not sqlite" * 100)
        assert v.main([str(p2)]) == 2

    def test_verification_never_modifies_the_database(self, good_db):
        before = good_db.read_bytes()
        v.main([str(good_db)])
        assert good_db.read_bytes() == before

    def test_sql_dump_is_runnable_by_hand(self, good_db, capsys):
        assert v.main(["--sql"]) == 0
        script = capsys.readouterr().out
        assert script.count("-- [") == len(v.CHECKS)
        conn = sqlite3.connect(good_db)
        conn.executescript(script)        # every statement parses and runs
        conn.close()


# --------------------------------------------------------------------------- #
# Phase 2: files on disk, thread names, info-level reaction drift
# --------------------------------------------------------------------------- #
def stored_file(good_db):
    conn = sqlite3.connect(good_db)
    rel = conn.execute("SELECT path FROM media_files").fetchone()[0]
    conn.close()
    return media_dir(good_db) / rel


class TestMediaFiles:
    def test_missing_file_is_an_error(self, good_db):
        stored_file(good_db).unlink()
        assert "media_files_on_disk" in failed(good_db, v.ERROR)

    def test_wrong_size_is_an_error(self, good_db):
        stored_file(good_db).write_bytes(b"short")
        assert "media_files_on_disk" in failed(good_db, v.ERROR)

    def test_same_size_tampering_needs_deep(self, good_db):
        f_ = stored_file(good_db)
        f_.write_bytes(b"X" * f_.stat().st_size)
        assert "media_files_on_disk" not in failed(good_db)                 # cheap check passes
        assert "media_files_on_disk" in failed(good_db, v.ERROR, deep=True)  # re-hash catches it

    def test_cli_deep_flag(self, good_db):
        assert v.main([str(good_db), "--deep"]) == 0
        f_ = stored_file(good_db)
        f_.write_bytes(b"X" * f_.stat().st_size)
        assert v.main([str(good_db)]) == 0
        assert v.main([str(good_db), "--deep"]) == 1

    def test_cli_finds_the_media_folder_next_to_the_database(self, good_db):
        stored_file(good_db).unlink()
        assert v.main([str(good_db)]) == 1

    def test_archives_without_media_are_fine(self, tmp_path):
        from extract_yuri import Archive
        a = Archive(tmp_path / "plain.db")
        a.close()
        conn = v.open_readonly(tmp_path / "plain.db")
        r = [x for x in v.run_checks(conn, media_dir=tmp_path / "plain_media")
             if x.name == "media_files_on_disk"][0]
        conn.close()
        assert r.passed


def test_reaction_drift_is_reported_as_info_only(good_db):
    corrupt(good_db, "UPDATE message_reactions SET count = 9 WHERE emoji_key = 'u:👍'")
    conn = v.open_readonly(good_db)
    results = {r.name: r for r in v.run_checks(conn, media_dir=media_dir(good_db))}
    conn.close()
    assert not results["reaction_users_match_counts"].passed
    assert results["reaction_users_match_counts"].level == v.INFO
    assert v.main([str(good_db), "--strict"]) == 0


def test_thread_messages_do_not_count_as_orphans(good_db):
    assert "messages_in_known_channels" not in failed(good_db)
