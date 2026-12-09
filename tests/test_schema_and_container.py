"""Tests for WhatsApp schema extraction, .waarchive container, dedup, FTS5, and incremental sync."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from tests.conftest import build_synthetic_msgstore, populate_dummy_media
from wa_vault.container import (
    get_archive_info,
    get_messages,
    get_missing_media,
    list_media,
    search_messages,
    sync_chat_into_archive,
    update_contact_alias,
)
from wa_vault.wa_schema import extract_chat, list_chats


def _local_media_resolver(media_root: Path):
    def _resolve(rel_paths: list[str]) -> tuple[dict[str, Path], list[str]]:
        found: dict[str, Path] = {}
        missing: list[str] = []
        for rel in rel_paths:
            candidate = media_root / rel
            if candidate.is_file():
                found[rel] = candidate
            else:
                missing.append(rel)
        return found, missing

    return _resolve


def test_schema_list_and_extract(synthetic_env: dict[str, Path]) -> None:
    chats = list_chats(synthetic_env["db"])
    jids = [c.jid for c in chats]
    assert "15550101001@s.whatsapp.net" in jids
    assert "15550999000-1700000000@g.us" in jids
    assert "status@broadcast" not in jids

    summary, messages, reactions, contacts = extract_chat(
        synthetic_env["db"], "15550101001@s.whatsapp.net"
    )
    assert summary.message_count == 12
    assert len(messages) == 12
    assert len(contacts) == 1

    by_key = {m.wa_key_id: m for m in messages}
    assert by_key["KEY-002"].quoted_wa_key_id == "KEY-001"
    assert "Alice" in (by_key["KEY-002"].quoted_preview or "")
    assert by_key["KEY-003"].media_caption == "Sunset photo caption"
    assert by_key["KEY-005"].message_type == "audio"
    assert by_key["KEY-005"].raw_meta.get("ptt") is True
    assert by_key["KEY-006"].message_type == "sticker"
    assert by_key["KEY-009"].message_type == "location"
    assert "Test Plaza" in (by_key["KEY-009"].body or "")
    assert by_key["KEY-010"].message_type == "deleted"
    assert by_key["KEY-011"].message_type == "view_once"
    assert by_key["KEY-011"].media_rel_path is None

    # Removed reaction on KEY-002 must not appear; KEY-001 keeps thumbs up.
    assert len(reactions) == 1
    assert reactions[0].message_wa_key_id == "KEY-001"
    assert reactions[0].emoji == "👍"


def test_archive_dedup_single_file_fts_and_incremental_sync(synthetic_env: dict[str, Path]) -> None:
    archive = synthetic_env["tmp"] / "alice.waarchive"
    summary, messages, reactions, contacts = extract_chat(
        synthetic_env["db"], "15550101001@s.whatsapp.net"
    )
    res1 = sync_chat_into_archive(
        archive,
        summary,
        messages,
        reactions,
        contacts,
        media_resolver=_local_media_resolver(synthetic_env["media_root"]),
    )

    assert res1.messages_added == 12
    # 6 present media paths -> 5 unique blobs because IMG-001 and IMG-001-copy are identical bytes.
    assert res1.media_added == 5
    assert res1.media_deduplicated == 1
    assert res1.media_missing == 1

    # Verify single-file SQLite guarantee (no -wal / -shm / -journal sidecars).
    assert not archive.with_name(archive.name + "-wal").exists()
    assert not archive.with_name(archive.name + "-shm").exists()
    assert not archive.with_name(archive.name + "-journal").exists()
    conn = sqlite3.connect(str(archive))
    try:
        journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert journal_mode.lower() == "delete"
    finally:
        conn.close()

    # Missing media audit
    missing = get_missing_media(archive)
    assert len(missing) == 1
    assert missing[0]["missing_media_path"] == "Media/WhatsApp Images/IMG-MISSING.jpg"

    # Contact alias editing persists and updates 1:1 chat title
    updated = update_contact_alias(archive, "15550101001@s.whatsapp.net", "Alice Example")
    assert updated["display_name"] == "Alice Example"
    info = get_archive_info(archive)
    assert info["chats"][0]["title"] == "Alice Example"
    assert info["unique_media_blobs"] == 5

    # FTS5 search matches body and media caption
    hit_body = search_messages(archive, "Alice")
    assert hit_body["total"] == 1
    assert hit_body["results"][0]["wa_key_id"] == "KEY-001"

    hit_caption = search_messages(archive, "Sunset")
    assert hit_caption["total"] == 1
    assert hit_caption["results"][0]["wa_key_id"] == "KEY-003"

    # Punctuation-heavy query should not break FTS5 syntax
    hit_punct = search_messages(archive, "full-text?")
    assert hit_punct["total"] == 1

    # Pagination checks
    page1 = get_messages(archive, "15550101001@s.whatsapp.net", limit=5)
    assert len(page1["messages"]) == 5
    assert page1["has_older"] is True
    assert page1["has_newer"] is False

    first = page1["messages"][0]
    page_older = get_messages(
        archive,
        "15550101001@s.whatsapp.net",
        limit=5,
        before_ts=first["timestamp_ms"],
        before_id=first["id"],
    )
    assert len(page_older["messages"]) == 5
    assert page_older["messages"][-1]["timestamp_ms"] <= first["timestamp_ms"]

    # Media gallery filter
    audio_items = list_media(archive, chat_jid="15550101001@s.whatsapp.net", kind="audio")
    assert audio_items["total"] == 1
    assert audio_items["items"][0]["mime_type"] == "audio/ogg; codecs=opus"

    # Incremental sync: newer DB adds KEY-013, updates reaction to fire, and missing file now exists.
    db_v2 = build_synthetic_msgstore(
        synthetic_env["tmp"] / "msgstore_v2.db", include_extra_sync_msg=True
    )
    populate_dummy_media(synthetic_env["media_root"], include_missing=True)
    sum2, msgs2, reacts2, contacts2 = extract_chat(db_v2, "15550101001@s.whatsapp.net")

    fetched_on_sync2: list[str] = []

    def tracking_resolver(rel_paths: list[str]) -> tuple[dict[str, Path], list[str]]:
        fetched_on_sync2.extend(rel_paths)
        return _local_media_resolver(synthetic_env["media_root"])(rel_paths)

    res2 = sync_chat_into_archive(
        archive,
        sum2,
        msgs2,
        reacts2,
        contacts2,
        media_resolver=tracking_resolver,
    )
    assert res2.messages_added == 1
    assert res2.messages_skipped == 12
    assert res2.media_backfilled == 1
    assert res2.media_missing == 0
    # Must only have fetched the previously missing file, never re-pulling already archived media.
    assert fetched_on_sync2 == ["Media/WhatsApp Images/IMG-MISSING.jpg"]

    # Audit is now clean, FTS5 picked up new message, contact alias preserved, reaction updated.
    assert get_missing_media(archive) == []
    assert search_messages(archive, "nebula")["total"] == 1
    info2 = get_archive_info(archive)
    assert info2["chats"][0]["title"] == "Alice Example"
    assert info2["chats"][0]["message_count"] == 13

    all_msgs = get_messages(archive, "15550101001@s.whatsapp.net", limit=50)["messages"]
    msg1 = next(m for m in all_msgs if m["wa_key_id"] == "KEY-001")
    assert msg1["reactions"][0]["emoji"] == "🔥"
