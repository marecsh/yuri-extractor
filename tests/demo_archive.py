"""Builds a small but realistic archive without Discord: for the viewer tests and for trying the viewer.

    python tests/demo_archive.py /tmp/demo/999.db
    python src/view_archive.py /tmp/demo/999.db --open
"""
from __future__ import annotations

import base64
import hashlib
import io
import math
import struct
import sys
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import factories as f                       # noqa: E402
from extract_yuri import Archive            # noqa: E402

GUILD = 9000
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def make_wav() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(8000)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / 8000)))
                               for i in range(1600)))
    return buf.getvalue()


WAV = make_wav()


class Ids:
    """Monotonic, real-looking snowflakes."""

    def __init__(self):
        self.n = 0

    def at(self, day: int, hour: int = 12, minute: int = 0) -> int:
        self.n += 1
        return f.snowflake_at(f.at(2026, 1, day, hour, minute), self.n)


def store(a: Archive, kind: str, ref: str, url: str, data: bytes, ctype: str, ext: str) -> str:
    sha = hashlib.sha256(data).hexdigest()
    rel = f"{sha[:2]}/{sha}{ext}"
    (a.media_dir / sha[:2]).mkdir(parents=True, exist_ok=True)
    (a.media_dir / rel).write_bytes(data)
    a.db.execute("INSERT OR IGNORE INTO media_items(kind, ref, url, updated_at) VALUES (?,?,?,?)",
                 (kind, ref, url, "t"))
    a.media_ok(kind, ref, sha, len(data), ctype, rel)
    return sha


def attachment(id: int, filename: str, ctype: str, size: int, **over):
    base = {"id": id, "filename": filename, "url": f"https://cdn.example/a/{id}/{filename}?ex=1",
            "proxy_url": None, "size": size, "content_type": ctype, "width": None, "height": None,
            "description": None, "spoiler": False}
    base.update(over)
    return base


