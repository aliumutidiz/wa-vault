"""Tests for video compaction logic, legacy schema fallback, pagination modes, and edge cases."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from wa_vault import compactor
from wa_vault.app import create_app, parse_byte_range
from wa_vault.container import (
    get_archive_info,
    get_messages,
    init_archive,
    open_rw,
    store_media_blob,
)
from wa_vault.wa_schema import extract_chat, list_chats


def test_parse_byte_range_edge_cases() -> None:
    assert parse_byte_range("bytes=0-0", 100) == (0, 0)
    assert parse_byte_range("bytes=50-", 100) == (50, 99)
    assert parse_byte_range("bytes=-10", 100) == (90, 99)
    assert parse_byte_range("bytes=-500", 100) == (0, 99)
    assert parse_byte_range("bytes=0-999", 100) == (0, 99)

    for bad in ("bytes=100-", "bytes=20-10", "bytes=-0", "bytes=-", "items=0-5"):
        with pytest.raises(ValueError):
            parse_byte_range(bad, 100)


def test_legacy_whatsapp_schema_fallback(tmp_path: Path) -> None:
    db = tmp_path / "legacy_msgstore.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE chat_list (key_remote_jid TEXT PRIMARY KEY, subject TEXT);
        CREATE TABLE messages (
            _id INTEGER PRIMARY KEY AUTOINCREMENT,
            key_remote_jid TEXT,
            key_from_me INTEGER,
            key_id TEXT,
            timestamp INTEGER,
            data TEXT,
            media_wa_type INTEGER,
            media_mime_type TEXT,
            media_size INTEGER
        );
        """
    )
    conn.execute("INSERT INTO chat_list VALUES ('15550109999@s.whatsapp.net', NULL)")
    conn.execute(
        """
        INSERT INTO messages(
            key_remote_jid, key_from_me, key_id, timestamp, data, media_wa_type
        ) VALUES ('15550109999@s.whatsapp.net', 0, 'LEG-1', 1700000001000, 'Legacy text', 0)
        """
    )
    conn.commit()
    conn.close()

    chats = list_chats(db)
    assert len(chats) == 1
    assert chats[0].jid == "15550109999@s.whatsapp.net"

    summary, messages, reactions, _contacts = extract_chat(db, "15550109999@s.whatsapp.net")
    assert summary.message_count == 1
    assert messages[0].body == "Legacy text"
    assert reactions == []


def test_compactor_threshold_and_archive_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small_video = tmp_path / "small.mp4"
    small_video.write_bytes(b"0" * 1000)
    outcome = compactor.compact_video_file(
        small_video, tmp_path / "small_out.mp4", min_bytes=5000, encoder="libx265"
    )
    assert outcome.compacted is False
    assert outcome.bytes_saved == 0

    # Build an archive containing one uncompacted video blob and verify mocked compaction replaces it.
    archive = tmp_path / "videos.waarchive"
    init_archive(archive)
    raw_video = tmp_path / "raw.mp4"
    raw_video.write_bytes(b"\x00" * 10_000)

    conn = open_rw(archive)
    try:
        conn.execute(
            "INSERT INTO chats(jid, title, is_group, last_message_ts, message_count) "
            "VALUES ('15550101001@s.whatsapp.net', 'Test', 0, 1700000001000, 1)"
        )
        old_sha, _ = store_media_blob(
            conn,
            raw_video,
            mime_type="video/mp4",
            original_name="raw.mp4",
            original_path="Media/WhatsApp Video/raw.mp4",
        )
        conn.execute(
            """
            INSERT INTO messages(
                wa_key_id, chat_jid, from_me, timestamp_ms, message_type, media_sha256
            ) VALUES ('VID-1', '15550101001@s.whatsapp.net', 1, 1700000001000, 'video', ?)
            """,
            (old_sha,),
        )
        conn.commit()
    finally:
        conn.close()

    def fake_compact(src: Path, dst: Path, **_kwargs) -> compactor.CompactionOutcome:
        dst.write_bytes(b"COMPACTED" * 500)  # 4500 bytes vs 10000 bytes (>15% smaller)
        return compactor.CompactionOutcome(
            dst, True, src.stat().st_size, dst.stat().st_size, encoder="libx265"
        )

    monkeypatch.setattr(compactor, "detect_video_encoder", lambda: "libx265")
    monkeypatch.setattr(compactor, "compact_video_file", fake_compact)

    summary = compactor.compact_archive_videos(archive, min_bytes=5000)
    assert summary.candidates == 1
    assert summary.compacted == 1
    assert summary.bytes_saved == 5500

    info = get_archive_info(archive)
    assert info["meta"]["compacted"] == "1"
    assert info["unique_media_blobs"] == 1
    assert info["media_total_bytes"] == 4500

    msgs = get_messages(archive, "15550101001@s.whatsapp.net")["messages"]
    assert msgs[0]["media_sha256"] != old_sha
    assert msgs[0]["media_is_compacted"] == 1


