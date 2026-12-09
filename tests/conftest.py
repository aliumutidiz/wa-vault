"""Synthetic WhatsApp msgstore.db, .crypt15, and dummy media fixtures."""

from __future__ import annotations

import sqlite3
import zlib
from pathlib import Path

import pytest
from wa_crypt_tools.lib.db.db15 import Database15
from wa_crypt_tools.lib.key.key15 import Key15
from wa_crypt_tools.lib.props import Props

TEST_HEX_KEY = "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff"
WRONG_HEX_KEY = "ffeeddccbbaa99887766554433221100ffeeddccbbaa99887766554433221100"

MODERN_WA_SCHEMA = """
CREATE TABLE jid (
    _id INTEGER PRIMARY KEY AUTOINCREMENT,
    raw_string TEXT UNIQUE
);
CREATE TABLE chat (
    _id INTEGER PRIMARY KEY AUTOINCREMENT,
    jid_row_id INTEGER NOT NULL,
    subject TEXT
);
CREATE TABLE message (
    _id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_row_id INTEGER NOT NULL,
    from_me INTEGER NOT NULL DEFAULT 0,
    key_id TEXT UNIQUE NOT NULL,
    sender_jid_row_id INTEGER,
    timestamp INTEGER NOT NULL,
    message_type INTEGER NOT NULL DEFAULT 0,
    origin INTEGER DEFAULT 0,
    text_data TEXT
);
CREATE TABLE message_media (
    message_row_id INTEGER PRIMARY KEY,
    file_path TEXT,
    mime_type TEXT,
    media_name TEXT,
    media_caption TEXT,
    file_size INTEGER,
    width INTEGER,
    height INTEGER,
    media_duration INTEGER
);
CREATE TABLE message_quoted (
    message_row_id INTEGER PRIMARY KEY,
    key_id TEXT,
    text_data TEXT,
    message_type INTEGER
);
CREATE TABLE message_location (
    message_row_id INTEGER PRIMARY KEY,
    latitude REAL,
    longitude REAL,
    place_name TEXT
);
CREATE TABLE message_view_once_media (
    message_row_id INTEGER PRIMARY KEY,
    state INTEGER DEFAULT 0
);
CREATE TABLE message_add_on (
    _id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_row_id INTEGER NOT NULL,
    parent_message_row_id INTEGER NOT NULL,
    from_me INTEGER NOT NULL DEFAULT 0,
    sender_jid_row_id INTEGER,
    timestamp INTEGER NOT NULL
);
CREATE TABLE message_add_on_reaction (
    message_add_on_row_id INTEGER PRIMARY KEY,
    reaction TEXT,
    sender_timestamp INTEGER
);
"""


