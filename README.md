# wa-vault

Local web utility and CLI for archiving selected WhatsApp Android conversations into portable, single-file SQLite containers (`.waarchive`) and reading them offline.

## Overview

`wa-vault` pulls `msgstore.db.crypt15` from an unrooted USB-connected Android device via ADB, decrypts it locally in memory using your 64-digit hex end-to-end encrypted backup key, lets you choose which chats to archive, selectively pulls only the media files referenced by those chats, deduplicates media by SHA-256, and writes everything into one `.waarchive` SQLite file.

Key capabilities:

- **Single-file container (`.waarchive`):** Plain SQLite 3 database with a versioned schema, WAL checkpointed and switched back to `DELETE` journal mode after writes so no `-wal` or `-shm` sidecar files remain.
- **Selective media pull & SHA-256 deduplication:** Only pulls media referenced by selected chats; identical forwarded images, videos, or stickers are stored once.
- **Incremental sync & missing-media audit:** Sync newer messages into an existing `.waarchive`, update reactions, skip already-archived media, list missing media files from the device, and backfill them on a later sync.
- **Offline web reader:** Opens any `.waarchive` directly without extracting to disk, with WhatsApp Dark Mode UI, collapsible chat sidebar, bidirectional infinite scrolling for 100,000+ messages, SQLite FTS5 full-text search (with Turkish diacritic folding, sender/date/type/starred filters), custom bounded calendar & year-grouped month picker, perspective flip, persistent starred messages, tabbed chat statistics & contact aliases, infinite-scroll media/docs/links browser, image lightbox, HTTP `206 Partial Content` streaming via `sqlite3.Blob` for video/audio seeking, and interactive waveform `.opus` voice note playback.
- **Opt-in GPU/CPU media compaction:** Default mode is strictly lossless. Optional transcoding (`ffmpeg`) re-encodes large videos (NVIDIA NVENC / Intel QSV / AMD AMF / CPU), converts large JPEG/PNG photos to transparent WebP (skipping stickers), and converts large MP3/M4A audio to 64 kbps Opus (skipping WhatsApp voice notes), replacing blobs only when savings meet the threshold.
- **Portable USB export (Classic Folder & Single-File Packed Bundle):** Exports either individual files under `media/` or a single fast `media/archive.pack` (`WAVPACK1`) alongside `media/favorites.json`, with selectable cross-platform `index.html` viewer and standalone Windows `Open-Chat.exe` launcher (low-RAM tail-parsed index, auto-saved favorites, and 1-click SHA-256 verified selective media extraction).
- **Local-first security:** Binds to `127.0.0.1` by default with loopback `Host`/`Origin` CSRF & DNS-rebinding guards, sandboxed media headers (`nosniff`, `Content-Security-Policy: default-src 'none'; sandbox`), RFC 5987 UTF-8 downloads, atomic file writes with `fsync`, and automatic cleanup of transient decrypted databases.

## Prerequisites

- **Python 3.11+** (requires `sqlite3` compiled with FTS5 and `Connection.blobopen`, included in standard Python 3.11+ distributions).
- **Android Platform Tools (`adb`):** Required for pulling databases and media from a connected Android phone. `wa-vault` checks `PATH`, standard Android SDK folders, and its own managed cache automatically. If `adb` is not installed yet, run `wa-vault setup-adb` or click **Install ADB** in the web UI to download the official Google Platform Tools automatically. Not required if you only read existing `.waarchive` files.
- **FFmpeg (`ffmpeg` / `ffprobe`):** Optional. Only needed when enabling GPU/CPU video compaction or WebP photo optimization. Run `wa-vault setup-ffmpeg` or click **Install FFmpeg** in the web UI to download a static build automatically.

## Getting Your 64-Digit E2EE Backup Key on Android

1. On your Android phone, open **WhatsApp > Settings > Chats > Chat backup**.
2. Open **End-to-end encrypted backup** and turn it on.
3. Choose **Use 64-digit encryption key instead** and copy the 64-character hexadecimal key to a password manager.
4. Tap **Back Up** to ensure a fresh `msgstore.db.crypt15` exists on internal storage.
5. Enable **USB debugging** in Android Developer Options and connect the device via USB.

`wa-vault` accepts the key only in memory (via POST request body or prompt) and never writes it to disk, logs, query parameters, or browser storage.

## Installation

```bash
git clone https://github.com/aliumutidiz/wa-vault.git
cd wa-vault
python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
# .\.venv\Scripts\Activate.ps1
pip install -e .
```

Optional extras:

```bash
# Enable standalone Windows Open-Chat.exe generation in portable USB exports
pip install -e ".[exe]"

# Development, linting, and running tests
pip install -e ".[dev]"
```

## Quick Start

Start the local web UI (binds to `127.0.0.1:8000` by default):

```bash
wa-vault serve
```

Download official Google Android Platform Tools automatically if `adb` is not already installed:

```bash
wa-vault setup-adb
```