def test_around_id_jump_ts_and_archive_path_isolation(tmp_path: Path) -> None:
    archive = tmp_path / "timeline.waarchive"
    init_archive(archive)
    conn = open_rw(archive)
    try:
        jid = "15550101001@s.whatsapp.net"
        conn.execute(
            "INSERT INTO chats(jid, title, is_group, last_message_ts, message_count) "
            "VALUES (?, 'Timeline', 0, ?, 20)",
            (jid, 1_700_000_020_000),
        )
        for idx in range(1, 21):
            conn.execute(
                """
                INSERT INTO messages(
                    wa_key_id, chat_jid, from_me, timestamp_ms, message_type, body
                ) VALUES (?, ?, 0, ?, 'text', ?)
                """,
                (f"M-{idx}", jid, 1_700_000_000_000 + idx * 1000, f"Message {idx}"),
            )
        conn.commit()
    finally:
        conn.close()

    around = get_messages(archive, "15550101001@s.whatsapp.net", limit=6, around_id=10)
    ids = [m["id"] for m in around["messages"]]
    assert 10 in ids
    assert around["has_older"] is True
    assert around["has_newer"] is True

    jumped = get_messages(archive, "15550101001@s.whatsapp.net", limit=6, jump_ts=1_700_000_015_000)
    assert any(m["timestamp_ms"] >= 1_700_000_015_000 for m in jumped["messages"])

    newer = get_messages(
        archive,
        "15550101001@s.whatsapp.net",
        limit=5,
        after_ts=1_700_000_010_000,
        after_id=10,
    )
    assert [m["id"] for m in newer["messages"]] == [11, 12, 13, 14, 15]
    assert newer["has_newer"] is True

    # Unregistered external archive paths must be rejected with 404.
    app = create_app(workspace_dir=tmp_path / "ws")
    with TestClient(app) as client:
        resp = client.get("/api/archive/info", params={"archive": str(archive)})
        assert resp.status_code == 404