def build_synthetic_msgstore(db_path: Path, *, include_extra_sync_msg: bool = False) -> Path:
    """Create a realistic modern WhatsApp Android msgstore.db for testing."""
    conn = sqlite3.connect(str(db_path))
    conn.executescript(MODERN_WA_SCHEMA)

    # JIDs (synthetic 555 test numbers only)
    conn.execute("INSERT INTO jid(_id, raw_string) VALUES (1, '15550101001@s.whatsapp.net')")
    conn.execute("INSERT INTO jid(_id, raw_string) VALUES (2, '15550101002@s.whatsapp.net')")
    conn.execute("INSERT INTO jid(_id, raw_string) VALUES (3, '15550999000-1700000000@g.us')")
    conn.execute("INSERT INTO jid(_id, raw_string) VALUES (4, 'status@broadcast')")

    # Chats
    conn.execute("INSERT INTO chat(_id, jid_row_id, subject) VALUES (1, 1, NULL)")
    conn.execute("INSERT INTO chat(_id, jid_row_id, subject) VALUES (2, 3, 'Project Alpha')")
    conn.execute("INSERT INTO chat(_id, jid_row_id, subject) VALUES (3, 4, NULL)")

    base_ts = 1_700_000_000_000

    # Chat 1: 1:1 conversation covering text, reply, image, duplicate image, opus, webp, video,
    # document, location, deleted, view-once, and missing media.
    messages_c1 = [
        (
            1,
            1,
            0,
            "KEY-001",
            None,
            base_ts + 1000,
            0,
            0,
            "Hello from Alice, testing full-text search.",
        ),
        (2, 1, 1, "KEY-002", None, base_ts + 2000, 0, 0, "Replying to your first message!"),
        (3, 1, 0, "KEY-003", None, base_ts + 3000, 1, 0, "Sunset photo caption"),
        (4, 1, 1, "KEY-004", None, base_ts + 4000, 1, 0, "Duplicate photo forwarded"),
        (5, 1, 0, "KEY-005", None, base_ts + 5000, 2, 1, None),
        (6, 1, 1, "KEY-006", None, base_ts + 6000, 20, 0, None),
        (7, 1, 0, "KEY-007", None, base_ts + 7000, 3, 0, "Clip caption"),
        (8, 1, 1, "KEY-008", None, base_ts + 8000, 9, 0, "Spec PDF"),
        (9, 1, 0, "KEY-009", None, base_ts + 9000, 5, 0, None),
        (10, 1, 0, "KEY-010", None, base_ts + 10000, 15, 0, None),
        (11, 1, 0, "KEY-011", None, base_ts + 11000, 42, 0, None),
        (12, 1, 0, "KEY-012", None, base_ts + 12000, 1, 0, "Un-downloaded older photo"),
    ]
    conn.executemany(
        """
        INSERT INTO message(
            _id, chat_row_id, from_me, key_id, sender_jid_row_id,
            timestamp, message_type, origin, text_data
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        messages_c1,
    )

    conn.execute(
        "INSERT INTO message_quoted(message_row_id, key_id, text_data, message_type) VALUES (?, ?, ?, ?)",
        (2, "KEY-001", "Hello from Alice, testing full-text search.", 0),
    )

    media_rows = [
        (
            3,
            "Media/WhatsApp Images/IMG-001.jpg",
            "image/jpeg",
            "IMG-001.jpg",
            None,
            2048,
            800,
            600,
            None,
        ),
        (
            4,
            "Media/WhatsApp Images/Sent/IMG-001-copy.jpg",
            "image/jpeg",
            "IMG-001-copy.jpg",
            None,
            2048,
            800,
            600,
            None,
        ),
        (
            5,
            "Media/WhatsApp Voice Notes/202346/PTT-001.opus",
            "audio/ogg; codecs=opus",
            "PTT-001.opus",
            None,
            4096,
            None,
            None,
            12,
        ),
        (
            6,
            "Media/WhatsApp Stickers/STK-001.webp",
            "image/webp",
            "STK-001.webp",
            None,
            512,
            512,
            512,
            None,
        ),
        (
            7,
            "Media/WhatsApp Video/VID-001.mp4",
            "video/mp4",
            "VID-001.mp4",
            "Clip caption",
            65536,
            1280,
            720,
            5,
        ),
        (
            8,
            "Media/WhatsApp Documents/spec.pdf",
            "application/pdf",
            "spec.pdf",
            "Spec PDF",
            1024,
            None,
            None,
            None,
        ),
        (
            11,
            "Media/WhatsApp Images/VO-001.jpg",
            "image/jpeg",
            "VO-001.jpg",
            None,
            100,
            100,
            100,
            None,
        ),
        (
            12,
            "Media/WhatsApp Images/IMG-MISSING.jpg",
            "image/jpeg",
            "IMG-MISSING.jpg",
            "Un-downloaded older photo",
            9000,
            1000,
            800,
            None,
        ),
    ]
    conn.executemany(
        """
        INSERT INTO message_media(
            message_row_id, file_path, mime_type, media_name,
            media_caption, file_size, width, height, media_duration
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        media_rows,
    )

    conn.execute(
        "INSERT INTO message_location(message_row_id, latitude, longitude, place_name) VALUES (9, 37.7749, -122.4194, 'Test Plaza')"
    )
    conn.execute("INSERT INTO message_view_once_media(message_row_id, state) VALUES (11, 1)")

    # Reactions: one active, one added then removed.
    conn.execute(
        "INSERT INTO message_add_on(_id, chat_row_id, parent_message_row_id, from_me, sender_jid_row_id, timestamp) VALUES (1, 1, 1, 1, NULL, ?)",
        (base_ts + 2500,),
    )
    conn.execute(
        "INSERT INTO message_add_on_reaction(message_add_on_row_id, reaction, sender_timestamp) VALUES (1, '👍', ?)",
        (base_ts + 2500,),
    )
    conn.execute(
        "INSERT INTO message_add_on(_id, chat_row_id, parent_message_row_id, from_me, sender_jid_row_id, timestamp) VALUES (2, 1, 2, 0, 1, ?)",
        (base_ts + 2600,),
    )
    conn.execute(
        "INSERT INTO message_add_on_reaction(message_add_on_row_id, reaction, sender_timestamp) VALUES (2, '❤️', ?)",
        (base_ts + 2600,),
    )
    conn.execute(
        "INSERT INTO message_add_on(_id, chat_row_id, parent_message_row_id, from_me, sender_jid_row_id, timestamp) VALUES (3, 1, 2, 0, 1, ?)",
        (base_ts + 2700,),
    )
    conn.execute(
        "INSERT INTO message_add_on_reaction(message_add_on_row_id, reaction, sender_timestamp) VALUES (3, '', ?)",
        (base_ts + 2700,),
    )

    # Chat 2: Group chat
    conn.execute(
        "INSERT INTO message(_id, chat_row_id, from_me, key_id, sender_jid_row_id, timestamp, message_type, origin, text_data) VALUES (100, 2, 0, 'GRP-001', 2, ?, 0, 0, 'Group kickoff message')",
        (base_ts + 20000,),
    )

    # Status broadcast (must be excluded from list_chats)
    conn.execute(
        "INSERT INTO message(_id, chat_row_id, from_me, key_id, sender_jid_row_id, timestamp, message_type, origin, text_data) VALUES (200, 3, 0, 'STATUS-001', 1, ?, 0, 0, 'Status update')",
        (base_ts + 30000,),
    )

    if include_extra_sync_msg:
        conn.execute(
            "INSERT INTO message(_id, chat_row_id, from_me, key_id, sender_jid_row_id, timestamp, message_type, origin, text_data) VALUES (13, 1, 0, 'KEY-013', NULL, ?, 0, 0, 'Incremental follow-up keyword: nebula')",
            (base_ts + 50000,),
        )
        conn.execute(
            "INSERT INTO message_add_on(_id, chat_row_id, parent_message_row_id, from_me, sender_jid_row_id, timestamp) VALUES (4, 1, 1, 1, NULL, ?)",
            (base_ts + 51000,),
        )
        conn.execute(
            "INSERT INTO message_add_on_reaction(message_add_on_row_id, reaction, sender_timestamp) VALUES (4, '🔥', ?)",
            (base_ts + 51000,),
        )

    conn.commit()
    conn.close()
    return db_path


def populate_dummy_media(media_root: Path, *, include_missing: bool = False) -> Path:
    """Create deterministic dummy media files under media_root/Media/..."""
    shared_jpg = b"\xff\xd8\xff\xe0" + (b"JPEGDATA" * 256) + b"\xff\xd9"
    files: dict[str, bytes] = {
        "Media/WhatsApp Images/IMG-001.jpg": shared_jpg,
        "Media/WhatsApp Images/Sent/IMG-001-copy.jpg": shared_jpg,
        "Media/WhatsApp Voice Notes/202346/PTT-001.opus": b"OggS" + bytes(range(256)) * 16,
        "Media/WhatsApp Stickers/STK-001.webp": b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 128,
        "Media/WhatsApp Video/VID-001.mp4": b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 256,
        "Media/WhatsApp Documents/spec.pdf": b"%PDF-1.4\n% synthetic document\n%%EOF\n",
    }
    if include_missing:
        files["Media/WhatsApp Images/IMG-MISSING.jpg"] = b"\xff\xd8\xff\xe0BACKFILLED\xff\xd9"

    for rel, content in files.items():
        target = media_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return media_root


def encrypt_db_to_crypt15(
    sqlite_path: Path, crypt15_path: Path, hex_key: str = TEST_HEX_KEY
) -> Path:
    """Encrypt a SQLite database into a genuine WhatsApp .crypt15 file."""
    key = Key15(keyarray=bytes.fromhex(hex_key))
    props = Props(wa_version="2.24.10.74", jid="01", features=[])
    db15 = Database15(props=props)
    compressed = zlib.compress(sqlite_path.read_bytes())
    encrypted = db15.encrypt(key, props, compressed)
    crypt15_path.write_bytes(encrypted)
    return crypt15_path


@pytest.fixture()
def synthetic_env(tmp_path: Path) -> dict[str, Path]:
    db_path = build_synthetic_msgstore(tmp_path / "msgstore.db")
    crypt_path = encrypt_db_to_crypt15(db_path, tmp_path / "msgstore.db.crypt15")
    media_root = populate_dummy_media(tmp_path / "wa_media")
    return {
        "tmp": tmp_path,
        "db": db_path,
        "crypt15": crypt_path,
        "media_root": media_root,
    }
