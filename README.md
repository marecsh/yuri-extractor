# yuri-extractor

Archive a Discord server you own into a single, resumable **SQLite** database (plus an optional folder of downloaded media), and browse it in your web browser in a minimal Discord-like page.

> **Status:** the exporter (structure, messages, threads, reactions, members, media) and the web viewer (with full-text search, light theme, media gallery and jump-to-date) are implemented, see the [roadmap](#roadmap).

## Features

- **Server structure:** settings, roles, channels and categories with permission overwrites, custom emojis and stickers, scheduled events, webhook metadata (never tokens)
- **Messages:** authors, timestamps, edits, replies, pins, mentions, attachments metadata, embeds, stickers, reaction counts, system messages, forwarded-message snapshots
- **Threads and forum posts:** active and archived, with their messages
- **Optional extras:** who reacted (`--reactions`), a member snapshot (`--members`), downloaded media (`--media`)
- **Media downloads:** attachments, emojis, stickers, avatars and role icons, stored once per distinct file (SHA-256), refreshed automatically when Discord's CDN links expire
- **Resumable and incremental:** stop at any time and rerun the same command, or rerun later to fetch only new messages
- **Crash-safe:** messages and their checkpoint are committed in one transaction
- **Web viewer:** browse the archive in a Discord-like page (channels, threads, forum posts, replies, embeds, audio/video/image attachments, reactions, pins, members, indexed search, media gallery, jump-to-date, light and dark themes), read-only and entirely local
- **Verifiable:** `verify_archive.py` runs 34 consistency checks on the result
- REST only: no gateway connection, so no presence or message intents beyond what is listed under [Setup](#setup)

## Terms of Service

This tool authenticates with an official **bot token** that you invite to your own server. It does **not** support user tokens: automating a user account ("self-botting") violates Discord's Terms of Service and can get your account banned.

## Project layout

```
yuri-extractor/
├── src/
│   ├── extract_yuri.py     the exporter (CLI)
│   ├── media.py            the media downloader
│   ├── search_index.py     the full-text search index (CLI)
│   ├── verify_archive.py   archive verification (CLI)
│   ├── view_archive.py     the web viewer server (CLI)
│   └── viewer/             the viewer's page (index.html, app.js, markdown.js, search.js, theme.js, style.css)
├── tests/                  unit tests, see TESTING.md
├── pytest.ini
├── requirements.txt
└── requirements-dev.txt
```

## Requirements

- Python 3.10+
- [`discord.py`](https://pypi.org/project/discord.py/) 2.4+ (this also provides `aiohttp`, used for downloads)

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Setup

1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications) and add a **Bot**.
2. Under **Bot → Privileged Gateway Intents**, enable:
   - **Message Content Intent** (required, otherwise message bodies are returned empty)
   - **Server Members Intent** (only if you want `--members`)
3. Invite the bot to your server (replace `YOUR_APP_ID`):

   ```
   https://discord.com/oauth2/authorize?client_id=YOUR_APP_ID&scope=bot&permissions=66560
   ```

   `66560` = *View Channels* + *Read Message History*, which is enough for everything except the optional items below. The bot also needs access to any private channels you want archived.

   | Optional permission | Needed for |
   |---|---|
   | Manage Threads | private archived threads |
   | Manage Webhooks | webhook metadata (skipped without it) |

4. Copy the bot token and export it:

   ```bash
   export DISCORD_BOT_TOKEN=your-token-here
   ```

## Usage

```bash
# Find your server ID
python src/extract_yuri.py --list-guilds

# Messages, threads, emojis, stickers, events: no media, no reactor lists
python src/extract_yuri.py --guild-id 123456789012345678 --out ./archive

# Everything: also downloads media, records who reacted, snapshots members
python src/extract_yuri.py --guild-id 123456789012345678 --out ./archive --all

# Include only specified channels, and their first 500 messages
python src/extract_yuri.py --guild-id 123456789012345678 --channels 111 222 --limit 500

# Exclude specified channels
python src/extract_yuri.py --guild-id 123456789012345678 --exclude-channels 111 222

# Media only up to 25 MB, attachments and emojis only
python src/extract_yuri.py --guild-id 123456789012345678 --media \
    --media-kinds attachment,emoji --max-file-size 25

# Check the result
python src/verify_archive.py archive/123456789012345678.db
```

| Option | Description |
|---|---|
| `--token` | Bot token. Prefer the `DISCORD_BOT_TOKEN` env var so it stays out of shell history. |
| `--guild-id` | ID of the server to export. |
| `--out` | Output directory. Default: `archive`. The database is `<out>/<guild_id>.db`, media goes in `<out>/<guild_id>_media/`. |
| `--channels` | Only export these channel IDs. Threads of a selected channel are included; a thread ID can also be given directly. |
| `--exclude-channels` | Skip these channel IDs and their threads; a thread ID can also be given. Cannot be combined with `--channels`. Data already in the archive is kept. |
| `--limit N` | Archive at most N messages per channel or thread, oldest first, counting messages already archived. Never deletes anything. |
| `--no-threads` | Skip threads and forum posts (they are exported by default). |
| `--reactions` | Also record who reacted. One extra request per message that has reactions. |
| `--members` | Also snapshot members (nickname, join date, roles). Needs the Server Members Intent. |
| `--media` | Download attachments, emojis, stickers, avatars and role icons. |
| `--media-kinds LIST` | With `--media`: comma-separated subset of `attachment,emoji,sticker,avatar,role_icon`. |
| `--max-file-size MB` | With `--media`: skip larger files (they stay marked `skipped` and are retried if you raise the limit). |
| `--media-concurrency N` | Parallel downloads. Default 4. |
| `--all` | Shorthand for `--media --reactions --members`. |
| `--fresh` | Delete and re-export already archived messages of the selected channels. |
| `--checkpoint-every` | Messages per transaction and checkpoint. Default 200. |
| `--list-guilds` | List the servers the bot is in, then exit. |
| `-v`, `--verbose` | Debug logging. |

### How resuming works

- **Messages:** the resume point of each channel or thread is the newest message already stored. Rerunning asks Discord only for newer messages, so the same command resumes an interrupted run and also does incremental updates. Edits and deletions of already archived messages are **not** re-synced.
- **Reaction users:** reactions are tracked individually (`users_fetched`), so an interrupted `--reactions` run continues where it stopped, and you can add `--reactions` to an archive made without it.
- **Media:** every item that is not `ok` (pending, failed, skipped) is retried on the next `--media` run. Discord's attachment links expire after a while, so for older attachments the message is fetched again to obtain a fresh link.
- **Upgrading from an older version:** the database is migrated in place on first open. A copy of the old file is saved as `<name>.db.v1.bak` first.

### Media storage

```
archive/
├── 123456789012345678.db
└── 123456789012345678_media/
    ├── ab/abcdef0123...89.png      named by SHA-256, stored once however often it is used
    └── ...
```

The database maps every attachment, emoji, sticker, avatar and role icon to its file, see [the queries below](#example-queries).

## Browsing the archive

```bash
python src/view_archive.py archive/123456789012345678.db --open
```

This starts a small local web server and opens the archive in your browser at `http://localhost:8000/`. It is strictly **read-only**, needs no extra packages, and reads the database and the `<guild_id>_media/` folder next to it.

What you see: the server icon and name, channels grouped by category (private channels get a lock), threads nested under their channel, forum channels as a list of posts, and for each channel the message history with:

- avatars, author colours (from member roles, if you exported members), Bot/Webhook tags, grouped consecutive messages, date separators
- Discord markdown: bold, italics, underline, strikethrough, spoilers, code blocks, quotes, headings, lists, links, `@mentions`, `#channels`, custom emoji and timestamps
- replies (click to jump to the original), edited marks, pins, system messages (joins, pins, ...)
- embeds, images (click to enlarge), video and **audio players**, other files as download cards, stickers, forwarded messages
- reactions (hover to see who reacted, if you exported them)
- infinite scroll in both directions, links you can bookmark (`#/channel/<id>/<message id>`), a pinned-messages panel, a member list, a per-channel media gallery (images, video, audio; a forum's gallery covers its posts), a date picker that jumps to the first message of that day, a light/dark switch (follows your system until you choose), and search with suggestions as you type: `from:`, `mentions:`, `in:`, `has:link|embed|attachment|image|video|audio|pinned`, `before:`, `during:`, `after:` (year, month or day), plus words. Quote names with spaces. Clicking outside the results hides them

| Option | Description |
|---|---|
| `--port N` | Port to listen on. Default 8000. |
| `--open` | Open the page in your browser. |
| `--host ADDRESS` | Address to listen on. Default `127.0.0.1` (this computer only). |
| `--password TEXT` | Ask for this password (any username). Also read from `VIEWER_PASSWORD`. |
| `--offline` | Never contact the internet: no remote embed images, avatars or emoji. |
| `--media-dir PATH` | Use a media folder other than `<db name>_media/`. |
| `-v` | Log every request. |

To try it without a Discord server: `python tests/demo_archive.py demo/9000.db` then `python src/view_archive.py demo/9000.db --open`.

### Sharing and security

- By default only your own computer can connect. To let other people on your network look, use `--host 0.0.0.0 --password something`; without a password the viewer prints a warning, because the archive contains private messages. Do not expose it to the internet.
- The page loads no scripts from anywhere else and is served with a strict Content-Security-Policy. Uploaded files are served with `nosniff`, sandboxed, and anything that is not an image, audio or video is forced to download, so a malicious `.html` or `.svg` in your archive cannot run in the viewer.
- Without `--offline`, the browser may fetch remote images itself: images in embeds, and media you did not download (links to Discord's CDN, which expire for attachments). That reveals your IP address to those servers. Download media with `--media` for a fully local archive, and use `--offline` to guarantee nothing is requested.
- Search is a case-insensitive substring search over message text, backed by a full-text index (SQLite FTS5, trigram). Queries shorter than 3 characters, and archives without the index, are scanned instead.
- The exporter builds the index. To add it to an existing archive without contacting Discord: `python src/search_index.py archive/<guild_id>.db`. It makes the database noticeably larger.
- The viewer needs a schema v2 archive. Run `extract_yuri.py` once on an older archive to upgrade it.

## Database schema

The schema is versioned with `PRAGMA user_version` (currently `2`). The diagram renders natively on GitHub.

```mermaid
erDiagram
    guild {
        INTEGER id PK
        TEXT name
        TEXT description
        INTEGER owner_id
        TEXT features "JSON array"
        INTEGER system_channel_id
    }

    guild_assets {
        TEXT kind PK "icon, banner, splash"
        TEXT filename
        BLOB data
    }

    roles {
        INTEGER id PK
        TEXT name
        INTEGER position
        TEXT permissions "decimal bitfield"
        INTEGER is_default "the everyone role"
        TEXT icon_url
    }

    channels {
        INTEGER id PK
        TEXT name
        TEXT type
        INTEGER category_id
        TEXT topic
        TEXT available_tags "JSON, forum channels"
    }

    channel_overwrites {
        INTEGER channel_id PK, FK
        INTEGER target_id PK "role or member id"
        TEXT target_type "role or member"
        TEXT allow "decimal bitfield"
        TEXT deny "decimal bitfield"
    }

    emojis {
        INTEGER id PK
        TEXT name
        INTEGER animated
        TEXT role_ids "JSON array"
        TEXT url
    }

    stickers {
        INTEGER id PK
        TEXT name
        TEXT emoji
        TEXT format
        TEXT url
    }

    scheduled_events {
        INTEGER id PK
        TEXT name
        TEXT start_time
        TEXT status
        TEXT location
        INTEGER user_count
    }

    webhooks {
        INTEGER id PK
        TEXT name
        INTEGER channel_id
        TEXT type
    }

    threads {
        INTEGER id PK "also the channel_id of its messages"
        INTEGER parent_id
        TEXT name
        TEXT type
        INTEGER archived
        INTEGER locked
        TEXT applied_tags "JSON, forum posts"
    }

    users {
        INTEGER id PK
        TEXT name
        TEXT global_name
        INTEGER bot
        TEXT avatar_hash
        TEXT avatar_url
    }

    members {
        INTEGER user_id PK
        TEXT nick
        TEXT joined_at
        TEXT premium_since
        INTEGER pending
    }

    member_roles {
        INTEGER user_id PK, FK
        INTEGER role_id PK
    }

    messages {
        INTEGER id PK "snowflake, ordered by time"
        INTEGER channel_id "channel or thread id"
        TEXT type
        TEXT created_at
        TEXT edited_at
        INTEGER author_id
        TEXT author_name "denormalised on purpose"
        INTEGER webhook_id
        TEXT content
        TEXT system_content
        INTEGER pinned
        INTEGER ref_message_id "reply target"
        TEXT embeds "JSON array"
        TEXT forwarded_snapshots "JSON array"
    }

    message_mentions {
        INTEGER message_id PK, FK
        TEXT kind PK "user, role, channel"
        INTEGER target_id PK
    }

    attachments {
        INTEGER id PK
        INTEGER message_id FK
        TEXT filename
        TEXT url
        INTEGER size
        TEXT content_type
    }

    message_stickers {
        INTEGER message_id PK, FK
        INTEGER sticker_id PK
        TEXT name
    }

    message_reactions {
        INTEGER message_id PK, FK
        TEXT emoji_key PK "c:id or u:char"
        TEXT emoji_name
        INTEGER count
        INTEGER users_fetched "0 todo, 1 done, 2 message gone"
    }

    reaction_users {
        INTEGER message_id PK, FK
        TEXT emoji_key PK, FK
        INTEGER user_id PK
    }

    media_items {
        TEXT kind PK "attachment, emoji, sticker, avatar, role_icon"
        TEXT ref PK "id, avatar hash or icon url path"
        TEXT url
        TEXT status "pending, ok, failed, skipped"
        TEXT sha256 FK
        TEXT error
    }

    media_files {
        TEXT sha256 PK
        INTEGER size
        TEXT content_type
        TEXT path "relative to the media folder"
    }

    export_state {
        INTEGER channel_id PK "channel or thread id"
        TEXT channel_name
        TEXT status "partial, limited, complete, forbidden, error"
        INTEGER last_message_id
        INTEGER message_count
        TEXT error
    }

    runs {
        INTEGER id PK
        TEXT started_at
        TEXT finished_at
        INTEGER new_messages
    }

    meta {
        TEXT key PK
        TEXT value
    }

    channels ||--o{ channel_overwrites : "cascade delete"
    channels |o..o{ channels : "category_id"
    channels ||..o{ threads : "parent_id"
    channels ||..o{ messages : "channel_id, no FK"
    threads ||..o{ messages : "channel_id, no FK"
    channels ||..o| export_state : "channel_id"
    threads ||..o| export_state : "channel_id"
    users ||..o{ messages : "author_id, no FK"
    users ||..o| members : "user_id"
    members ||--o{ member_roles : "cascade delete"
    messages |o..o{ messages : "ref_message_id"
    messages ||--o{ message_mentions : "cascade delete"
    messages ||--o{ attachments : "cascade delete"
    messages ||--o{ message_stickers : "cascade delete"
    messages ||--o{ message_reactions : "cascade delete"
    message_reactions ||--o{ reaction_users : "cascade delete"
    users ||..o{ reaction_users : "user_id"
    attachments ||..o| media_items : "kind attachment, ref id"
    emojis ||..o| media_items : "kind emoji, ref id"
    stickers ||..o| media_items : "kind sticker, ref id"
    media_files ||--o{ media_items : "sha256"
```

*Solid lines are enforced foreign keys. Dotted lines are logical references that are intentionally not enforced, so a message can be archived even if its author, channel or reply target is not in the database. Some tables are shown with a subset of their columns, see `SCHEMA_SQL` and `NEW_TABLES_SQL` in `src/extract_yuri.py` for the full definitions.*

### Conventions

- **Snowflake IDs are `INTEGER`.** They fit in SQLite's signed 64-bit range, and sorting by ID sorts by time.
- **Permission bitfields are `TEXT`** (decimal strings) so they cannot overflow and survive round-trips through JavaScript.
- **Timestamps are ISO-8601 UTC text.**
- **Threads are channels as far as messages go:** a thread's messages are stored in `messages` with `channel_id` set to the thread's ID, and its resume state is in `export_state`.
- **Author fields on `messages` are denormalised.** Webhook messages carry a per-message name and avatar that a single row in `users` cannot represent. `users` holds the latest snapshot per real user, and webhook identities are not written to it.
- **`message_mentions.target_id` is polymorphic**, interpreted according to `kind`. **`channel_overwrites.target_id`** refers to a role or a user depending on `target_type`.
- **Media is content-addressed.** `media_items` lists every referenced asset and its download status; finished items point at a row in `media_files`, so ten emojis with identical images share one file.
- **Structure tables** (`guild`, `roles`, `channels`, `channel_overwrites`, `emojis`, `stickers`, `scheduled_events`, `webhooks`, `members`) are replaced with a fresh snapshot on every run. **Message tables** only ever grow, unless you use `--fresh`. `threads` are updated in place.
- **Webhook tokens are never stored.** The `webhooks` table has no column that could hold one.
- `attachments.local_path` and `attachments.downloaded_at` are unused since schema v2 (see `media_items`); they are kept to avoid rebuilding the table.

### Example queries

```sql
-- Progress per channel and thread
SELECT channel_name, status, message_count FROM export_state;

-- Busiest channels (threads are counted under their own names)
SELECT COALESCE(c.name, t.name) AS name, COUNT(*) AS messages
FROM messages m
LEFT JOIN channels c ON c.id = m.channel_id
LEFT JOIN threads t ON t.id = m.channel_id
GROUP BY m.channel_id ORDER BY messages DESC;

-- Every attachment with its downloaded file
SELECT m.id AS message, a.filename, f.path
FROM attachments a
JOIN messages m ON m.id = a.message_id
JOIN media_items i ON i.kind = 'attachment' AND i.ref = CAST(a.id AS TEXT)
JOIN media_files f ON f.sha256 = i.sha256;

-- Who reacted with what, most popular reactors first
SELECT u.name, COUNT(*) AS reactions
FROM reaction_users r JOIN users u ON u.id = r.user_id
GROUP BY u.id ORDER BY reactions DESC LIMIT 10;

-- Forum posts and their tags
SELECT t.name, t.applied_tags, t.archived FROM threads t
JOIN channels c ON c.id = t.parent_id WHERE c.type = 'forum';

-- Members and their roles
SELECT COALESCE(m.nick, u.name) AS member, GROUP_CONCAT(r.name, ', ') AS roles
FROM members m JOIN users u ON u.id = m.user_id
LEFT JOIN member_roles mr ON mr.user_id = m.user_id
LEFT JOIN roles r ON r.id = mr.role_id GROUP BY m.user_id;

-- Media that did not download
SELECT kind, status, error, COUNT(*) FROM media_items WHERE status != 'ok' GROUP BY 1, 2, 3;

-- Embed titles (JSON)
SELECT m.id, json_extract(e.value, '$.title') AS title
FROM messages m, json_each(m.embeds) e WHERE m.embeds IS NOT NULL;
```

## Verifying an archive

```bash
python src/verify_archive.py archive/<guild_id>.db            # checks, read-only
python src/verify_archive.py archive/<guild_id>.db --deep     # also re-hash every downloaded file
python src/verify_archive.py archive/<guild_id>.db --strict   # warnings fail too
python src/verify_archive.py --sql > checks.sql               # the queries, to run by hand
```

Exit codes: `0` ok, `1` failed checks, `2` not an archive. Errors mean the archive is inconsistent, warnings point at things to look at (unfinished channels, media still missing, a missing Message Content Intent), info lines are just facts. The full list of checks is in [TESTING.md](tests/TESTING.md).

## Testing

```bash
pip install -r requirements-dev.txt
pytest
```

No network, token or Discord server is needed. See [TESTING.md](tests/TESTING.md).

## Limitations

- Only text and announcement channels, their threads, and forum posts are exported. Voice channel chat and DMs are not.
- Reactions are stored as counts plus (with `--reactions`) the list of who reacted. The two can differ slightly if people reacted between the two steps.
- Webhook avatars, polls, message components and server invites are not exported.
- Edits and deletions of messages that are already archived are not re-synced.
- Discord's CDN links expire. Run `--media` while the server still exists: media that is no longer reachable (deleted messages, deleted emojis) ends up as `failed`.
- Member data needs the privileged Server Members Intent, and a bot in 100+ servers needs Discord's approval for privileged intents.
- The viewer shows what was archived: images and files you did not download (`--media`) appear as "not downloaded" cards, and images inside embeds are only available online. Lottie stickers cannot be displayed. Voice, polls and message components are not shown.

## Privacy

An archive contains other people's messages, names, avatars and possibly files. Tell your members before archiving, and plan how you will honour deletion or opt-out requests (for example GDPR requests). Keep the `.db` file and the media folder somewhere private and never commit them to a repository (the included `.gitignore` excludes them).

## Roadmap

- [x] **Phase 1:** exporter MVP (structure, messages, resumable SQLite storage)
- [x] **Phase 2:** full-fidelity export (media downloads, emojis and stickers, threads and forum posts, reaction users, member snapshot, scheduled events)
- [x] **Phase 3:** web viewer (local, read-only, Discord-like)
- [x] **Phase 4:** viewer polish (full-text search index, light theme, per-channel media gallery, jump-to-date)
- [ ] **Phase 5:** packaging (static HTML export you can host or zip, Docker image, setup wizard)

## License

This project is licensed under the
[PolyForm Noncommercial License 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0).

Commercial use is prohibited without prior written permission
from the copyright holder.