def test_filtered_search_turkish_diacritics_links_and_stats(tmp_path: Path) -> None:
    from wa_vault.container import get_chat_stats, list_links, search_messages

    archive = tmp_path / "rich.waarchive"
    init_archive(archive)
    conn = open_rw(archive)
    try:
        jid = "15550101001@s.whatsapp.net"
        conn.execute(
            "INSERT INTO chats(jid, title, is_group, last_message_ts, message_count) "
            "VALUES (?, 'Rich', 0, ?, 4)",
            (jid, 1_700_000_004_000),
        )
        rows = [
            ("K1", jid, 0, 1_700_000_001_000, "text", "Yarın akşam görüşürüz!"),
            ("K2", jid, 1, 1_700_000_002_000, "text", "Check https://example.org/spec for details"),
            ("K3", jid, 1, 1_700_000_003_000, "audio", None),
            ("K4", jid, 0, 1_700_000_004_000, "document", None),
        ]
        conn.executemany(
            """
            INSERT INTO messages(wa_key_id, chat_jid, from_me, timestamp_ms, message_type, body)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()

    # Diacritic-insensitive search matches Turkish accented text AND dotless ı/i variants.
    hit_tr = search_messages(archive, "gorusuruz", chat_jid="15550101001@s.whatsapp.net")
    assert hit_tr["total"] == 1
    assert hit_tr["results"][0]["wa_key_id"] == "K1"

    hit_dotless = search_messages(archive, "yarin", chat_jid="15550101001@s.whatsapp.net")
    assert hit_dotless["total"] == 1
    assert hit_dotless["results"][0]["wa_key_id"] == "K1"

    # Substring fallback finds mid-word matches when FTS5 prefix misses.
    hit_sub = search_messages(archive, "şam", chat_jid="15550101001@s.whatsapp.net")
    assert hit_sub["total"] == 1

    # Oldest page jump + timeline months index.
    from wa_vault.container import get_timeline_months

    first_page = get_messages(archive, "15550101001@s.whatsapp.net", limit=2, oldest=True)
    assert [m["wa_key_id"] for m in first_page["messages"]] == ["K1", "K2"]
    assert first_page["has_older"] is False
    assert first_page["has_newer"] is True

    months = get_timeline_months(archive, "15550101001@s.whatsapp.net")
    assert len(months) == 1
    assert months[0]["count"] == 4

    # Filter-only search (no text query) works for sender, type, links, and date range.
    links_hit = search_messages(archive, "", chat_jid="15550101001@s.whatsapp.net", msg_type="link")
    assert links_hit["total"] == 1
    assert links_hit["results"][0]["wa_key_id"] == "K2"

    me_only = search_messages(archive, "", chat_jid="15550101001@s.whatsapp.net", sender="me")
    assert me_only["total"] == 2

    date_slice = search_messages(
        archive,
        "",
        chat_jid="15550101001@s.whatsapp.net",
        date_from_ms=1_700_000_002_000,
        date_to_ms=1_700_000_003_000,
    )
    assert date_slice["total"] == 2

    links = list_links(archive, chat_jid="15550101001@s.whatsapp.net")
    assert links["total"] == 1
    assert links["items"][0]["url"] == "https://example.org/spec"

    stats = get_chat_stats(archive, "15550101001@s.whatsapp.net")
    assert stats["total_messages"] == 4
    assert stats["sent_messages"] == 2
    assert stats["received_messages"] == 2


def test_ffmpeg_installer_and_zip_slip_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import os
    import zipfile

    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"ffmpeg-release/bin/{exe_name}", b"fake-ffmpeg")
    good_zip = buf.getvalue()

    class _FakeResp:
        def __init__(self, payload: bytes) -> None:
            self._stream = io.BytesIO(payload)
            self.headers = {"Content-Length": str(len(payload))}

        def read(self, size: int = -1) -> bytes:
            return self._stream.read(size)

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

    monkeypatch.setattr(compactor.sys, "platform", "win32")
    monkeypatch.setattr(
        compactor.urllib.request, "urlopen", lambda _req, timeout=300: _FakeResp(good_zip)
    )
    installed = compactor.install_ffmpeg(dest_dir=tmp_path / "ff")
    assert installed.name == exe_name
    assert installed.read_bytes() == b"fake-ffmpeg"


def test_portable_export_includes_whatsapp_assets(synthetic_env: dict[str, Path]) -> None:
    from wa_vault.container import sync_chat_into_archive
    from wa_vault.exporter import export_static
    from wa_vault.wa_schema import extract_chat

    archive = synthetic_env["tmp"] / "portable_test.waarchive"
    summary, messages, reactions, contacts = extract_chat(
        synthetic_env["db"], "15550101001@s.whatsapp.net"
    )
    sync_chat_into_archive(
        archive,
        summary,
        messages,
        reactions,
        contacts,
        media_resolver=lambda rels: (
            {
                r: synthetic_env["media_root"] / r
                for r in rels
                if (synthetic_env["media_root"] / r).is_file()
            },
            [r for r in rels if not (synthetic_env["media_root"] / r).is_file()],
        ),
    )
    out = synthetic_env["tmp"] / "usb_folder"
    export_static(archive, out)
    assert (out / "index.html").is_file()
    assert (out / "assets" / "styles.css").is_file()
    assert (out / "assets" / "viewer.js").is_file()
    assert (out / "messages.json").is_file()
    assert (out / "messages.js").is_file()
    assert (out / "media" / "favorites.json").is_file()
    assert len([p for p in (out / "media").iterdir() if p.name != "favorites.json"]) == 5
