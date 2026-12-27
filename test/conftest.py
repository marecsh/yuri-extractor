import sqlite3

import pytest

import factories as f
from extract_yuri import Archive


@pytest.fixture
def arc(tmp_path):
    a = Archive(tmp_path / "test.db")
    yield a
    try:
        a.close()
    except sqlite3.ProgrammingError:  # test already closed it
        pass


def write_structure(a: Archive, channels=None, roles=None, assets=None, guild=None) -> None:
    a.write_structure(
        guild or f.guild_row(),
        roles if roles is not None else [f.role_row(9000, "@everyone", 0, True)],
        channels if channels is not None else [f.channel_row(10)],
        assets if assets is not None else {},
    )


@pytest.fixture
def good_db(tmp_path):
    """A small but complete, internally consistent archive (closed, ready to open)."""
    path = tmp_path / "good.db"
    a = Archive(path)
    write_structure(
        a,
        guild=f.guild_row(system_channel_id=10),
        roles=[f.role_row(9000, "@everyone", 0, True, "1071698660929"),
               f.role_row(5, "mods", 1, permissions="8")],
        channels=[
            f.channel_row(20, "Text", "category"),
            f.channel_row(10, "general", "text", 1, category_id=20,
                          overwrites=[f.overwrite(9000, "role", "0", "1024"),
                                      f.overwrite(5, "role", "1024", "0")]),
            f.channel_row(11, "memes", "text", 2, category_id=20),
            f.channel_row(12, "Voice", "voice", 3, category_id=20),
        ],
        assets={"icon": ("icon.png", "image/png", b"\x89PNG")},
    )
    ids = [f.snowflake_at(f.at(2026, 1, d), seq=d) for d in (1, 2, 3, 4)]
    alice, bob = f.user(1, "alice"), f.user(2, "bob")
    hook = f.user(555, "Webhook", bot=True)

    a.begin()
    a.insert_message(f.message(ids[0], 10, alice))
    a.insert_message(f.rich_message(ids[1], 10, author=bob,
                                    reference={"message_id": ids[0], "channel_id": 10,
                                               "guild_id": 9000, "type": "default"},
                                    edited_at=f.stamp(ids[1])))
    a.insert_message(f.message(ids[2], 10, hook, webhook_id=555))
    a.insert_message(f.message(ids[3], 11, alice))
    a.save_state(10, "general", "complete", ids[2], 3, None)
    a.save_state(11, "memes", "complete", ids[3], 1, None)
    a.commit()

    # ---- phase 2 data ------------------------------------------------------------------
    thread_id = f.snowflake_at(f.at(2026, 1, 2, 13), seq=9)
    a.upsert_threads([f.thread_row(thread_id, 10, "side quest")])
    t1 = f.snowflake_at(f.at(2026, 1, 2, 14), seq=1)
    t2 = f.snowflake_at(f.at(2026, 1, 3, 14), seq=2)
    a.begin()
    a.insert_message(f.message(t1, thread_id, alice))
    a.insert_message(f.message(t2, thread_id, bob))
    a.save_state(thread_id, "side quest", "complete", t2, 2, None)
    a.commit()

    a.write_expressions([f.emoji_row(99, "party", True, role_ids=[5])],
                        [f.sticker_row(7, "wave")])
    a.write_events([dict(id=1, name="Movie night", description=None, start_time=None, end_time=None,
                         status="scheduled", entity_type="external", privacy_level="guild_only",
                         channel_id=None, location="couch", creator_id=1, user_count=3,
                         image_url=None)])
    a.write_webhooks([dict(id=555, name="Webhook", channel_id=10, type="incoming",
                           creator_id=1, application_id=None, avatar_url=None)])
    a.replace_members([f.member_dict(1, "alice", roles=(5,)), f.member_dict(2, "bob", roles=())])
    a.store_reaction_users(ids[1], {"u:👍": [alice, bob], "c:99": [bob]})

    # media: a single stored file shared by every queued item (content-addressed dedupe)
    import hashlib
    payload = b"\x89PNG-fixture"
    sha = hashlib.sha256(payload).hexdigest()
    rel = f"{sha[:2]}/{sha}.png"
    (a.media_dir / sha[:2]).mkdir(parents=True)
    (a.media_dir / rel).write_bytes(payload)
    a.enqueue_media(("attachment", "emoji", "sticker", "avatar", "role_icon"))
    for row in a.db.execute("SELECT kind, ref FROM media_items").fetchall():
        a.media_ok(row["kind"], row["ref"], sha, len(payload), "image/png", rel)

    run = a.start_run()
    a.finish_run(run, 6)
    a.close()
    return path
