"""Schema-adaptive reader for WhatsApp Android msgstore.db SQLite databases."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wa_vault.adb import normalize_relative_media_path


class SchemaError(RuntimeError):
    """Raised when a SQLite file does not resemble a supported WhatsApp msgstore database."""


@dataclass(frozen=True)
class ContactRecord:
    jid: str
    phone: str
    display_name: str


@dataclass(frozen=True)
class ChatSummary:
    jid: str
    title: str
    phone: str
    is_group: bool
    message_count: int
    first_ts_ms: int | None
    last_ts_ms: int | None
    media_count: int
    media_bytes: int


@dataclass(frozen=True)
class ParsedMessage:
    wa_key_id: str
    chat_jid: str
    sender_jid: str | None
    from_me: bool
    timestamp_ms: int
    message_type: str
    body: str | None
    quoted_wa_key_id: str | None
    quoted_preview: str | None
    media_rel_path: str | None
    media_mime_type: str | None
    media_name: str | None
    media_caption: str | None
    media_size: int | None
    media_width: int | None
    media_height: int | None
    media_duration_ms: int | None
    raw_meta: dict[str, Any]


@dataclass(frozen=True)
class ParsedReaction:
    message_wa_key_id: str
    sender_jid: str
    emoji: str
    timestamp_ms: int


MESSAGE_TYPE_MAP: dict[int, str] = {
    0: "text",
    1: "image",
    2: "audio",
    3: "video",
    4: "contact",
    5: "location",
    7: "system",
    8: "call",
    9: "document",
    10: "call",
    13: "gif",
    14: "contact",
    15: "deleted",
    16: "location",
    20: "sticker",
    42: "view_once",
    43: "view_once",
    66: "poll",
    82: "view_once",
    90: "call",
}

VIEW_ONCE_TYPES = frozenset({42, 43, 82})


def _to_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA cache_size = -65536;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    conn.execute("PRAGMA mmap_size = 268435456;")
    return conn


def _tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')").fetchall()
    return {row["name"] for row in rows}


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return {row["name"] for row in rows}


def jid_to_phone(jid: str) -> str:
    if not jid:
        return ""
    user = jid.split("@", 1)[0]
    if jid.endswith("@g.us"):
        return ""
    digits = "".join(ch for ch in user if ch.isdigit())
    return f"+{digits}" if digits else user


def _is_group_jid(jid: str) -> bool:
    return jid.endswith("@g.us")


def _default_chat_title(jid: str, subject: str | None) -> str:
    if subject and subject.strip():
        return subject.strip()
    phone = jid_to_phone(jid)
    return phone or jid


def _map_message_type(raw_type: int | None, is_view_once: bool = False) -> str:
    if is_view_once:
        return "view_once"
    if raw_type is None:
        return "text"
    return MESSAGE_TYPE_MAP.get(int(raw_type), f"type_{raw_type}")


def list_chats(db_path: Path) -> list[ChatSummary]:
    """List all chats in a decrypted WhatsApp msgstore.db."""
    conn = _open_readonly(db_path)
    try:
        tables = _tables(conn)
        if "message" in tables and "chat" in tables and "jid" in tables:
            return _list_chats_modern(conn, tables)
        if "messages" in tables:
            return _list_chats_legacy(conn)
        raise SchemaError(
            "Database does not contain recognized WhatsApp tables ('message' or 'messages')."
        )
    finally:
        conn.close()


def _list_chats_modern(conn: sqlite3.Connection, tables: set[str]) -> list[ChatSummary]:
    chat_cols = _columns(conn, "chat")
    msg_cols = _columns(conn, "message")
    has_media = "message_media" in tables
    media_cols = _columns(conn, "message_media") if has_media else set()

    subject_expr = "c.subject" if "subject" in chat_cols else "NULL"
    ts_col = "m.timestamp" if "timestamp" in msg_cols else "0"

    if has_media and "file_path" in media_cols:
        size_expr = "COALESCE(mm.file_size, 0)" if "file_size" in media_cols else "0"
        media_join = "LEFT JOIN message_media mm ON mm.message_row_id = m._id"
        media_count_expr = (
            "SUM(CASE WHEN mm.file_path IS NOT NULL AND mm.file_path != '' THEN 1 ELSE 0 END)"
        )
        media_bytes_expr = f"SUM(CASE WHEN mm.file_path IS NOT NULL AND mm.file_path != '' THEN {size_expr} ELSE 0 END)"
    else:
        media_join = ""
        media_count_expr = "0"
        media_bytes_expr = "0"

    sql = f"""
        SELECT
            j.raw_string AS jid,
            {subject_expr} AS subject,
            COUNT(m._id) AS message_count,
            MIN({ts_col}) AS first_ts_ms,
            MAX({ts_col}) AS last_ts_ms,
            COALESCE({media_count_expr}, 0) AS media_count,
            COALESCE({media_bytes_expr}, 0) AS media_bytes
        FROM chat c
        JOIN jid j ON j._id = c.jid_row_id
        LEFT JOIN message m ON m.chat_row_id = c._id
        {media_join}
        WHERE j.raw_string IS NOT NULL
          AND j.raw_string != ''
          AND j.raw_string != 'status@broadcast'
        GROUP BY c._id, j.raw_string, {subject_expr}
        HAVING COUNT(m._id) > 0
        ORDER BY COALESCE(MAX({ts_col}), 0) DESC
    """
    rows = conn.execute(sql).fetchall()
    return [
        ChatSummary(
            jid=row["jid"],
            title=_default_chat_title(row["jid"], row["subject"]),
            phone=jid_to_phone(row["jid"]),
            is_group=_is_group_jid(row["jid"]),
            message_count=int(row["message_count"]),
            first_ts_ms=int(row["first_ts_ms"]) if row["first_ts_ms"] is not None else None,
            last_ts_ms=int(row["last_ts_ms"]) if row["last_ts_ms"] is not None else None,
            media_count=int(row["media_count"]),
            media_bytes=int(row["media_bytes"]),
        )
        for row in rows
    ]


def _list_chats_legacy(conn: sqlite3.Connection) -> list[ChatSummary]:
    msg_cols = _columns(conn, "messages")
    has_chat_list = "chat_list" in _tables(conn)
    subject_join = (
        "LEFT JOIN chat_list cl ON cl.key_remote_jid = m.key_remote_jid" if has_chat_list else ""
    )
    subject_expr = "cl.subject" if has_chat_list else "NULL"
    size_expr = "COALESCE(m.media_size, 0)" if "media_size" in msg_cols else "0"
    media_expr = (
        "SUM(CASE WHEN m.media_mime_type IS NOT NULL AND m.media_mime_type != '' THEN 1 ELSE 0 END)"
        if "media_mime_type" in msg_cols
        else "0"
    )
    sql = f"""
        SELECT
            m.key_remote_jid AS jid,
            {subject_expr} AS subject,
            COUNT(m._id) AS message_count,
            MIN(m.timestamp) AS first_ts_ms,
            MAX(m.timestamp) AS last_ts_ms,
            COALESCE({media_expr}, 0) AS media_count,
            COALESCE(SUM({size_expr}), 0) AS media_bytes
        FROM messages m
        {subject_join}
        WHERE m.key_remote_jid IS NOT NULL
          AND m.key_remote_jid != ''
          AND m.key_remote_jid != 'status@broadcast'
          AND m.key_remote_jid != '-1'
        GROUP BY m.key_remote_jid
        ORDER BY COALESCE(MAX(m.timestamp), 0) DESC
    """
    rows = conn.execute(sql).fetchall()
    return [
        ChatSummary(
            jid=row["jid"],
            title=_default_chat_title(row["jid"], row["subject"]),
            phone=jid_to_phone(row["jid"]),
            is_group=_is_group_jid(row["jid"]),
            message_count=int(row["message_count"]),
            first_ts_ms=int(row["first_ts_ms"]) if row["first_ts_ms"] is not None else None,
            last_ts_ms=int(row["last_ts_ms"]) if row["last_ts_ms"] is not None else None,
            media_count=int(row["media_count"]),
            media_bytes=int(row["media_bytes"]),
        )
        for row in rows
    ]


def extract_chat(
    db_path: Path,
    chat_jid: str,
) -> tuple[ChatSummary, list[ParsedMessage], list[ParsedReaction], list[ContactRecord]]:
    """Extract all messages, reactions, and participant contacts for a single chat JID."""
    conn = _open_readonly(db_path)
    try:
        tables = _tables(conn)
        if "message" in tables and "chat" in tables and "jid" in tables:
            return _extract_chat_modern(conn, tables, chat_jid)
        if "messages" in tables:
            return _extract_chat_legacy(conn, chat_jid)
        raise SchemaError("Database does not contain recognized WhatsApp tables.")
    finally:
        conn.close()


def _extract_chat_modern(
    conn: sqlite3.Connection,
    tables: set[str],
    chat_jid: str,
) -> tuple[ChatSummary, list[ParsedMessage], list[ParsedReaction], list[ContactRecord]]:
    chat_cols = _columns(conn, "chat")
    msg_cols = _columns(conn, "message")

    subject_expr = "c.subject" if "subject" in chat_cols else "NULL"
    chat_row = conn.execute(
        f"""
        SELECT c._id AS chat_id, j.raw_string AS jid, {subject_expr} AS subject
        FROM chat c
        JOIN jid j ON j._id = c.jid_row_id
        WHERE j.raw_string = ?
        """,
        (chat_jid,),
    ).fetchone()
    if chat_row is None:
        raise SchemaError(f"Chat '{chat_jid}' not found in database.")

    chat_id = int(chat_row["chat_id"])
    has_media = "message_media" in tables
    media_cols = _columns(conn, "message_media") if has_media else set()
    has_quoted = "message_quoted" in tables
    quoted_cols = _columns(conn, "message_quoted") if has_quoted else set()
    has_location = "message_location" in tables
    loc_cols = _columns(conn, "message_location") if has_location else set()
    has_view_once = "message_view_once_media" in tables

    def opt(cols: set[str], alias: str, col: str, default: str = "NULL") -> str:
        return f"{alias}.{col}" if col in cols else default

    # Resolve sender JID via sender_jid_row_id when present (used in group chats).
    if "sender_jid_row_id" in msg_cols:
        sender_join = "LEFT JOIN jid sj ON sj._id = m.sender_jid_row_id"
        sender_expr = "sj.raw_string"
    else:
        sender_join = ""
        sender_expr = "NULL"

    media_join = "LEFT JOIN message_media mm ON mm.message_row_id = m._id" if has_media else ""
    quoted_join = "LEFT JOIN message_quoted mq ON mq.message_row_id = m._id" if has_quoted else ""
    loc_join = "LEFT JOIN message_location ml ON ml.message_row_id = m._id" if has_location else ""
    vo_join = (
        "LEFT JOIN message_view_once_media mvo ON mvo.message_row_id = m._id"
        if has_view_once
        else ""
    )

    body_col = "m.text_data" if "text_data" in msg_cols else opt(msg_cols, "m", "data")
    type_col = (
        "m.message_type" if "message_type" in msg_cols else opt(msg_cols, "m", "media_wa_type", "0")
    )
    key_id_col = "m.key_id" if "key_id" in msg_cols else "CAST(m._id AS TEXT)"
    from_me_col = "m.from_me" if "from_me" in msg_cols else "0"
    origin_col = opt(msg_cols, "m", "origin", "0")

    quoted_key_expr = opt(quoted_cols, "mq", "key_id") if has_quoted else "NULL"
    quoted_text_expr = opt(quoted_cols, "mq", "text_data") if has_quoted else "NULL"
    quoted_type_expr = opt(quoted_cols, "mq", "message_type") if has_quoted else "NULL"

    media_caption_expr = (
        opt(media_cols, "mm", "media_caption")
        if "media_caption" in media_cols
        else opt(media_cols, "mm", "caption")
    )
    media_name_expr = (
        opt(media_cols, "mm", "media_name")
        if "media_name" in media_cols
        else opt(media_cols, "mm", "file_name")
    )
    media_dur_expr = opt(media_cols, "mm", "media_duration") if has_media else "NULL"
    loc_lat_expr = opt(loc_cols, "ml", "latitude") if has_location else "NULL"
    loc_lon_expr = opt(loc_cols, "ml", "longitude") if has_location else "NULL"
    loc_name_expr = opt(loc_cols, "ml", "place_name") if has_location else "NULL"
    vo_expr = "mvo.message_row_id IS NOT NULL" if has_view_once else "0"

    sql = f"""
        SELECT
            m._id AS row_id,
            {key_id_col} AS wa_key_id,
            {sender_expr} AS sender_jid,
            {from_me_col} AS from_me,
            m.timestamp AS timestamp_ms,
            {type_col} AS raw_type,
            {origin_col} AS origin,
            {body_col} AS body,
            {quoted_key_expr} AS quoted_wa_key_id,
            {quoted_text_expr} AS quoted_text,
            {quoted_type_expr} AS quoted_type,
            {opt(media_cols, "mm", "file_path") if has_media else "NULL"} AS media_file_path,
            {opt(media_cols, "mm", "mime_type") if has_media else "NULL"} AS media_mime_type,
            {media_name_expr if has_media else "NULL"} AS media_name,
            {media_caption_expr if has_media else "NULL"} AS media_caption,
            {opt(media_cols, "mm", "file_size") if has_media else "NULL"} AS media_size,
            {opt(media_cols, "mm", "width") if has_media else "NULL"} AS media_width,
            {opt(media_cols, "mm", "height") if has_media else "NULL"} AS media_height,
            {media_dur_expr} AS media_duration,
            {loc_lat_expr} AS loc_lat,
            {loc_lon_expr} AS loc_lon,
            {loc_name_expr} AS loc_name,
            {vo_expr} AS has_view_once
        FROM message m
        {sender_join}
        {media_join}
        {quoted_join}
        {loc_join}
        {vo_join}
        WHERE m.chat_row_id = ?
        ORDER BY m.timestamp ASC, m._id ASC
    """

    cursor = conn.execute(sql, (chat_id,))
    messages: list[ParsedMessage] = []
    rowid_to_key: dict[int, str] = {}
    seen_contacts: dict[str, ContactRecord] = {}

    if not _is_group_jid(chat_jid):
        seen_contacts[chat_jid] = ContactRecord(
            jid=chat_jid,
            phone=jid_to_phone(chat_jid),
            display_name=_default_chat_title(chat_jid, chat_row["subject"]),
        )

    media_count = 0
    media_bytes = 0
    first_ts: int | None = None
    last_ts: int | None = None

    for row in cursor:
        row_id = int(row["row_id"])
        wa_key_id = str(row["wa_key_id"] or f"row_{chat_id}_{row_id}")
        rowid_to_key[row_id] = wa_key_id

        from_me = bool(row["from_me"])
        sender_jid = row["sender_jid"]
        if not sender_jid and not from_me and not _is_group_jid(chat_jid):
            sender_jid = chat_jid

        if sender_jid and sender_jid not in seen_contacts:
            seen_contacts[sender_jid] = ContactRecord(
                jid=sender_jid,
                phone=jid_to_phone(sender_jid),
                display_name=jid_to_phone(sender_jid) or sender_jid,
            )

        ts_ms = int(row["timestamp_ms"] or 0)
        if first_ts is None or ts_ms < first_ts:
            first_ts = ts_ms
        if last_ts is None or ts_ms > last_ts:
            last_ts = ts_ms

        raw_type = int(row["raw_type"]) if row["raw_type"] is not None else 0
        is_view_once = bool(row["has_view_once"]) or raw_type in VIEW_ONCE_TYPES
        msg_type = _map_message_type(raw_type, is_view_once=is_view_once)

        body = row["body"]
        caption = row["media_caption"]

        # WhatsApp stores image/video captions in message.text_data on newer versions.
        if msg_type in ("image", "video", "gif", "document") and not caption and body:
            caption = body
            body = None

        raw_meta: dict[str, Any] = {"raw_type": raw_type}
        if msg_type == "audio" and row["origin"] == 1:
            raw_meta["ptt"] = True

        if msg_type == "location" and (row["loc_lat"] is not None or row["loc_lon"] is not None):
            raw_meta["latitude"] = row["loc_lat"]
            raw_meta["longitude"] = row["loc_lon"]
            if row["loc_name"]:
                raw_meta["place_name"] = row["loc_name"]
            if not body:
                label = row["loc_name"] or "Shared location"
                body = f"{label} ({row['loc_lat']}, {row['loc_lon']})"
        elif msg_type == "deleted" and not body:
            body = "This message was deleted"
        elif msg_type == "view_once" and not body:
            body = "View-once media"
        elif msg_type == "call" and not body:
            body = "Voice or video call"

        quoted_preview = row["quoted_text"]
        if not quoted_preview and row["quoted_type"] is not None:
            q_type = _map_message_type(int(row["quoted_type"]))
            if q_type != "text":
                quoted_preview = f"[{q_type}]"

        raw_file_path = row["media_file_path"]
        rel_path = (
            normalize_relative_media_path(raw_file_path)
            if raw_file_path and not is_view_once and msg_type != "deleted"
            else None
        )
        if rel_path:
            media_count += 1
            media_bytes += _to_int(row["media_size"]) or 0

        duration_val = _to_int(row["media_duration"])
        # WhatsApp stores media_duration in seconds in message_media.
        duration_ms = duration_val * 1000 if duration_val is not None else None

        messages.append(
            ParsedMessage(
                wa_key_id=wa_key_id,
                chat_jid=chat_jid,
                sender_jid=sender_jid,
                from_me=from_me,
                timestamp_ms=ts_ms,
                message_type=msg_type,
                body=body,
                quoted_wa_key_id=row["quoted_wa_key_id"],
                quoted_preview=quoted_preview,
                media_rel_path=rel_path,
                media_mime_type=row["media_mime_type"],
                media_name=row["media_name"],
                media_caption=caption,
                media_size=_to_int(row["media_size"]),
                media_width=_to_int(row["media_width"]),
                media_height=_to_int(row["media_height"]),
                media_duration_ms=duration_ms,
                raw_meta=raw_meta,
            )
        )

    reactions = _extract_reactions_modern(conn, tables, chat_id, rowid_to_key, seen_contacts)

    summary = ChatSummary(
        jid=chat_jid,
        title=_default_chat_title(chat_jid, chat_row["subject"]),
        phone=jid_to_phone(chat_jid),
        is_group=_is_group_jid(chat_jid),
        message_count=len(messages),
        first_ts_ms=first_ts,
        last_ts_ms=last_ts,
        media_count=media_count,
        media_bytes=media_bytes,
    )
    return summary, messages, reactions, list(seen_contacts.values())


def _extract_reactions_modern(
    conn: sqlite3.Connection,
    tables: set[str],
    chat_id: int,
    rowid_to_key: dict[int, str],
    seen_contacts: dict[str, ContactRecord],
) -> list[ParsedReaction]:
    """Read reactions from message_add_on + message_add_on_reaction when present.

    WhatsApp stores reactions as add-on rows referencing parent_message_row_id.
    An empty reaction string represents a removed reaction.
    """
    if "message_add_on" not in tables or "message_add_on_reaction" not in tables:
        return []

    addon_cols = _columns(conn, "message_add_on")
    react_cols = _columns(conn, "message_add_on_reaction")
    if "parent_message_row_id" not in addon_cols or "reaction" not in react_cols:
        return []

    join_col = "message_add_on_row_id" if "message_add_on_row_id" in react_cols else "_id"
    ts_col = (
        "mar.sender_timestamp"
        if "sender_timestamp" in react_cols
        else ("mao.timestamp" if "timestamp" in addon_cols else "0")
    )
    if "sender_jid_row_id" in addon_cols:
        sender_join = "LEFT JOIN jid sj ON sj._id = mao.sender_jid_row_id"
        sender_expr = "sj.raw_string"
    else:
        sender_join = ""
        sender_expr = "NULL"

    from_me_expr = "mao.from_me" if "from_me" in addon_cols else "0"

    sql = f"""
        SELECT
            mao.parent_message_row_id AS parent_id,
            {sender_expr} AS sender_jid,
            {from_me_expr} AS from_me,
            mar.reaction AS emoji,
            {ts_col} AS ts_ms
        FROM message_add_on mao
        JOIN message pm ON pm._id = mao.parent_message_row_id
        JOIN message_add_on_reaction mar ON mar.{join_col} = mao._id
        {sender_join}
        WHERE pm.chat_row_id = ?
        ORDER BY {ts_col} ASC
    """
    rows = conn.execute(sql, (chat_id,)).fetchall()
    latest_by_pair: dict[tuple[str, str], ParsedReaction] = {}
    for row in rows:
        parent_key = rowid_to_key.get(int(row["parent_id"]))
        if not parent_key:
            continue
        sender = "me" if row["from_me"] else (row["sender_jid"] or "unknown")
        if sender not in ("me", "unknown") and sender not in seen_contacts:
            seen_contacts[sender] = ContactRecord(
                jid=sender,
                phone=jid_to_phone(sender),
                display_name=jid_to_phone(sender) or sender,
            )
        emoji = (row["emoji"] or "").strip()
        pair = (parent_key, sender)
        if not emoji:
            latest_by_pair.pop(pair, None)
            continue
        latest_by_pair[pair] = ParsedReaction(
            message_wa_key_id=parent_key,
            sender_jid=sender,
            emoji=emoji,
            timestamp_ms=int(row["ts_ms"] or 0),
        )
    return list(latest_by_pair.values())


def _extract_chat_legacy(
    conn: sqlite3.Connection,
    chat_jid: str,
) -> tuple[ChatSummary, list[ParsedMessage], list[ParsedReaction], list[ContactRecord]]:
    msg_cols = _columns(conn, "messages")

    def opt(col: str, default: str = "NULL") -> str:
        return f"m.{col}" if col in msg_cols else default

    rows = conn.execute(
        f"""
        SELECT
            m._id AS row_id,
            m.key_id AS wa_key_id,
            m.key_from_me AS from_me,
            {opt("remote_resource")} AS sender_jid,
            m.timestamp AS timestamp_ms,
            {opt("media_wa_type", "0")} AS raw_type,
            {opt("data")} AS body,
            {opt("media_mime_type")} AS media_mime_type,
            {opt("media_name")} AS media_name,
            {opt("media_caption")} AS media_caption,
            {opt("media_size")} AS media_size,
            {opt("media_duration")} AS media_duration
        FROM messages m
        WHERE m.key_remote_jid = ?
        ORDER BY m.timestamp ASC, m._id ASC
        """,
        (chat_jid,),
    ).fetchall()

    if not rows:
        raise SchemaError(f"Chat '{chat_jid}' not found in legacy database.")

    messages: list[ParsedMessage] = []
    seen_contacts: dict[str, ContactRecord] = {}
    first_ts: int | None = None
    last_ts: int | None = None

    for row in rows:
        ts_ms = int(row["timestamp_ms"] or 0)
        first_ts = ts_ms if first_ts is None else min(first_ts, ts_ms)
        last_ts = ts_ms if last_ts is None else max(last_ts, ts_ms)
        from_me = bool(row["from_me"])
        sender = row["sender_jid"] or (None if from_me else chat_jid)
        if sender and sender not in seen_contacts:
            seen_contacts[sender] = ContactRecord(
                jid=sender,
                phone=jid_to_phone(sender),
                display_name=jid_to_phone(sender) or sender,
            )
        raw_type = int(row["raw_type"] or 0)
        messages.append(
            ParsedMessage(
                wa_key_id=str(row["wa_key_id"] or f"legacy_{row['row_id']}"),
                chat_jid=chat_jid,
                sender_jid=sender,
                from_me=from_me,
                timestamp_ms=ts_ms,
                message_type=_map_message_type(raw_type),
                body=row["body"],
                quoted_wa_key_id=None,
                quoted_preview=None,
                media_rel_path=None,
                media_mime_type=row["media_mime_type"],
                media_name=row["media_name"],
                media_caption=row["media_caption"],
                media_size=int(row["media_size"]) if row["media_size"] is not None else None,
                media_width=None,
                media_height=None,
                media_duration_ms=int(row["media_duration"]) * 1000
                if row["media_duration"] is not None
                else None,
                raw_meta={"raw_type": raw_type, "legacy": True},
            )
        )

    summary = ChatSummary(
        jid=chat_jid,
        title=_default_chat_title(chat_jid, None),
        phone=jid_to_phone(chat_jid),
        is_group=_is_group_jid(chat_jid),
        message_count=len(messages),
        first_ts_ms=first_ts,
        last_ts_ms=last_ts,
        media_count=0,
        media_bytes=0,
    )
    return summary, messages, [], list(seen_contacts.values())