def build(path: Path) -> dict:
    """Create the demo archive at `path`; returns the ids the tests need."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    a = Archive(path)
    ids, out = Ids(), {}
    alice, bob = f.user(1, "alice", avatar_hash="av1"), f.user(2, "bob", avatar_hash=None)
    carol = f.user(3, "carol", bot=True, avatar_hash=None)
    hook = f.user(555, "Release Notes", bot=True, avatar_hash=None)

    a.write_structure(
        f.guild_row(GUILD, name="Demo Server", description="A demo", system_channel_id=10),
        [f.role_row(GUILD, "@everyone", 0, True),
         f.role_row(5, "Mods", 2, color=0xE91E63, hoist=True, permissions="8")],
        [f.channel_row(20, "Text", "category", 0),
         f.channel_row(10, "general", "text", 1, category_id=20, topic="Say **hello** here"),
         f.channel_row(11, "announcements", "news", 2, category_id=20),
         f.channel_row(12, "staff", "text", 3, category_id=20,
                       overwrites=[f.overwrite(GUILD, "role", "0", "1024")]),
         f.channel_row(13, "help", "forum", 4, category_id=20,
                       available_tags=[{"id": 1, "name": "solved", "emoji": None}]),
         f.channel_row(14, "Lounge", "voice", 5, category_id=20)],
        {"icon": ("icon.png", "image/png", PNG)})
    a.write_expressions([f.emoji_row(99, "party", True, url="https://cdn.example/emojis/99.gif")],
                        [f.sticker_row(7, "wave")])

    img_sha = store(a, "attachment", "0", "u", PNG, "image/png", ".png")   # re-keyed below
    a.db.execute("DELETE FROM media_items WHERE kind='attachment' AND ref='0'")

    # ---- #general ------------------------------------------------------------------------
    m = {}
    a.begin()
    m["join"] = ids.at(1, 9)
    a.insert_message(f.message(m["join"], 10, alice, type="new_member", content="",
                               system_content="alice joined the party."))
    m["hello"] = ids.at(1, 9, 5)
    a.insert_message(f.message(m["hello"], 10, alice,
                               content="Hello **world**! See https://example.com/page?a=1&b=2 and `code`"))
    m["follow"] = ids.at(1, 9, 6)
    a.insert_message(f.message(m["follow"], 10, alice, content="a second line, same author"))
    m["reply"] = ids.at(1, 9, 30)
    a.insert_message(f.message(
        m["reply"], 10, bob, content="welcome <@1>, try <#11> and <@&5> :tada: <a:party:99>",
        mentions=[alice], role_mentions=[5], channel_mentions=[11],
        reference={"message_id": m["hello"], "channel_id": 10, "guild_id": GUILD, "type": "default"},
        reactions=[{"emoji": {"id": None, "name": "👍", "animated": False}, "count": 2, "me": False},
                   {"emoji": {"id": 99, "name": "party", "animated": True}, "count": 1, "me": True}]))
    m["embed"] = ids.at(2, 10)
    a.insert_message(f.message(m["embed"], 10, hook, webhook_id=555, content="New release!", embeds=[{
        "type": "rich", "title": "v1.2.0", "url": "https://example.com/r", "description": "**Fixes**\n- a\n- b",
        "color": 5814783, "fields": [{"name": "Size", "value": "3 MB", "inline": True},
                                      {"name": "Notes", "value": "see `CHANGELOG`", "inline": False}],
        "footer": {"text": "Release bot"}, "author": {"name": "Releases"}}]))
    m["files"] = ids.at(2, 11)
    att_png, att_wav, att_zip = m["files"] + 1, m["files"] + 2, m["files"] + 3
    a.insert_message(f.message(m["files"], 10, alice, content="", attachments=[
        attachment(att_png, "pixel.png", "image/png", len(PNG), width=1, height=1),
        attachment(att_wav, "voice.wav", "audio/wav", len(WAV)),
        attachment(att_zip, "backup.zip", "application/zip", 123456)]))
    m["pinned"] = ids.at(2, 12)
    a.insert_message(f.message(m["pinned"], 10, bob, content="Rules: be **kind**.", pinned=True))
    m["jumbo"] = ids.at(2, 13)
    a.insert_message(f.message(m["jumbo"], 10, bob, content="😀😀"))
    m["markdown"] = ids.at(2, 14)
    a.insert_message(f.message(m["markdown"], 10, alice, content=(
        "> quoted\n# Heading\n||secret||\n```py\nprint('<b>not html</b>')\n```\n<script>alert(1)</script>")))
    m["sticker"] = ids.at(2, 15)
    a.insert_message(f.message(m["sticker"], 10, bob, content="", stickers=[
        {"id": 7, "name": "wave", "format": "png"}]))
    m["orphan_reply"] = ids.at(3, 9)
    a.insert_message(f.message(m["orphan_reply"], 10, bob, content="replying to a deleted message",
                               reference={"message_id": 1234, "channel_id": 10, "guild_id": GUILD,
                                          "type": "default"}))
    for i in range(120):                                  # enough to need paging
        m["last"] = ids.at(4 + i // 40, 8 + i % 12, i % 60)
        a.insert_message(f.message(m["last"], 10, [alice, bob][i % 2], content=f"filler message {i}"))
    a.save_state(10, "general", "complete", m["last"], 11 + 120, None)
    a.commit()
    out["general_count"] = 11 + 120

    # ---- #announcements, thread under #general, forum posts ------------------------------
    a.begin()
    ann = ids.at(5, 9)
    a.insert_message(f.message(ann, 11, bob, content="Server **announcement**"))
    a.save_state(11, "announcements", "complete", ann, 1, None)
    a.commit()

    th = ids.at(2, 12, 30)
    a.upsert_threads([f.thread_row(th, 10, "side quest", message_count=3)])
    a.begin()
    t_ids = [ids.at(2, 13, i) for i in range(3)]
    for i, tid in enumerate(t_ids):
        a.insert_message(f.message(tid, th, [alice, bob][i % 2], content=f"thread message {i}"))
    a.save_state(th, "side quest", "complete", t_ids[-1], 3, None)
    a.commit()

    post = ids.at(3, 10)
    a.upsert_threads([f.thread_row(post, 13, "How do I log in?", applied_tags=[1], archived=True, message_count=1)])
    a.begin()
    a.insert_message(f.message(post, post, bob, content="I cannot log in"))
    a.save_state(post, "How do I log in?", "complete", post, 1, None)
    a.commit()

    # ---- members, reaction users, media -------------------------------------------------------
    a.replace_members([f.member_dict(1, "alice", roles=(5,), nick="Alice A."),
                       f.member_dict(2, "bob", roles=()),
                       f.member_dict(3, "carol", roles=())])
    a.store_reaction_users(m["reply"], {"u:👍": [alice, bob], "c:99": [alice]})
    store(a, "attachment", str(att_png), "u", PNG, "image/png", ".png")
    store(a, "attachment", str(att_wav), "u", WAV, "audio/wav", ".wav")
    store(a, "emoji", "99", "https://cdn.example/emojis/99.gif", PNG, "image/png", ".png")
    store(a, "avatar", "av1", "https://cdn.example/av1.png", PNG, "image/png", ".png")
    a.close()
    out.update(m, thread=th, post=post, att_png=att_png, att_wav=att_wav, att_zip=att_zip,
               png_sha=hashlib.sha256(PNG).hexdigest(), wav_sha=hashlib.sha256(WAV).hexdigest(),
               ann=ann)
    return out


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "demo/9000.db")
    build(target)
    print(f"Demo archive written to {target}\nView it with: python src/view_archive.py {target} --open")
