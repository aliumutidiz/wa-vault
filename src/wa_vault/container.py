"""Single-file SQLite .waarchive container: schema, incremental sync, and streaming reads."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from wa_vault.wa_schema import (
    ChatSummary,
    ContactRecord,
    ParsedMessage,
    ParsedReaction,
    jid_to_phone,
)

SCHEMA_VERSION = "1"
BLOB_CHUNK_SIZE = 262_144

MIME_BY_EXTENSION: dict[str, str] = {
    ".opus": "audio/ogg; codecs=opus",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".wav": "audio/wav",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".heic": "image/heic",
    ".mp4": "video/mp4",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".3gp": "video/3gpp",
    ".pdf": "application/pdf",
    ".txt": "text/plain; charset=utf-8",
    ".vcf": "text/vcard",
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contacts (
    jid TEXT PRIMARY KEY,
    phone TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS chats (
    jid TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    is_group INTEGER NOT NULL DEFAULT 0,
    last_message_ts INTEGER,
    message_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS media (
    sha256 TEXT PRIMARY KEY,
    mime_type TEXT NOT NULL,
    original_name TEXT,
    original_path TEXT,
    byte_size INTEGER NOT NULL,
    width INTEGER,
    height INTEGER,
    duration_ms INTEGER,
    is_compacted INTEGER NOT NULL DEFAULT 0,
    data BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    wa_key_id TEXT UNIQUE NOT NULL,
    chat_jid TEXT NOT NULL,
    sender_jid TEXT,
    from_me INTEGER NOT NULL DEFAULT 0,
    timestamp_ms INTEGER NOT NULL,
    message_type TEXT NOT NULL,
    body TEXT,
    quoted_wa_key_id TEXT,
    quoted_preview TEXT,
    media_sha256 TEXT,
    media_caption TEXT,
    missing_media_path TEXT,
    raw_meta_json TEXT,
    FOREIGN KEY (chat_jid) REFERENCES chats(jid),
    FOREIGN KEY (media_sha256) REFERENCES media(sha256)
);

CREATE INDEX IF NOT EXISTS idx_messages_chat_ts
    ON messages(chat_jid, timestamp_ms, id);

CREATE INDEX IF NOT EXISTS idx_messages_media_sha
    ON messages(media_sha256);

CREATE INDEX IF NOT EXISTS idx_messages_missing
    ON messages(chat_jid)
    WHERE missing_media_path IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_media_original_path
    ON media(original_path, sha256)
    WHERE original_path IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_media_meta
    ON media(byte_size, duration_ms, is_compacted, mime_type);

CREATE INDEX IF NOT EXISTS idx_messages_chat_media
    ON messages(chat_jid, timestamp_ms, id)
    WHERE media_sha256 IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_messages_chat_media_type
    ON messages(chat_jid, message_type, timestamp_ms, id)
    WHERE media_sha256 IS NOT NULL;

CREATE TABLE IF NOT EXISTS reactions (
    message_wa_key_id TEXT NOT NULL,
    sender_jid TEXT NOT NULL,
    emoji TEXT NOT NULL,
    timestamp_ms INTEGER NOT NULL DEFAULT 0,
    UNIQUE(message_wa_key_id, sender_jid)
);

CREATE INDEX IF NOT EXISTS idx_reactions_msg
    ON reactions(message_wa_key_id);

CREATE TABLE IF NOT EXISTS starred_messages (
    message_id INTEGER PRIMARY KEY,
    starred_at TEXT NOT NULL,
    FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE
);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    body,
    media_caption,
    content='messages',
    content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, body, media_caption)
    VALUES (new.id, COALESCE(new.body, ''), COALESCE(new.media_caption, ''));
END;

CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, body, media_caption)
    VALUES ('delete', old.id, COALESCE(old.body, ''), COALESCE(old.media_caption, ''));
END;

CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE OF body, media_caption ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, body, media_caption)
    VALUES ('delete', old.id, COALESCE(old.body, ''), COALESCE(old.media_caption, ''));
    INSERT INTO messages_fts(rowid, body, media_caption)
    VALUES (new.id, COALESCE(new.body, ''), COALESCE(new.media_caption, ''));
END;
"""


@dataclass(frozen=True)
class SyncResult:
    chat_jid: str
    messages_added: int
    messages_skipped: int
    media_added: int
    media_deduplicated: int
    media_reused_existing: int
    media_backfilled: int
    media_missing: int
    reactions_upserted: int
    videos_compacted: int
    bytes_saved: int


@dataclass(frozen=True)
class MediaBlobInfo:
    rowid: int
    sha256: str
    mime_type: str
    original_name: str | None
    byte_size: int


def utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def normalize_mime_type(mime_type: str | None, filename_or_path: str | None = None) -> str:
    ext = Path(filename_or_path).suffix.lower() if filename_or_path else ""
    if ext == ".opus":
        return "audio/ogg; codecs=opus"
    if ext == ".webp":
        return "image/webp"

    if mime_type:
        lowered = mime_type.strip().lower()
        if lowered in ("audio/opus", "audio/ogg; codecs=opus"):
            return "audio/ogg; codecs=opus"
        if lowered and lowered != "application/octet-stream":
            return mime_type.strip()

    if ext in MIME_BY_EXTENSION:
        return MIME_BY_EXTENSION[ext]
    if filename_or_path:
        guessed, _ = mimetypes.guess_type(filename_or_path)
        if guessed:
            return guessed
    return "application/octet-stream"


