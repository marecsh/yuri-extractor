# Testing and verifying archives

## Unit tests

```bash
pip install -r requirements-dev.txt     # discord.py + pytest
pytest                                  # or: pytest -v, pytest tests/test_media.py
```

`pytest.ini` puts `src/` on the import path, so the tests import `extract_yuri`, `media` and
`verify_archive` directly. No network, token or Discord server is needed: Discord is replaced by
small fakes in `tests/factories.py` (a real `TextChannel`/`ForumChannel` subclass with scripted
history, fake threads, guilds, members, reactions, and a fake HTTP layer for downloads). One test
starts a throw-away local web server to exercise the real `aiohttp` download path.

| File | Tests | What it covers |
|---|---|---|
| `test_archive_db.py` | 29 | Schema and pragmas, structure snapshots, guild assets, message inserts (idempotency, webhook authors, rollback of a failing message), resume state, cascade deletes, foreign keys |
| `test_serializers.py` | 24 | discord.py objects to dicts (emoji, users, roles, overwrites, channels, messages, forwarded snapshots) and that the output fits the database layer |
| `test_exporter.py` | 26 | Full export, resume after an HTTP error, forbidden channels, incremental sync, a server that ignores the `after` cursor, `--fresh`, Ctrl+C / cancellation, channel selection, `--limit` |
| `test_cli.py` | 31 | Argument parsing and validation (including all Phase 2 flags), token/guild handling, the Guilds/Members intents, options wiring, two end-to-end runs that are then verified |
| `test_migration.py` | 9 | Schema v1 to v2: data survives, backup is taken and never overwritten, a failed migration changes nothing, result equals a fresh v2 database |
| `test_phase2_db.py` | 23 | Emojis/stickers/events/webhooks, threads, member snapshot, reaction users, the media queue (enqueue, pagination, dedupe) |
| `test_phase2_serializers.py` | 16 | Emoji, sticker, event, webhook (no token), thread, member serializers and `emoji_key` |
| `test_phase2_exporter.py` | 32 | Extras, threads and forum posts (active, archived, private, filters, limits), members, reaction users (resume, deleted messages, errors), media phase, a full run that must verify cleanly |
| `test_media.py` | 24 | Downloader: content-addressed storage, dedupe, retries and back-off, `Retry-After`, expired links, size limits, resume, bounded concurrency, real HTTP |
| `test_viewer_api.py` | 82 | The viewer backend: opening/refusing archives, read-only guarantees, channel tree, message paging (before, after, around, pins), replies, mentions, reactions, attachments, search, members, the HTTP server (routes, JSON errors, `Range` requests for audio/video, password protection), path traversal, forced download of `.html`/`.svg`, CSP compatibility of the page |
| `test_viewer_js.py` | 2 | Runs the Node tests below (skipped without Node) |
| `test_phase4.py` | 20 | Search index (same results as a scan, Japanese text, backfill, deletes), media gallery, jump-to-date, the new HTTP routes |
| `test_verify_archive.py` | 57 | The verification queries: a good archive passes, each kind of corruption is caught, files on disk, `--deep`, exit codes |

`schema_v1.sql` is a frozen copy of the version 1 schema used by the migration tests.
`demo_archive.py` builds a small realistic archive (channels, a thread, a forum post, replies, embeds,
image/audio attachments, reactions, members...) used by the viewer tests; you can also use it to try
the viewer: `python tests/demo_archive.py demo/9000.db && python src/view_archive.py demo/9000.db --open`.

### JavaScript tests (the viewer's page)

| File | Needs | What it covers |
|---|---|---|
| `tests/js/markdown.test.js` | Node 18+ | The markdown renderer: formatting, code, links (only http/https), mentions, emoji, timestamps, quotes/lists/headings, and XSS attempts (HTML, attribute breakouts, `javascript:` links, placeholder injection) |
| `tests/js/ui_smoke.test.js` | Node 18+ and `npm install jsdom` | Starts the real server on the demo archive, loads the real page in a headless DOM and clicks through it: channel list and switching, a forum post, jump-to-date, system messages, replies, mentions, reactions, embeds, spoilers, pins, members, media gallery, search and its suggestions, hiding results on an outside click, the theme switch, and "no script errors". Skipped when jsdom is missing. |

