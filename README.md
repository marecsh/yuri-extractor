# discord-archiver

Archive a Discord server you own into a single, resumable **SQLite** database, with the long-term goal of migrating it to a self-hosted [Fluxer](https://fluxer.app) server.

> **Status:** Phase 1 (exporter MVP) is implemented. Media downloads, threads, emojis and the Fluxer importer are planned. See the [roadmap](#roadmap).

## Features

- Exports server metadata, roles, channels/categories and permission overwrites
- Exports full message history: authors, timestamps, edits, replies, pins, mentions, attachments metadata, embeds, stickers, reaction counts, system messages and forwarded-message snapshots
- **Resumable and incremental:** stop at any time, rerun the same command to continue, or rerun later to fetch only new messages
- **Crash-safe:** messages and their checkpoint are committed in one transaction
- **Single-file output:** everything lives in `<out>/<guild_id>.db`
- REST only: no gateway connection, so no member or presence intents are required

## Terms of Service

This tool authenticates with an official **bot token** that you invite to your own server. It does **not** support user tokens: automating a user account ("self-botting") violates Discord's Terms of Service and can get your account banned.

## Requirements

- Python 3.10+
- [`discord.py`](https://pypi.org/project/discord.py/) 2.4+

```bash
pip install -r requirements.txt
```

## Setup

1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications) and add a **Bot**.
2. Under **Bot → Privileged Gateway Intents**, enable **Message Content Intent**. Without it, message bodies are returned empty.
3. Invite the bot to your server (replace `YOUR_APP_ID`):

   ```
   https://discord.com/oauth2/authorize?client_id=YOUR_APP_ID&scope=bot&permissions=66560
   ```

   `66560` = *View Channels* + *Read Message History*. The bot also needs access to any private channels you want archived.
4. Copy the bot token and export it:

   ```bash
   export DISCORD_BOT_TOKEN=your-token-here
   ```

## Usage

```bash
# Find your server ID
python extract_yuri.py --list-guilds

# Export everything
python extract_yuri.py --guild-id 123456789012345678 --out ./archive

# Only some channels
python extract_yuri.py --guild-id 123456789012345678 --channels 111 222

# Re-export selected channels from scratch
python extract_yuri.py --guild-id 123456789012345678 --channels 111 --fresh
```

| Option | Description |
|---|---|
| `--token` | Bot token. Prefer the `DISCORD_BOT_TOKEN` env var so it stays out of shell history. |
| `--guild-id` | ID of the server to export. |
| `--out` | Output directory. The database is `<out>/<guild_id>.db`. Default: `archive`. |
| `--channels` | Only export messages from these channel IDs. |
| `--checkpoint-every` | Messages per transaction and checkpoint. Default: `200`. |
| `--fresh` | Delete and re-export already archived messages of the selected channels. |
| `--list-guilds` | List the servers the bot is in, then exit. |
| `-v`, `--verbose` | Debug logging. |

### How resuming works

The resume point for each channel is the newest message already stored in `messages`. Rerunning the command asks Discord only for messages newer than that, so the same command works for both resuming an interrupted run and for incremental updates. Edits and deletions of messages that are already archived are **not** re-synced.

## Database schema

The schema is versioned with `PRAGMA user_version` (currently `1`). The diagram below renders natively on GitHub.

```mermaid
erDiagram
    guild {
        INTEGER id PK
        TEXT name
        TEXT description
        INTEGER owner_id
        TEXT created_at
        TEXT features "JSON array"
        INTEGER system_channel_id
        INTEGER rules_channel_id
    }

    guild_assets {
        TEXT kind PK "icon, banner, splash"
        TEXT filename
        TEXT content_type
        BLOB data
    }

    roles {
        INTEGER id PK
        TEXT name
        INTEGER color
        INTEGER position
        TEXT permissions "decimal bitfield"
        INTEGER managed
        INTEGER is_default "the everyone role"
        TEXT tags "JSON object"
    }

    channels {
        INTEGER id PK
        TEXT name
        TEXT type
        INTEGER position
        INTEGER category_id
        TEXT topic
        INTEGER nsfw
        INTEGER slowmode_delay
        TEXT available_tags "JSON, forum channels"
    }

    channel_overwrites {
        INTEGER channel_id PK, FK
        INTEGER target_id PK "role or member id"
        TEXT target_type "role or member"
        TEXT allow "decimal bitfield"
        TEXT deny "decimal bitfield"
    }

    users {
        INTEGER id PK
        TEXT name
        TEXT global_name
        INTEGER bot
        TEXT avatar_hash
        TEXT avatar_url
        TEXT updated_at "latest snapshot"
    }

    messages {
        INTEGER id PK "snowflake, ordered by time"
        INTEGER channel_id
        TEXT type
        TEXT created_at
        TEXT edited_at
        INTEGER author_id
        TEXT author_name "denormalised on purpose"
        TEXT author_avatar_url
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
        TEXT local_path "reserved for Phase 2"
        TEXT downloaded_at "reserved for Phase 2"
    }

    message_stickers {
        INTEGER message_id PK, FK
        INTEGER sticker_id PK
        TEXT name
        TEXT format
    }

    message_reactions {
        INTEGER message_id PK, FK
        TEXT emoji_key PK "c:id or u:char"
        INTEGER emoji_id
        TEXT emoji_name
        INTEGER animated
        INTEGER count
        INTEGER me
    }

    export_state {
        INTEGER channel_id PK
        TEXT channel_name
        TEXT status "partial, complete, forbidden, error"
        INTEGER last_message_id
        INTEGER message_count
        TEXT error
        TEXT updated_at
    }

    runs {
        INTEGER id PK
        TEXT started_at
        TEXT finished_at
        TEXT tool_version
        INTEGER new_messages
    }

    meta {
        TEXT key PK
        TEXT value
    }

    channels ||--o{ channel_overwrites : "cascade delete"
    channels |o..o{ channels : "category_id"
    channels ||..o{ messages : "channel_id, no FK"
    channels ||..o| export_state : "channel_id"
    users ||..o{ messages : "author_id, no FK"
    messages |o..o{ messages : "ref_message_id"
    messages ||--o{ message_mentions : "cascade delete"
    messages ||--o{ attachments : "cascade delete"
    messages ||--o{ message_stickers : "cascade delete"
    messages ||--o{ message_reactions : "cascade delete"
```

*Solid lines are enforced foreign keys. Dotted lines are logical references that are intentionally not enforced, so a message can be archived even if its author, channel or reply target is not in the database. The `guild` table is shown with a subset of its columns, see `SCHEMA_SQL` in `extract_yuri.py` for the full definition.*

### Conventions

- **Snowflake IDs are `INTEGER`.** They fit in SQLite's signed 64-bit range, and sorting by ID sorts by time.
- **Permission bitfields are `TEXT`** (decimal strings) so they cannot overflow and survive round-trips through JavaScript.
- **Timestamps are ISO-8601 UTC text.**
- **Author fields on `messages` are denormalised.** Webhook messages carry a per-message name and avatar that a single row in `users` cannot represent. `users` holds the latest snapshot per real user, and webhook identities are not written to it.
- **`message_mentions.target_id` is polymorphic**, interpreted according to `kind`.
- **`channel_overwrites.target_id`** refers to a role or a user depending on `target_type`.
- **Structure tables** (`guild`, `roles`, `channels`, `channel_overwrites`) are replaced with a fresh snapshot on every run. **Message tables** only ever grow, unless you use `--fresh`.

### Example queries

```sql
-- Progress per channel
SELECT channel_name, status, message_count FROM export_state;

-- Busiest channels
SELECT c.name, COUNT(*) AS messages
FROM messages m JOIN channels c ON c.id = m.channel_id
GROUP BY c.id ORDER BY messages DESC;

-- Top reactions
SELECT emoji_name, SUM(count) AS total
FROM message_reactions GROUP BY emoji_key ORDER BY total DESC LIMIT 10;

-- Messages with images
SELECT m.id, m.author_name, a.filename
FROM attachments a JOIN messages m ON m.id = a.message_id
WHERE a.content_type LIKE 'image/%';

-- Embed titles (JSON)
SELECT m.id, json_extract(e.value, '$.title') AS title
FROM messages m, json_each(m.embeds) e
WHERE m.embeds IS NOT NULL;
```

## Limitations

- Only text and announcement channels are exported so far. Voice channel chat, DMs and anything the bot cannot see are not included.
- Reactions are stored as counts only. Who reacted is planned for Phase 2.
- Attachment URLs on Discord's CDN expire. Until Phase 2 downloads the files, archived attachment links will eventually stop working.
- Member nicknames and roles per member need the privileged Server Members intent and are not exported yet.
- Polls, components, scheduled events and server emojis/stickers are not exported yet.

## Privacy

An archive contains other people's messages. Tell your members before archiving, and plan how you will honour deletion or opt-out requests (for example GDPR requests). Keep the `.db` file somewhere private and never commit it to a repository.

## Roadmap

- [x] **Phase 1:** exporter MVP (structure, messages, resumable SQLite storage)
- [ ] **Phase 2:** full-fidelity export (attachment and emoji downloads, threads and forum posts, reaction users, member snapshot, scheduled events)
- [ ] **Phase 3:** Fluxer importer (structure, message replay, ID remapping, mentions and replies)
- [ ] **Phase 4:** fidelity and robustness (dry runs, limits handling, progress UI, large-server testing)
- [ ] **Phase 5:** packaging (setup wizard, Docker image, static HTML viewer, incremental sync)

## License

Not yet chosen. Add a `LICENSE` file before publishing.
