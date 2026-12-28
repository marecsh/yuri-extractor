#!/usr/bin/env python3
"""
search_index.py: the full-text index over message text.

The exporter creates it automatically. For an archive made before it existed, build it
without contacting Discord:

    python src/search_index.py archive/123456789012345678.db

It is an FTS5 table with the trigram tokenizer (SQLite 3.34+), so search still matches any
substring, in any language. Triggers keep it in step with the messages table. It is optional:
without it the viewer falls back to scanning, so the schema version does not change.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Optional

TABLE = "messages_fts"
MIN_QUERY = 3  # the trigram tokenizer cannot match anything shorter

_CREATE = (
    f"CREATE VIRTUAL TABLE {TABLE} USING fts5("
    "content, content='messages', content_rowid='id', tokenize='trigram')",
    f"""CREATE TRIGGER {TABLE}_insert AFTER INSERT ON messages BEGIN
        INSERT INTO {TABLE}(rowid, content) VALUES (new.id, new.content);
    END""",
    f"""CREATE TRIGGER {TABLE}_delete AFTER DELETE ON messages BEGIN
        INSERT INTO {TABLE}({TABLE}, rowid, content) VALUES ('delete', old.id, old.content);
    END""",
    f"""CREATE TRIGGER {TABLE}_update AFTER UPDATE OF id, content ON messages BEGIN
        INSERT INTO {TABLE}({TABLE}, rowid, content) VALUES ('delete', old.id, old.content);
        INSERT INTO {TABLE}(rowid, content) VALUES (new.id, new.content);
    END""",
    f"INSERT INTO {TABLE}({TABLE}) VALUES ('rebuild')",
)


def exists(db: sqlite3.Connection) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (TABLE,)).fetchone() is not None


def ensure(db: sqlite3.Connection) -> bool:
    """Create and fill the index if missing, all or nothing. False if SQLite cannot do it."""
    if exists(db):
        return True
    db.execute("SAVEPOINT search_index")
    try:
        for statement in _CREATE:
            db.execute(statement)
    except sqlite3.OperationalError as exc:
        db.execute("ROLLBACK TO search_index")
        db.execute("RELEASE search_index")
        if "fts5" in str(exc) or "tokenizer" in str(exc):
            return False
        raise
    db.execute("RELEASE search_index")
    return True


def match_query(text: str) -> str:
    """User text as one literal FTS5 phrase (no operators)."""
    return '"' + text.replace('"', '""') + '"'


def main(argv: Optional[list[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0].startswith("-"):
        print("usage: search_index.py <archive.db>", file=sys.stderr)
        return 2
    path = Path(args[0])
    if not path.is_file():
        print(f"error: no such file: {path}", file=sys.stderr)
        return 2
    db = sqlite3.connect(path, isolation_level=None)
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone() is None:
            print(f"error: {path} is not an archive", file=sys.stderr)
            return 2
        if not ensure(db):
            print("error: this SQLite lacks FTS5 with the trigram tokenizer (3.34+)", file=sys.stderr)
            return 1
    except sqlite3.DatabaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        db.close()
    print(f"Search index ready in {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