```bash
node --test tests/js/markdown.test.js
npm install --no-save jsdom
node --test tests/js/ui_smoke.test.js       # optional
```

These tests run in a simulated DOM, not in a real browser, so they cannot judge layout or looks.

## Verifying a real archive

```bash
python src/verify_archive.py archive/<guild_id>.db
python src/verify_archive.py archive/<guild_id>.db --samples 10     # more example rows
python src/verify_archive.py archive/<guild_id>.db --strict         # warnings also fail
python src/verify_archive.py archive/<guild_id>.db --deep           # also re-hash downloaded files
python src/verify_archive.py --sql > checks.sql                     # the queries, to run by hand
sqlite3 archive/<guild_id>.db < checks.sql
```

The database is opened read-only. Each check is a query that returns the *offending* rows, so no
rows means it passed. Downloaded files are looked for in `<guild_id>_media/` next to the database.
Exit codes: `0` ok, `1` failed checks, `2` not an archive.

| Level | Checks |
|---|---|
| error | `sqlite_integrity`, `foreign_keys`, `schema_version`, `guild_single_row`, `default_role_present`, `category_parents_exist`, `permissions_are_numeric`, `json_columns_valid`, `message_time_matches_snowflake`, `authors_in_users`, `mentioned_users_in_users`, `attachments_sane`, `reactions_sane`, `state_matches_messages`, `members_in_users`, `reaction_users_in_users`, `media_items_have_files`, `media_files_on_disk` |
| warn | `overwrite_roles_exist`, `special_channels_exist`, `edited_after_created`, `archive_not_empty`, `channels_fully_exported`, `text_channels_have_state`, `messages_in_known_channels`, `empty_message_ratio`, `media_not_downloaded`, `threads_have_state`, `threads_parent_known`, `member_roles_exist`, `reaction_users_incomplete` |
| info | `reply_targets_archived`, `reaction_users_match_counts`, `mentioned_roles_exist` |

Worth knowing about:

- **`message_time_matches_snowflake`** recomputes each message's timestamp from its id (the first 42
  bits are milliseconds since the Discord epoch). A mismatch means corrupted ids or dates.
- **`empty_message_ratio`** fires when over 20% of normal messages have no text, attachment, embed or
  sticker. That almost always means the **Message Content Intent** is off in the Developer Portal.
- **`media_files_on_disk`** checks that every downloaded file exists with the recorded size; with
  `--deep` it also re-hashes it, which catches silent corruption.
- **`reaction_users_match_counts`** is informational: people can react or un-react between the message
  export and the reactor export.

Expected, harmless warnings on a real server: `text_channels_have_state` if you used `--channels`,
`channels_fully_exported` for channels the bot cannot read or that stopped at `--limit`, and
`media_not_downloaded` for media that no longer exists on Discord (deleted messages or emojis).

## Handy ad-hoc queries

```sql
-- Anything not finished?
SELECT channel_name, status, error FROM export_state WHERE status != 'complete';

-- Gaps check: messages per month (look for suspicious holes)
SELECT substr(created_at, 1, 7) AS month, COUNT(*) FROM messages GROUP BY 1 ORDER BY 1;

-- Newest message per channel, to compare with what Discord shows
SELECT c.name, MAX(m.created_at) FROM messages m JOIN channels c ON c.id = m.channel_id GROUP BY c.id;

-- Threads without exported messages
SELECT t.id, t.name FROM threads t LEFT JOIN export_state s ON s.channel_id = t.id WHERE s.channel_id IS NULL;

-- Disk space used by media, by kind
SELECT i.kind, COUNT(*) AS items, SUM(f.size) / 1048576.0 AS mb
FROM media_items i JOIN media_files f ON f.sha256 = i.sha256 GROUP BY i.kind;

-- Space saved by de-duplication
SELECT (SELECT SUM(f.size) FROM media_items i JOIN media_files f ON f.sha256 = i.sha256) / 1048576.0 AS referenced_mb,
       (SELECT SUM(size) FROM media_files) / 1048576.0 AS stored_mb;
```