def hash_file_sha256(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as fp:
        while chunk := fp.read(BLOB_CHUNK_SIZE):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def open_rw(archive_path: Path) -> sqlite3.Connection:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(archive_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 30000;")
    conn.execute("PRAGMA cache_size = -65536;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    return conn


def open_ro(archive_path: Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    if not archive_path.is_file():
        raise FileNotFoundError(f"Archive not found: {archive_path}")
    conn = sqlite3.connect(
        f"{archive_path.resolve().as_uri()}?mode=ro",
        uri=True,
        timeout=30.0,
        check_same_thread=check_same_thread,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000;")
    conn.execute("PRAGMA cache_size = -32768;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    return conn


def finalize_single_file(conn: sqlite3.Connection) -> None:
    """Flush WAL frames and revert to DELETE journal mode so no -wal/-shm sidecars remain."""
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    conn.execute("PRAGMA journal_mode = DELETE;")


def init_archive(archive_path: Path, source_type: str = "crypt15") -> None:
    is_new = not archive_path.is_file() or archive_path.stat().st_size == 0
    conn = open_rw(archive_path)
    try:
        if is_new:
            # Larger page size lowers B-tree overflow overhead on media-heavy archives.
            conn.execute("PRAGMA page_size = 16384;")
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.executescript(SCHEMA_SQL)
        now = utc_now_iso()
        defaults = {
            "schema_version": SCHEMA_VERSION,
            "created_at": now,
            "last_synced_at": now,
            "source_type": source_type,
            "compacted": "0",
        }
        for key, value in defaults.items():
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)",
                (key, value),
            )
        finalize_single_file(conn)
    finally:
        conn.close()


def store_media_blob(
    conn: sqlite3.Connection,
    file_path: Path,
    *,
    mime_type: str | None,
    original_name: str | None,
    original_path: str | None,
    width: int | None = None,
    height: int | None = None,
    duration_ms: int | None = None,
    is_compacted: bool = False,
    precomputed_hash: tuple[str, int] | None = None,
) -> tuple[str, bool]:
    """Insert a media file into the media table via streaming blobopen.

    Returns (sha256, inserted_new). If the SHA-256 already exists, skips writing
    the blob so duplicate media is stored once.
    """
    sha256, byte_size = precomputed_hash or hash_file_sha256(file_path)
    existing = conn.execute("SELECT 1 FROM media WHERE sha256 = ?", (sha256,)).fetchone()
    if existing is not None:
        return sha256, False

    resolved_mime = normalize_mime_type(mime_type, original_name or original_path or file_path.name)
    resolved_name = original_name or (Path(original_path).name if original_path else file_path.name)

    cur = conn.execute(
        """
        INSERT INTO media (
            sha256, mime_type, original_name, original_path,
            byte_size, width, height, duration_ms, is_compacted, data
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, zeroblob(?))
        """,
        (
            sha256,
            resolved_mime,
            resolved_name,
            original_path,
            byte_size,
            width,
            height,
            duration_ms,
            1 if is_compacted else 0,
            byte_size,
        ),
    )
    rowid = cur.lastrowid
    if byte_size > 0 and rowid is not None:
        with (
            conn.blobopen("media", "data", rowid, readonly=False) as blob,
            file_path.open("rb") as src,
        ):
            while chunk := src.read(BLOB_CHUNK_SIZE):
                blob.write(chunk)
    return sha256, True


def sync_chat_into_archive(
    archive_path: Path,
    summary: ChatSummary,
    messages: list[ParsedMessage],
    reactions: list[ParsedReaction],
    contacts: list[ContactRecord],
    *,
    media_resolver: Callable[[list[str]], tuple[dict[str, Path], list[str]]],
    video_compactor: Callable[[Path, str | None], tuple[Path, bool, int]] | None = None,
    source_type: str = "crypt15",
    media_batch_size: int = 100,
    cleanup_pulled: bool = False,
    on_log: Callable[[str], None] | None = None,
    on_batch_committed: Callable[[int, int], None] | None = None,
) -> SyncResult:
    """Incrementally sync a parsed WhatsApp chat into a single-file .waarchive container.

    Messages and reactions are committed first, followed by resumable batches of media
    commits so interrupted multi-gigabyte pulls never lose already-archived files.
    """
    init_archive(archive_path, source_type=source_type)

    conn = open_rw(archive_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = FULL;")

        existing_msgs: dict[str, tuple[str | None, str | None]] = {
            row["wa_key_id"]: (row["media_sha256"], row["missing_media_path"])
            for row in conn.execute(
                "SELECT wa_key_id, media_sha256, missing_media_path FROM messages WHERE chat_jid = ?",
                (summary.jid,),
            ).fetchall()
        }
        resolved_path_to_sha: dict[str, str] = {
            row["original_path"]: row["sha256"]
            for row in conn.execute(
                "SELECT original_path, sha256 FROM media WHERE original_path IS NOT NULL"
            ).fetchall()
        }

        # Upsert contacts in bulk without overwriting user-customized display names.
        if contacts:
            conn.executemany(
                """
                INSERT INTO contacts(jid, phone, display_name)
                VALUES (?, ?, ?)
                ON CONFLICT(jid) DO UPDATE SET
                    phone = CASE WHEN contacts.phone = '' THEN excluded.phone ELSE contacts.phone END,
                    display_name = CASE
                        WHEN contacts.display_name = '' THEN excluded.display_name
                        ELSE contacts.display_name
                    END
                """,
                [(c.jid, c.phone, c.display_name) for c in contacts],
            )

        existing_chat = conn.execute(
            "SELECT title FROM chats WHERE jid = ?", (summary.jid,)
        ).fetchone()
        chat_title = existing_chat["title"] if existing_chat else summary.title
        conn.execute(
            """
            INSERT INTO chats(jid, title, is_group, last_message_ts, message_count)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(jid) DO UPDATE SET
                is_group = excluded.is_group
            """,
            (summary.jid, chat_title, 1 if summary.is_group else 0, summary.last_ts_ms, 0),
        )

        media_added = 0
        media_deduplicated = 0
        media_reused_existing = 0
        media_backfilled = 0
        media_missing = 0
        messages_added = 0
        messages_skipped = 0
        videos_compacted = 0
        bytes_saved = 0
        compacted_any = False

        # Phase 1: Bulk-insert all new messages & reactions immediately so text history is safe right away.
        pending_by_rel: dict[str, list[tuple[ParsedMessage, bool]]] = {}
        needed_rel_paths: list[str] = []
        new_message_rows: list[tuple[Any, ...]] = []
        backfill_rows: list[tuple[str, str]] = []

        for msg in messages:
            prev = existing_msgs.get(msg.wa_key_id)
            media_sha: str | None = None

            if msg.media_rel_path:
                if prev is not None and prev[0] is not None:
                    media_sha = prev[0]
                elif msg.media_rel_path in resolved_path_to_sha:
                    media_sha = resolved_path_to_sha[msg.media_rel_path]
                    if prev is None or prev[0] is None:
                        media_reused_existing += 1
                else:
                    if msg.media_rel_path not in pending_by_rel:
                        pending_by_rel[msg.media_rel_path] = []
                        needed_rel_paths.append(msg.media_rel_path)
                    pending_by_rel[msg.media_rel_path].append((msg, prev is not None))

            if prev is not None:
                if prev[0] is None and media_sha is not None:
                    backfill_rows.append((media_sha, msg.wa_key_id))
                    media_backfilled += 1
                messages_skipped += 1
                continue

            raw_meta_json = (
                json.dumps(msg.raw_meta, separators=(",", ":")) if msg.raw_meta else None
            )
            new_message_rows.append(
                (
                    msg.wa_key_id,
                    msg.chat_jid,
                    msg.sender_jid,
                    1 if msg.from_me else 0,
                    msg.timestamp_ms,
                    msg.message_type,
                    msg.body,
                    msg.quoted_wa_key_id,
                    msg.quoted_preview,
                    media_sha,
                    msg.media_caption,
                    msg.media_rel_path if (msg.media_rel_path and media_sha is None) else None,
                    raw_meta_json,
                )
            )
            messages_added += 1

        if backfill_rows:
            conn.executemany(
                "UPDATE messages SET media_sha256 = ?, missing_media_path = NULL WHERE wa_key_id = ?",
                backfill_rows,
            )
        if new_message_rows:
            conn.executemany(
                """
                INSERT OR IGNORE INTO messages (
                    wa_key_id, chat_jid, sender_jid, from_me, timestamp_ms,
                    message_type, body, quoted_wa_key_id, quoted_preview,
                    media_sha256, media_caption, missing_media_path, raw_meta_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                new_message_rows,
            )

        reactions_upserted = len(reactions)
        if reactions:
            conn.executemany(
                """
                INSERT INTO reactions(message_wa_key_id, sender_jid, emoji, timestamp_ms)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(message_wa_key_id, sender_jid) DO UPDATE SET
                    emoji = excluded.emoji,
                    timestamp_ms = excluded.timestamp_ms
                """,
                [(r.message_wa_key_id, r.sender_jid, r.emoji, r.timestamp_ms) for r in reactions],
            )

        stats = conn.execute(
            "SELECT COUNT(*) AS cnt, MAX(timestamp_ms) AS max_ts FROM messages WHERE chat_jid = ?",
            (summary.jid,),
        ).fetchone()
        conn.execute(
            "UPDATE chats SET message_count = ?, last_message_ts = ? WHERE jid = ?",
            (int(stats["cnt"]), stats["max_ts"], summary.jid),
        )
        conn.commit()

        if on_log is not None:
            on_log(
                f"Chat {summary.title}: {len(messages):,} messages saved "
                f"(+{messages_added:,} new), {len(needed_rel_paths):,} media files to fetch."
            )

        # Phase 2: Pull & commit media in resumable pipelined batches.
        # Prefetch batch N+1 over USB while hashing (multi-core) and writing batch N to SQLite.
        step_size = max(1, media_batch_size)
        total_needed = len(needed_rel_paths)
        processed_rels = 0
        batches = [
            needed_rel_paths[offset : offset + step_size]
            for offset in range(0, total_needed, step_size)
        ]

        hash_workers = min(8, os.cpu_count() or 4)
        with (
            ThreadPoolExecutor(max_workers=1) as prefetch_pool,
            ThreadPoolExecutor(max_workers=hash_workers) as hash_pool,
        ):
            next_future = prefetch_pool.submit(media_resolver, batches[0]) if batches else None
            for b_idx, batch_rels in enumerate(batches):
                assert next_future is not None
                pulled_files, missing_paths = next_future.result()
                if b_idx + 1 < len(batches):
                    next_future = prefetch_pool.submit(media_resolver, batches[b_idx + 1])
                missing_set = set(missing_paths)

                # Optionally compact videos, then compute SHA-256 across CPU cores in parallel.
                prepared: dict[str, tuple[Path, Path, bool]] = {}
                for rel in batch_rels:
                    if rel not in pulled_files:
                        continue
                    local_file = pulled_files[rel]
                    primary_msg = pending_by_rel[rel][0][0]
                    file_to_store = local_file
                    is_compacted = False
                    if video_compactor is not None and primary_msg.message_type == "video":
                        compacted_path, did_compact, saved = video_compactor(
                            local_file, primary_msg.media_mime_type
                        )
                        if did_compact:
                            file_to_store = compacted_path
                            is_compacted = True
                            compacted_any = True
                            videos_compacted += 1
                            bytes_saved += saved
                    prepared[rel] = (local_file, file_to_store, is_compacted)

                hash_futures = {
                    rel: hash_pool.submit(hash_file_sha256, pair[1])
                    for rel, pair in prepared.items()
                }
                hashes = {rel: fut.result() for rel, fut in hash_futures.items()}

                link_updates: list[tuple[str, str, str]] = []
                missing_updates: list[tuple[str, str, str]] = []
                to_unlink: list[Path] = []

                for rel in batch_rels:
                    refs = pending_by_rel[rel]
                    primary_msg = refs[0][0]
                    if rel in prepared:
                        local_file, file_to_store, is_compacted = prepared[rel]
                        sha, inserted = store_media_blob(
                            conn,
                            file_to_store,
                            mime_type=primary_msg.media_mime_type,
                            original_name=primary_msg.media_name,
                            original_path=rel,
                            width=primary_msg.media_width,
                            height=primary_msg.media_height,
                            duration_ms=primary_msg.media_duration_ms,
                            is_compacted=is_compacted,
                            precomputed_hash=hashes[rel],
                        )
                        resolved_path_to_sha[rel] = sha
                        if inserted:
                            media_added += 1
                        else:
                            media_deduplicated += 1

                        for ref_msg, was_existing in refs:
                            link_updates.append((sha, ref_msg.wa_key_id, summary.jid))
                            if was_existing:
                                media_backfilled += 1

                        if cleanup_pulled:
                            to_unlink.append(local_file)
                        if file_to_store != local_file:
                            to_unlink.append(file_to_store)
                    else:
                        for ref_msg, was_existing in refs:
                            missing_updates.append((rel, ref_msg.wa_key_id, summary.jid))
                            if rel in missing_set or not was_existing:
                                media_missing += 1

                if link_updates:
                    conn.executemany(
                        "UPDATE messages SET media_sha256 = ?, missing_media_path = NULL WHERE wa_key_id = ? AND chat_jid = ?",
                        link_updates,
                    )
                if missing_updates:
                    conn.executemany(
                        "UPDATE messages SET missing_media_path = ? WHERE wa_key_id = ? AND chat_jid = ? AND media_sha256 IS NULL",
                        missing_updates,
                    )
                conn.commit()
                for stale_file in to_unlink:
                    stale_file.unlink(missing_ok=True)
                processed_rels += len(batch_rels)
                if on_batch_committed is not None:
                    on_batch_committed(processed_rels, total_needed)

        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('last_synced_at', ?)",
            (utc_now_iso(),),
        )
        if compacted_any:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('compacted', '1')")

        finalize_single_file(conn)

        return SyncResult(
            chat_jid=summary.jid,
            messages_added=messages_added,
            messages_skipped=messages_skipped,
            media_added=media_added,
            media_deduplicated=media_deduplicated,
            media_reused_existing=media_reused_existing,
            media_backfilled=media_backfilled,
            media_missing=media_missing,
            reactions_upserted=reactions_upserted,
            videos_compacted=videos_compacted,
            bytes_saved=bytes_saved,
        )
    finally:
        conn.close()


def get_archive_info(archive_path: Path) -> dict[str, Any]:
    conn = open_ro(archive_path)
    try:
        meta = {
            row["key"]: row["value"]
            for row in conn.execute("SELECT key, value FROM meta").fetchall()
        }
        chats = [
            dict(row)
            for row in conn.execute(
                """
                SELECT
                    c.jid, c.title, c.is_group, c.last_message_ts, c.message_count,
                    (SELECT COUNT(*) FROM messages m WHERE m.chat_jid = c.jid AND m.media_sha256 IS NOT NULL) AS media_count,
                    (SELECT COUNT(*) FROM messages m WHERE m.chat_jid = c.jid AND m.missing_media_path IS NOT NULL) AS missing_media_count
                FROM chats c
                ORDER BY COALESCE(c.last_message_ts, 0) DESC, c.title ASC
                """
            ).fetchall()
        ]
        contacts = [
            dict(row)
            for row in conn.execute(
                "SELECT jid, phone, display_name FROM contacts ORDER BY display_name ASC, jid ASC"
            ).fetchall()
        ]
        media_stats = conn.execute(
            "SELECT COUNT(*) AS unique_blobs, COALESCE(SUM(byte_size), 0) AS total_bytes FROM media"
        ).fetchone()
        return {
            "path": str(archive_path),
            "filename": archive_path.name,
            "file_size": archive_path.stat().st_size,
            "meta": meta,
            "chats": chats,
            "contacts": contacts,
            "unique_media_blobs": int(media_stats["unique_blobs"]),
            "media_total_bytes": int(media_stats["total_bytes"]),
        }
    finally:
        conn.close()


def update_contact_alias(archive_path: Path, jid: str, display_name: str) -> dict[str, str]:
    cleaned = display_name.strip()
    if not cleaned:
        raise ValueError("Display name cannot be empty.")

    conn = open_rw(archive_path)
    try:
        phone = jid_to_phone(jid)
        conn.execute(
            """
            INSERT INTO contacts(jid, phone, display_name)
            VALUES (?, ?, ?)
            ON CONFLICT(jid) DO UPDATE SET display_name = excluded.display_name
            """,
            (jid, phone, cleaned),
        )
        # Keep 1:1 chat title aligned with the contact alias.
        conn.execute(
            "UPDATE chats SET title = ? WHERE jid = ? AND is_group = 0",
            (cleaned, jid),
        )
        conn.commit()
        row = conn.execute(
            "SELECT jid, phone, display_name FROM contacts WHERE jid = ?", (jid,)
        ).fetchone()
        return dict(row)
    finally:
        conn.close()


def _has_starred_table(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'starred_messages'"
    ).fetchone()
    return row is not None


def _attach_reactions(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> None:
    key_ids = [r["wa_key_id"] for r in rows]
    if not key_ids:
        return
    placeholders = ",".join("?" for _ in key_ids)
    react_rows = conn.execute(
        f"""
        SELECT message_wa_key_id, sender_jid, emoji, timestamp_ms
        FROM reactions
        WHERE message_wa_key_id IN ({placeholders})
        ORDER BY timestamp_ms ASC
        """,
        key_ids,
    ).fetchall()
    by_msg: dict[str, list[dict[str, Any]]] = {}
    for rr in react_rows:
        by_msg.setdefault(rr["message_wa_key_id"], []).append(
            {
                "sender_jid": rr["sender_jid"],
                "emoji": rr["emoji"],
                "timestamp_ms": rr["timestamp_ms"],
            }
        )

    starred_ids: set[int] = set()
    if _has_starred_table(conn):
        msg_ids = [int(r["id"]) for r in rows]
        id_placeholders = ",".join("?" for _ in msg_ids)
        starred_ids = {
            int(sr["message_id"])
            for sr in conn.execute(
                f"SELECT message_id FROM starred_messages WHERE message_id IN ({id_placeholders})",
                msg_ids,
            ).fetchall()
        }

    for row in rows:
        row["reactions"] = by_msg.get(row["wa_key_id"], [])
        row["is_starred"] = int(row["id"]) in starred_ids


def set_message_starred(archive_path: Path, message_id: int, starred: bool) -> dict[str, Any]:
    """Star or unstar a message inside a .waarchive container."""
    conn = open_rw(archive_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS starred_messages (
                message_id INTEGER PRIMARY KEY,
                starred_at TEXT NOT NULL,
                FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE
            )
            """
        )
        exists = conn.execute("SELECT 1 FROM messages WHERE id = ?", (message_id,)).fetchone()
        if exists is None:
            raise ValueError(f"Message {message_id} not found.")
        if starred:
            conn.execute(
                "INSERT OR REPLACE INTO starred_messages(message_id, starred_at) VALUES (?, ?)",
                (message_id, utc_now_iso()),
            )
        else:
            conn.execute("DELETE FROM starred_messages WHERE message_id = ?", (message_id,))
        conn.commit()
        return {"message_id": message_id, "is_starred": starred}
    finally:
        conn.close()


def list_starred_messages(
    archive_path: Path,
    *,
    chat_jid: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """List starred messages for a chat (or entire archive)."""
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    conn = open_ro(archive_path)
    try:
        if not _has_starred_table(conn):
            return {"total": 0, "items": []}
        where = "WHERE m.chat_jid = ?" if chat_jid else ""
        params: list[Any] = [chat_jid] if chat_jid else []
        total = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt
            FROM starred_messages sm
            JOIN messages m ON m.id = sm.message_id
            {where}
            """,
            params,
        ).fetchone()["cnt"]
        rows = conn.execute(
            f"""
            SELECT
                m.id, m.wa_key_id, m.chat_jid, m.sender_jid, m.from_me,
                m.timestamp_ms, m.message_type, m.body, m.media_caption,
                m.media_sha256, md.mime_type AS media_mime_type,
                md.original_name AS media_original_name,
                sm.starred_at
            FROM starred_messages sm
            JOIN messages m ON m.id = sm.message_id
            LEFT JOIN media md ON md.sha256 = m.media_sha256
            {where}
            ORDER BY m.timestamp_ms DESC, m.id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()
        return {"total": int(total), "items": [dict(r) for r in rows]}
    finally:
        conn.close()


_MESSAGE_SELECT = """
SELECT
    m.id,
    m.wa_key_id,
    m.chat_jid,
    m.sender_jid,
    m.from_me,
    m.timestamp_ms,
    m.message_type,
    m.body,
    m.quoted_wa_key_id,
    COALESCE(m.quoted_preview, qm.body, qm.media_caption) AS quoted_preview,
    qm.id AS quoted_message_id,
    qm.sender_jid AS quoted_sender_jid,
    qm.from_me AS quoted_from_me,
    qm.message_type AS quoted_message_type,
    qm.media_sha256 AS quoted_media_sha256,
    m.media_sha256,
    m.media_caption,
    m.missing_media_path,
    m.raw_meta_json,
    md.mime_type AS media_mime_type,
    md.original_name AS media_original_name,
    md.byte_size AS media_byte_size,
    md.width AS media_width,
    md.height AS media_height,
    md.duration_ms AS media_duration_ms,
    md.is_compacted AS media_is_compacted
FROM messages m
LEFT JOIN media md ON md.sha256 = m.media_sha256
LEFT JOIN messages qm ON qm.wa_key_id = m.quoted_wa_key_id
"""


def get_messages(
    archive_path: Path,
    chat_jid: str,
    *,
    limit: int = 100,
    before_ts: int | None = None,
    before_id: int | None = None,
    after_ts: int | None = None,
    after_id: int | None = None,
    around_id: int | None = None,
    jump_ts: int | None = None,
    oldest: bool = False,
) -> dict[str, Any]:
    """Cursor-paginated timeline query. Never selects media.data."""
    limit = max(1, min(limit, 500))
    conn = open_ro(archive_path)
    try:
        if oldest:
            rows = conn.execute(
                f"""
                {_MESSAGE_SELECT}
                WHERE m.chat_jid = ?
                ORDER BY m.timestamp_ms ASC, m.id ASC
                LIMIT ?
                """,
                (chat_jid, limit + 1),
            ).fetchall()
            has_newer = len(rows) > limit
            items = [dict(r) for r in rows[:limit]]
            _attach_reactions(conn, items)
            return {"messages": items, "has_older": False, "has_newer": has_newer}

        if around_id is not None:
            anchor = conn.execute(
                "SELECT id, timestamp_ms FROM messages WHERE chat_jid = ? AND id = ?",
                (chat_jid, around_id),
            ).fetchone()
            if anchor is None:
                return {"messages": [], "has_older": False, "has_newer": False}
            half = max(1, limit // 2)
            older = conn.execute(
                f"""
                {_MESSAGE_SELECT}
                WHERE m.chat_jid = ?
                  AND (m.timestamp_ms, m.id) <= (?, ?)
                ORDER BY m.timestamp_ms DESC, m.id DESC
                LIMIT ?
                """,
                (chat_jid, anchor["timestamp_ms"], anchor["id"], half + 1),
            ).fetchall()
            newer = conn.execute(
                f"""
                {_MESSAGE_SELECT}
                WHERE m.chat_jid = ?
                  AND (m.timestamp_ms, m.id) > (?, ?)
                ORDER BY m.timestamp_ms ASC, m.id ASC
                LIMIT ?
                """,
                (chat_jid, anchor["timestamp_ms"], anchor["id"], half + 1),
            ).fetchall()
            has_older = len(older) > half
            has_newer = len(newer) > half
            combined = [dict(r) for r in reversed(older[:half])] + [dict(r) for r in newer[:half]]
            _attach_reactions(conn, combined)
            return {"messages": combined, "has_older": has_older, "has_newer": has_newer}

        if jump_ts is not None:
            first_at_date = conn.execute(
                """
                SELECT id FROM messages
                WHERE chat_jid = ? AND timestamp_ms >= ?
                ORDER BY timestamp_ms ASC, id ASC
                LIMIT 1
                """,
                (chat_jid, jump_ts),
            ).fetchone()
            if first_at_date is None:
                first_at_date = conn.execute(
                    """
                    SELECT id FROM messages
                    WHERE chat_jid = ?
                    ORDER BY timestamp_ms DESC, id DESC
                    LIMIT 1
                    """,
                    (chat_jid,),
                ).fetchone()
            if first_at_date is None:
                return {"messages": [], "has_older": False, "has_newer": False}
            return get_messages(
                archive_path, chat_jid, limit=limit, around_id=int(first_at_date["id"])
            )

        if after_ts is not None and after_id is not None:
            rows = conn.execute(
                f"""
                {_MESSAGE_SELECT}
                WHERE m.chat_jid = ?
                  AND (m.timestamp_ms, m.id) > (?, ?)
                ORDER BY m.timestamp_ms ASC, m.id ASC
                LIMIT ?
                """,
                (chat_jid, after_ts, after_id, limit + 1),
            ).fetchall()
            has_newer = len(rows) > limit
            items = [dict(r) for r in rows[:limit]]
            _attach_reactions(conn, items)
            return {"messages": items, "has_older": True, "has_newer": has_newer}

        if before_ts is not None and before_id is not None:
            rows = conn.execute(
                f"""
                {_MESSAGE_SELECT}
                WHERE m.chat_jid = ?
                  AND (m.timestamp_ms, m.id) < (?, ?)
                ORDER BY m.timestamp_ms DESC, m.id DESC
                LIMIT ?
                """,
                (chat_jid, before_ts, before_id, limit + 1),
            ).fetchall()
            has_older = len(rows) > limit
            items = [dict(r) for r in reversed(rows[:limit])]
            _attach_reactions(conn, items)
            return {"messages": items, "has_older": has_older, "has_newer": True}

        # Default: fetch the most recent page of messages.
        rows = conn.execute(
            f"""
            {_MESSAGE_SELECT}
            WHERE m.chat_jid = ?
            ORDER BY m.timestamp_ms DESC, m.id DESC
            LIMIT ?
            """,
            (chat_jid, limit + 1),
        ).fetchall()
        has_older = len(rows) > limit
        items = [dict(r) for r in reversed(rows[:limit])]
        _attach_reactions(conn, items)
        return {"messages": items, "has_older": has_older, "has_newer": False}
    finally:
        conn.close()


_FTS_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def _turkish_i_variants(token: str) -> list[str]:
    """Expand ASCII/Turkish i/ı variants so 'yarin' matches 'yarın' in FTS5 without re-indexing."""
    lowered = token.replace("İ", "i").replace("I", "ı").lower()
    positions = [idx for idx, ch in enumerate(lowered) if ch in ("i", "ı")]
    if not positions or len(positions) > 3:
        variants = {lowered, lowered.replace("ı", "i"), lowered.replace("i", "ı")}
        return sorted(variants)

    results = [lowered]
    for pos in positions:
        expanded: list[str] = []
        for item in results:
            expanded.append(item[:pos] + "i" + item[pos + 1 :])
            expanded.append(item[:pos] + "ı" + item[pos + 1 :])
        results = expanded
    return sorted(set(results))


def _build_fts_query(raw_query: str) -> str:
    tokens = _FTS_TOKEN_RE.findall(raw_query)
    if not tokens:
        return ""
    groups: list[str] = []
    for tok in tokens:
        variants = _turkish_i_variants(tok)
        if len(variants) == 1:
            groups.append(f'"{variants[0]}"*')
        else:
            joined = " OR ".join(f'"{v}"*' for v in variants)
            groups.append(f"({joined})")
    return " AND ".join(groups)


_URL_RE = re.compile(r"https?://[^\s<>\"]+", re.IGNORECASE)


def search_messages(
    archive_path: Path,
    query: str = "",
    *,
    chat_jid: str | None = None,
    sender: str | None = None,
    msg_type: str | None = None,
    date_from_ms: int | None = None,
    date_to_ms: int | None = None,
    starred_only: bool = False,
    sort: str = "desc",
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Search messages via FTS5 (with Turkish i/ı expansion + LIKE substring/emoji fallback)."""
    cleaned_q = query.strip()
    fts_query = _build_fts_query(cleaned_q)
    has_filters = (
        any(v is not None and v != "" for v in (sender, msg_type, date_from_ms, date_to_ms))
        or starred_only
    )
    if not cleaned_q and not has_filters:
        return {"query": query, "total": 0, "results": []}

    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    order_dir = "ASC" if sort.lower() == "asc" else "DESC"

    clauses: list[str] = []
    filter_params: list[Any] = []

    if chat_jid:
        clauses.append("m.chat_jid = ?")
        filter_params.append(chat_jid)
    if sender == "me":
        clauses.append("m.from_me = 1")
    elif sender == "them":
        clauses.append("m.from_me = 0")
    elif sender:
        clauses.append("m.sender_jid = ?")
        filter_params.append(sender)

    if msg_type == "image":
        clauses.append("m.message_type IN ('image', 'sticker', 'gif')")
    elif msg_type == "video":
        clauses.append("m.message_type = 'video'")
    elif msg_type == "audio":
        clauses.append("m.message_type = 'audio'")
    elif msg_type == "document":
        clauses.append("m.message_type = 'document'")
    elif msg_type == "text":
        clauses.append("m.message_type = 'text'")
    elif msg_type == "link":
        clauses.append(
            "(m.body LIKE '%http://%' OR m.body LIKE '%https://%' "
            "OR m.media_caption LIKE '%http://%' OR m.media_caption LIKE '%https://%')"
        )

    if date_from_ms is not None:
        clauses.append("m.timestamp_ms >= ?")
        filter_params.append(date_from_ms)
    if date_to_ms is not None:
        clauses.append("m.timestamp_ms <= ?")
        filter_params.append(date_to_ms)

    conn = open_ro(archive_path)
    try:
        if starred_only:
            if not _has_starred_table(conn):
                return {"query": query, "total": 0, "results": []}
            clauses.append("EXISTS (SELECT 1 FROM starred_messages sm WHERE sm.message_id = m.id)")
        if fts_query:
            where_extra = ("AND " + " AND ".join(clauses)) if clauses else ""
            total_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt
                FROM messages_fts
                JOIN messages m ON m.id = messages_fts.rowid
                WHERE messages_fts MATCH ?
                {where_extra}
                """,
                [fts_query, *filter_params],
            ).fetchone()
            total_fts = int(total_row["cnt"])
            if total_fts > 0:
                rows = conn.execute(
                    f"""
                    SELECT
                        m.id,
                        m.wa_key_id,
                        m.chat_jid,
                        m.sender_jid,
                        m.from_me,
                        m.timestamp_ms,
                        m.message_type,
                        m.body,
                        m.media_caption,
                        snippet(messages_fts, 0, '[', ']', '...', 16) AS body_snippet,
                        snippet(messages_fts, 1, '[', ']', '...', 16) AS caption_snippet
                    FROM messages_fts
                    JOIN messages m ON m.id = messages_fts.rowid
                    WHERE messages_fts MATCH ?
                    {where_extra}
                    ORDER BY m.timestamp_ms {order_dir}, m.id {order_dir}
                    LIMIT ? OFFSET ?
                    """,
                    [fts_query, *filter_params, limit, offset],
                ).fetchall()
                return {
                    "query": query,
                    "total": total_fts,
                    "results": [dict(r) for r in rows],
                }

        # Fallback: filter-only query OR substring/emoji search when FTS5 returned 0 matches.
        like_clauses = list(clauses)
        like_params = list(filter_params)
        if cleaned_q:
            like_pat = f"%{cleaned_q}%"
            like_clauses.append("(m.body LIKE ? OR m.media_caption LIKE ?)")
            like_params.extend([like_pat, like_pat])

        where_sql = " AND ".join(like_clauses) if like_clauses else "1=1"
        total_row = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM messages m WHERE {where_sql}",
            like_params,
        ).fetchone()
        if int(total_row["cnt"]) == 0:
            return {"query": query, "total": 0, "results": []}
        rows = conn.execute(
            f"""
            SELECT
                m.id,
                m.wa_key_id,
                m.chat_jid,
                m.sender_jid,
                m.from_me,
                m.timestamp_ms,
                m.message_type,
                m.body,
                m.media_caption,
                m.body AS body_snippet,
                m.media_caption AS caption_snippet
            FROM messages m
            WHERE {where_sql}
            ORDER BY m.timestamp_ms {order_dir}, m.id {order_dir}
            LIMIT ? OFFSET ?
            """,
            [*like_params, limit, offset],
        ).fetchall()

        return {
            "query": query,
            "total": int(total_row["cnt"]),
            "results": [dict(r) for r in rows],
        }
    finally:
        conn.close()


def get_timeline_months(archive_path: Path, chat_jid: str) -> list[dict[str, Any]]:
    """Return all YYYY-MM months present in a chat with message counts and anchor timestamps."""
    conn = open_ro(archive_path)
    try:
        rows = conn.execute(
            """
            SELECT
                strftime('%Y-%m', timestamp_ms / 1000, 'unixepoch') AS ym,
                COUNT(*) AS count,
                MIN(timestamp_ms) AS first_ts_ms,
                MIN(id) AS first_id
            FROM messages
            WHERE chat_jid = ? AND timestamp_ms > 0
            GROUP BY ym
            ORDER BY ym DESC
            """,
            (chat_jid,),
        ).fetchall()
        return [dict(r) for r in rows if r["ym"]]
    finally:
        conn.close()


def get_timeline_days(archive_path: Path, chat_jid: str, ym: str) -> dict[str, Any]:
    """Return active days with message counts for a YYYY-MM month plus chat min/max dates."""
    if not re.fullmatch(r"\d{4}-\d{2}", ym):
        raise ValueError("Month must be formatted as YYYY-MM.")
    year, month = int(ym[:4]), int(ym[5:7])
    start_dt = datetime(year, month, 1, tzinfo=UTC)
    next_dt = (
        datetime(year + 1, 1, 1, tzinfo=UTC)
        if month == 12
        else datetime(year, month + 1, 1, tzinfo=UTC)
    )
    start_ms = int(start_dt.timestamp() * 1000)
    end_ms = int(next_dt.timestamp() * 1000)

    conn = open_ro(archive_path)
    try:
        bounds = conn.execute(
            """
            SELECT MIN(timestamp_ms) AS min_ts, MAX(timestamp_ms) AS max_ts
            FROM messages
            WHERE chat_jid = ? AND timestamp_ms > 0
            """,
            (chat_jid,),
        ).fetchone()
        rows = conn.execute(
            """
            SELECT
                strftime('%Y-%m-%d', timestamp_ms / 1000, 'unixepoch') AS day,
                COUNT(*) AS count,
                MIN(timestamp_ms) AS first_ts_ms
            FROM messages
            WHERE chat_jid = ? AND timestamp_ms >= ? AND timestamp_ms < ?
            GROUP BY day
            ORDER BY day ASC
            """,
            (chat_jid, start_ms, end_ms),
        ).fetchall()
        min_ts = bounds["min_ts"]
        max_ts = bounds["max_ts"]
        return {
            "ym": ym,
            "min_date": datetime.fromtimestamp(min_ts / 1000, tz=UTC).strftime("%Y-%m-%d")
            if min_ts
            else None,
            "max_date": datetime.fromtimestamp(max_ts / 1000, tz=UTC).strftime("%Y-%m-%d")
            if max_ts
            else None,
            "days": {
                r["day"]: {"count": int(r["count"]), "first_ts_ms": int(r["first_ts_ms"])}
                for r in rows
                if r["day"]
            },
        }
    finally:
        conn.close()


def list_links(
    archive_path: Path,
    *,
    chat_jid: str | None = None,
    limit: int = 120,
    offset: int = 0,
) -> dict[str, Any]:
    """Return messages containing http(s) URLs for the Media/Docs/Links drawer."""
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    clauses = [
        "(m.body LIKE '%http://%' OR m.body LIKE '%https://%' "
        "OR m.media_caption LIKE '%http://%' OR m.media_caption LIKE '%https://%')"
    ]
    params: list[Any] = []
    if chat_jid:
        clauses.append("m.chat_jid = ?")
        params.append(chat_jid)
    where_sql = " AND ".join(clauses)

    conn = open_ro(archive_path)
    try:
        total = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM messages m WHERE {where_sql}",
            params,
        ).fetchone()["cnt"]
        rows = conn.execute(
            f"""
            SELECT m.id AS message_id, m.chat_jid, m.sender_jid, m.from_me,
                   m.timestamp_ms, m.body, m.media_caption
            FROM messages m
            WHERE {where_sql}
            ORDER BY m.timestamp_ms DESC, m.id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            text = row["body"] or row["media_caption"] or ""
            urls = _URL_RE.findall(text)
            if not urls:
                continue
            items.append(
                {
                    "message_id": row["message_id"],
                    "chat_jid": row["chat_jid"],
                    "sender_jid": row["sender_jid"],
                    "from_me": bool(row["from_me"]),
                    "timestamp_ms": row["timestamp_ms"],
                    "url": urls[0],
                    "text": text[:240],
                }
            )
        return {"total": int(total), "items": items}
    finally:
        conn.close()


def get_chat_stats(archive_path: Path, chat_jid: str) -> dict[str, Any]:
    """Return compact breakdown statistics for a single chat in an archive."""
    conn = open_ro(archive_path)
    try:
        counts = conn.execute(
            """
            SELECT
                COUNT(*) AS total_messages,
                SUM(CASE WHEN from_me = 1 THEN 1 ELSE 0 END) AS sent_messages,
                SUM(CASE WHEN from_me = 0 THEN 1 ELSE 0 END) AS received_messages,
                MIN(timestamp_ms) AS first_ts_ms,
                MAX(timestamp_ms) AS last_ts_ms,
                COUNT(DISTINCT CASE WHEN timestamp_ms > 0
                    THEN strftime('%Y-%m-%d', timestamp_ms / 1000, 'unixepoch') END) AS active_days,
                SUM(CASE WHEN media_sha256 IS NOT NULL THEN 1 ELSE 0 END) AS media_refs,
                SUM(CASE WHEN missing_media_path IS NOT NULL THEN 1 ELSE 0 END) AS missing_media
            FROM messages
            WHERE chat_jid = ?
            """,
            (chat_jid,),
        ).fetchone()

        by_type = [
            dict(r)
            for r in conn.execute(
                """
                SELECT
                    m.message_type,
                    COUNT(*) AS count,
                    COALESCE(SUM(md.byte_size), 0) AS ref_bytes,
                    COALESCE(SUM(md.duration_ms), 0) AS total_duration_ms
                FROM messages m
                LEFT JOIN media md ON md.sha256 = m.media_sha256
                WHERE m.chat_jid = ?
                GROUP BY m.message_type
                ORDER BY ref_bytes DESC, count DESC
                """,
                (chat_jid,),
            ).fetchall()
        ]
        type_map = {r["message_type"]: r for r in by_type}

        busiest_row = conn.execute(
            """
            SELECT
                strftime('%Y-%m-%d', timestamp_ms / 1000, 'unixepoch') AS day,
                COUNT(*) AS count,
                MIN(timestamp_ms) AS first_ts_ms
            FROM messages
            WHERE chat_jid = ? AND timestamp_ms > 0
            GROUP BY day
            ORDER BY count DESC, day DESC
            LIMIT 1
            """,
            (chat_jid,),
        ).fetchone()
        busiest_day = (
            {
                "day": busiest_row["day"],
                "count": int(busiest_row["count"]),
                "first_ts_ms": int(busiest_row["first_ts_ms"]),
            }
            if busiest_row and busiest_row["day"]
            else None
        )

        starred_count = 0
        if _has_starred_table(conn):
            starred_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM starred_messages sm
                    JOIN messages m ON m.id = sm.message_id
                    WHERE m.chat_jid = ?
                    """,
                    (chat_jid,),
                ).fetchone()["cnt"]
                or 0
            )

        dedup = conn.execute(
            """
            SELECT
                COUNT(DISTINCT m.media_sha256) AS unique_blobs,
                COALESCE(SUM(md.byte_size), 0) AS logical_bytes
            FROM messages m
            JOIN media md ON md.sha256 = m.media_sha256
            WHERE m.chat_jid = ?
            """,
            (chat_jid,),
        ).fetchone()
        stored = conn.execute(
            """
            SELECT COALESCE(SUM(byte_size), 0) AS stored_bytes
            FROM media
            WHERE sha256 IN (
                SELECT DISTINCT media_sha256 FROM messages
                WHERE chat_jid = ? AND media_sha256 IS NOT NULL
            )
            """,
            (chat_jid,),
        ).fetchone()
        logical_bytes = int(dedup["logical_bytes"] or 0)
        stored_bytes = int(stored["stored_bytes"] or 0)
        total_msgs = int(counts["total_messages"] or 0)
        active_days = int(counts["active_days"] or 0)
        first_ts = counts["first_ts_ms"]
        last_ts = counts["last_ts_ms"]
        span_days = (
            max(1, int((last_ts - first_ts) // 86_400_000) + 1)
            if first_ts and last_ts and last_ts >= first_ts
            else active_days
        )
        avg_per_day = round(total_msgs / active_days, 1) if active_days > 0 else 0.0
        photo_count = int(type_map.get("image", {}).get("count", 0))
        video_count = int(type_map.get("video", {}).get("count", 0)) + int(
            type_map.get("gif", {}).get("count", 0)
        )
        audio_count = int(type_map.get("audio", {}).get("count", 0))
        total_audio_ms = int(type_map.get("audio", {}).get("total_duration_ms", 0))
        sticker_count = int(type_map.get("sticker", {}).get("count", 0))
        doc_count = int(type_map.get("document", {}).get("count", 0))

        return {
            "chat_jid": chat_jid,
            "total_messages": total_msgs,
            "sent_messages": int(counts["sent_messages"] or 0),
            "received_messages": int(counts["received_messages"] or 0),
            "first_ts_ms": first_ts,
            "last_ts_ms": last_ts,
            "active_days": active_days,
            "span_days": span_days,
            "avg_per_active_day": avg_per_day,
            "photo_count": photo_count,
            "video_count": video_count,
            "audio_count": audio_count,
            "total_audio_ms": total_audio_ms,
            "sticker_count": sticker_count,
            "doc_count": doc_count,
            "starred_count": starred_count,
            "busiest_day": busiest_day,
            "media_refs": int(counts["media_refs"] or 0),
            "unique_media_blobs": int(dedup["unique_blobs"] or 0),
            "missing_media": int(counts["missing_media"] or 0),
            "stored_media_bytes": stored_bytes,
            "dedup_bytes_saved": max(0, logical_bytes - stored_bytes),
            "by_type": by_type,
        }
    finally:
        conn.close()


def list_media(
    archive_path: Path,
    *,
    chat_jid: str | None = None,
    kind: str | None = None,
    limit: int = 120,
    offset: int = 0,
) -> dict[str, Any]:
    """List media items referenced by messages without selecting blob bytes."""
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    clauses = ["m.media_sha256 IS NOT NULL"]
    params: list[Any] = []
    if chat_jid:
        clauses.append("m.chat_jid = ?")
        params.append(chat_jid)
    if kind == "image":
        clauses.append("m.message_type IN ('image', 'sticker', 'gif')")
    elif kind == "visual":
        clauses.append("m.message_type IN ('image', 'video', 'gif')")
    elif kind == "video":
        clauses.append("m.message_type = 'video'")
    elif kind == "audio":
        clauses.append("m.message_type = 'audio'")
    elif kind == "document":
        clauses.append("m.message_type = 'document'")

    where_sql = " AND ".join(clauses)
    conn = open_ro(archive_path)
    try:
        total = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM messages m WHERE {where_sql}",
            params,
        ).fetchone()["cnt"]
        rows = conn.execute(
            f"""
            SELECT
                m.id AS message_id,
                m.chat_jid,
                m.timestamp_ms,
                m.message_type,
                m.media_caption,
                md.sha256,
                md.mime_type,
                md.original_name,
                md.byte_size,
                md.width,
                md.height,
                md.duration_ms,
                md.is_compacted
            FROM messages m
            JOIN media md ON md.sha256 = m.media_sha256
            WHERE {where_sql}
            ORDER BY m.timestamp_ms DESC, m.id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()
        return {"total": int(total), "items": [dict(r) for r in rows]}
    finally:
        conn.close()


def get_missing_media(archive_path: Path, *, chat_jid: str | None = None) -> list[dict[str, Any]]:
    conn = open_ro(archive_path)
    try:
        where = "WHERE m.missing_media_path IS NOT NULL"
        params: list[Any] = []
        if chat_jid:
            where += " AND m.chat_jid = ?"
            params.append(chat_jid)
        rows = conn.execute(
            f"""
            SELECT
                m.id,
                m.wa_key_id,
                m.chat_jid,
                c.title AS chat_title,
                m.timestamp_ms,
                m.message_type,
                m.media_caption,
                m.missing_media_path
            FROM messages m
            LEFT JOIN chats c ON c.jid = m.chat_jid
            {where}
            ORDER BY m.timestamp_ms DESC, m.id DESC
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_media_blob_info(archive_path: Path, sha256: str) -> MediaBlobInfo | None:
    conn = open_ro(archive_path)
    try:
        row = conn.execute(
            """
            SELECT rowid, sha256, mime_type, original_name, byte_size
            FROM media
            WHERE sha256 = ?
            """,
            (sha256,),
        ).fetchone()
        if row is None:
            return None
        return MediaBlobInfo(
            rowid=int(row["rowid"]),
            sha256=row["sha256"],
            mime_type=normalize_mime_type(row["mime_type"], row["original_name"]),
            original_name=row["original_name"],
            byte_size=int(row["byte_size"]),
        )
    finally:
        conn.close()


def iter_media_range_by_sha(
    archive_path: Path,
    sha256: str,
    start: int,
    end: int,
    chunk_size: int = BLOB_CHUNK_SIZE,
) -> Iterator[bytes]:
    """Resolve rowid and stream [start, end] on the same connection (immune to VACUUM shifts)."""
    remaining = (end - start) + 1
    if remaining <= 0:
        return

    conn = open_ro(archive_path, check_same_thread=False)
    try:
        row = conn.execute("SELECT rowid FROM media WHERE sha256 = ?", (sha256,)).fetchone()
        if row is None:
            return
        rowid = int(row["rowid"])
        if remaining <= chunk_size:
            with conn.blobopen("media", "data", rowid, readonly=True) as blob:
                blob.seek(start)
                data = blob.read(remaining)
            conn.close()
            conn = None  # type: ignore[assignment]
            if data:
                yield data
            return
        with conn.blobopen("media", "data", rowid, readonly=True) as blob:
            blob.seek(start)
            while remaining > 0:
                chunk = blob.read(min(chunk_size, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
    finally:
        if conn is not None:
            conn.close()


def iter_media_range(
    archive_path: Path,
    rowid: int,
    start: int,
    end: int,
    chunk_size: int = BLOB_CHUNK_SIZE,
) -> Iterator[bytes]:
    """Stream an inclusive byte range [start, end] from media.data via sqlite3.Blob.

    Starlette's StreamingResponse advances sync generators via AnyIO's threadpool, so
    consecutive next() calls (and generator close) can execute on different worker threads
    while still running strictly sequentially. Opening with check_same_thread=False avoids
    sqlite3.ProgrammingError across thread hops, and single-chunk reads close immediately.
    """
    remaining = (end - start) + 1
    if remaining <= 0:
        return

    if remaining <= chunk_size:
        conn = open_ro(archive_path, check_same_thread=False)
        try:
            with conn.blobopen("media", "data", rowid, readonly=True) as blob:
                blob.seek(start)
                data = blob.read(remaining)
        finally:
            conn.close()
        if data:
            yield data
        return

    conn = open_ro(archive_path, check_same_thread=False)
    try:
        with conn.blobopen("media", "data", rowid, readonly=True) as blob:
            blob.seek(start)
            while remaining > 0:
                chunk = blob.read(min(chunk_size, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
    finally:
        conn.close()