Open an existing `.waarchive` directly in the offline reader:

```bash
wa-vault open path/to/chat.waarchive
```

Export an archive to a portable USB folder (classic `media/` files, or packed single-file `media/archive.pack` with optional Windows `Open-Chat.exe` launcher):

```bash
# Classic individual-file folder
wa-vault export path/to/chat.waarchive -o ./exported-chat

# Fast single-file USB bundle (media/archive.pack + media/favorites.json + index.html + Open-Chat.exe)
wa-vault export path/to/chat.waarchive -o ./usb-bundle --packed --exe
```

Selectively unpack media categories from a `media/archive.pack` file:

```bash
wa-vault unpack ./usb-bundle/media/archive.pack --only photos,videos --organize
```

Audit missing media recorded in an archive:

```bash
wa-vault audit path/to/chat.waarchive
```

Optionally compact large videos, large JPEG/PNG photos, and large MP3/M4A audio inside an existing archive using GPU or CPU encoding:

```bash
wa-vault setup-ffmpeg
wa-vault compact path/to/chat.waarchive --min-mb 5 --crf 25 --images --audio
```

### Configuration Flags and Environment Variables

| Flag | Environment Variable | Default | Purpose |
| --- | --- | --- | --- |
| `--host` | `WA_VAULT_HOST` | `127.0.0.1` | Bind address (never `0.0.0.0` by default) |
| `--port` | `WA_VAULT_PORT` | `8000` | HTTP port |
| `--workspace` | `WA_VAULT_WORKSPACE` | `./workspace` | Runtime workspace (`tmp/`, `archives/`, `exports/`) |
| `--keep-temp` | — | off | Keep decrypted `msgstore.db` after sync instead of deleting it |
| `--no-browser` | — | off | Do not launch the default browser on startup |

## `.waarchive` Format Specification

A `.waarchive` file is a standard SQLite 3 database (`schema_version = "1"`). You can inspect or query it directly with `sqlite3` or any SQLite client decades from now without `wa-vault`.

- `meta(key TEXT PRIMARY KEY, value TEXT)`: Archive metadata (`schema_version`, `created_at`, `last_synced_at`, `source_type`, `compacted`).
- `contacts(jid TEXT PRIMARY KEY, phone TEXT, display_name TEXT)`: Participant JIDs and user-editable aliases.
- `chats(jid TEXT PRIMARY KEY, title TEXT, is_group INTEGER, last_message_ts INTEGER, message_count INTEGER)`: Archived conversations.
- `media(sha256 TEXT PRIMARY KEY, mime_type TEXT, original_name TEXT, original_path TEXT, byte_size INTEGER, width INTEGER, height INTEGER, duration_ms INTEGER, is_compacted INTEGER, data BLOB)`: Content-addressed deduplicated media blobs.
- `messages(id INTEGER PRIMARY KEY, wa_key_id TEXT UNIQUE, chat_jid TEXT, sender_jid TEXT, from_me INTEGER, timestamp_ms INTEGER, message_type TEXT, body TEXT, quoted_wa_key_id TEXT, quoted_preview TEXT, media_sha256 TEXT, media_caption TEXT, missing_media_path TEXT, raw_meta_json TEXT)`: Ordered messages indexed on `(chat_jid, timestamp_ms, id)`.
- `reactions(message_wa_key_id TEXT, sender_jid TEXT, emoji TEXT, timestamp_ms INTEGER, UNIQUE(message_wa_key_id, sender_jid))`: Latest reaction per sender per message.
- `starred_messages(message_id INTEGER PRIMARY KEY, starred_at TEXT NOT NULL)`: User-starred favorite messages.
- `messages_fts`: SQLite FTS5 external-content virtual table indexing `body` and `media_caption`, maintained incrementally via SQLite triggers.

## Known Limitations

- **Contact names on unrooted Android:** WhatsApp's `wa.db` (which maps JIDs to address book names) resides in protected app storage inaccessible via ADB without root. `wa-vault` defaults 1:1 chats to the phone number derived from the JID and provides a built-in contact alias editor in Reader mode whose changes persist across incremental syncs.
- **View-once and deleted messages:** Recorded as explicit placeholders (`view_once` / `deleted`) without failing sync; WhatsApp does not retain decrypted media payloads for expired view-once messages.
- **Un-downloaded media:** Older media that has not been downloaded onto the phone is recorded under `missing_media_path` and surfaced in the Missing Media Audit view. Opening those items inside WhatsApp on the phone and running an incremental sync backfills them into the existing archive.
- **Encryption format:** Supports WhatsApp `.crypt15` backups (64-digit hex key). Legacy `.crypt12`/`.crypt14` keyfiles are not targeted.

## Running Tests and Linting

```bash
ruff check src tests
ruff format --check src tests
pytest
```

All tests run offline against synthetic SQLite fixtures and dummy media files.

## License

MIT. See [LICENSE](LICENSE).
