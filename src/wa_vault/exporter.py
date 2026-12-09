"""Standalone portable USB folder export (WhatsApp Web Dark Mode UI, zero server required)."""

from __future__ import annotations

import ctypes
import hashlib
import json
import mimetypes
import os
import re
import shutil
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wa_vault.container import BLOB_CHUNK_SIZE, _has_starred_table, normalize_mime_type, open_ro
from wa_vault.exe_builder import build_or_get_portable_exe, portable_exe_filename
from wa_vault.pack import (
    PACK_HEADER_SIZE,
    PACK_HEADER_STRUCT,
    PACK_MAGIC,
    classify_media_kind,
    read_favorites_file,
    write_favorites_file,
)

STATIC_STYLES_PATH = Path(__file__).resolve().parent / "static" / "styles.css"
_VALID_EXT_RE = re.compile(r"^\.[a-z0-9]{1,10}$")
_FAT32_MAX_BYTES = 4 * 1024 * 1024 * 1024 - 16 * 1024 * 1024  # 4 GiB minus safety margin

EXTENSION_BY_MIME: dict[str, str] = {
    "audio/ogg; codecs=opus": ".opus",
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "image/webp": ".webp",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "application/pdf": ".pdf",
}


@dataclass(frozen=True)
class ExportSummary:
    output_dir: Path
    chats_exported: int
    messages_exported: int
    media_files_written: int
    mode: str = "folder"
    include_html: bool = True
    include_exe: bool = False


def _is_removable_drive(path: Path) -> bool:
    """Return True on Windows when path resides on a removable USB flash drive."""
    if os.name != "nt":
        return False
    try:
        anchor = path.resolve().anchor
        if not anchor:
            return False
        # DRIVE_REMOVABLE == 2
        return int(ctypes.windll.kernel32.GetDriveTypeW(anchor)) == 2
    except Exception:
        return False


@contextmanager
def _keep_awake():
    """Prevent Windows idle sleep while a long export is writing to slow USB media."""
    if os.name == "nt":
        with suppress(Exception):
            # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
    try:
        yield
    finally:
        if os.name == "nt":
            with suppress(Exception):
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)


def _check_fat32_limit(path: Path, estimated_bytes: int) -> None:
    """Fail fast on Windows if writing a >=4 GiB single file to a FAT32 volume."""
    if os.name != "nt" or estimated_bytes < _FAT32_MAX_BYTES:
        return
    try:
        anchor = path.resolve().anchor
        if not anchor:
            return
        fs_buf = ctypes.create_unicode_buffer(64)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            anchor,
            None,
            0,
            None,
            None,
            None,
            fs_buf,
            len(fs_buf),
        )
        if ok and fs_buf.value.upper() == "FAT32":
            gb = estimated_bytes / (1024**3)
            raise ValueError(
                f"Destination drive {anchor} is formatted as FAT32, which cannot store a single "
                f"{gb:.2f} GB archive.pack file (4 GB limit). Format the USB as exFAT/NTFS or "
                "use Classic Folder export mode."
            )
    except ValueError:
        raise
    except Exception:
        return


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        while chunk := fp.read(BLOB_CHUNK_SIZE):
            h.update(chunk)
    return h.hexdigest()


def _pick_extension(mime_type: str, original_name: str | None) -> str:
    if original_name:
        ext = Path(original_name).suffix.lower()
        if _VALID_EXT_RE.fullmatch(ext):
            return ext
    if mime_type in EXTENSION_BY_MIME:
        return EXTENSION_BY_MIME[mime_type]
    guessed = mimetypes.guess_extension(mime_type.split(";", 1)[0].strip()) or ""
    return guessed.lower() if _VALID_EXT_RE.fullmatch(guessed.lower()) else ".bin"


def export_static(
    archive_path: Path,
    output_dir: Path,
    *,
    chat_jid: str | None = None,
    packed: bool = False,
    include_html: bool = True,
    include_exe: bool = False,
    on_progress: Callable[[int, int, str], None] | None = None,
    on_log: Callable[[str], None] | None = None,
) -> ExportSummary:
    """Export a .waarchive to a self-contained USB-ready folder (classic media/ or packed archive.pack)."""
    if not include_html and not include_exe:
        include_html = True

    output_dir.mkdir(parents=True, exist_ok=True)
    media_dir = output_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    mode_label = "packed" if packed else "folder"

    conn = open_ro(archive_path)
    try:
        meta = {
            row["key"]: row["value"]
            for row in conn.execute("SELECT key, value FROM meta").fetchall()
        }
        contacts = {
            row["jid"]: {"phone": row["phone"], "display_name": row["display_name"]}
            for row in conn.execute("SELECT jid, phone, display_name FROM contacts").fetchall()
        }

        if chat_jid:
            chat_rows = conn.execute(
                "SELECT jid, title, is_group, last_message_ts, message_count FROM chats WHERE jid = ?",
                (chat_jid,),
            ).fetchall()
            if not chat_rows:
                raise ValueError(f"Chat '{chat_jid}' not found in archive.")
        else:
            chat_rows = conn.execute(
                """
                SELECT jid, title, is_group, last_message_ts, message_count
                FROM chats
                ORDER BY COALESCE(last_message_ts, 0) DESC, title ASC
                """
            ).fetchall()

        chats_list = [dict(r) for r in chat_rows]
        selected_jids = [c["jid"] for c in chats_list]

        if not selected_jids:
            empty_payload: dict[str, Any] = {
                "meta": meta,
                "contacts": contacts,
                "chats": [],
                "messages": [],
            }
            if packed:
                _write_packed_archive(
                    archive_path,
                    media_dir / "archive.pack",
                    [],
                    {},
                    empty_payload,
                    on_progress=on_progress,
                )
            else:
                _write_folder_data_files(output_dir, empty_payload)
            _write_ui_and_launchers(
                output_dir,
                include_html=include_html,
                include_exe=include_exe,
                on_log=on_log,
            )
            return ExportSummary(
                output_dir,
                0,
                0,
                0,
                mode=mode_label,
                include_html=include_html,
                include_exe=include_exe,
            )

        if chat_jid:
            where_chat = "WHERE m.chat_jid = ?"
            where_params: list[Any] = [chat_jid]
        else:
            where_chat = ""
            where_params = []

        media_rows = conn.execute(
            f"""
            SELECT md.rowid, md.sha256, md.mime_type, md.original_name, md.byte_size
            FROM media md
            WHERE md.sha256 IN (
                SELECT m.media_sha256 FROM messages m
                {where_chat + (" AND " if where_chat else "WHERE ")}m.media_sha256 IS NOT NULL
                UNION
                SELECT qm.media_sha256 FROM messages m
                JOIN messages qm ON qm.wa_key_id = m.quoted_wa_key_id
                {where_chat + (" AND " if where_chat else "WHERE ")}qm.media_sha256 IS NOT NULL
            )
            """,
            where_params + where_params,
        ).fetchall()

        msg_rows = conn.execute(
            f"""
            SELECT
                m.id, m.wa_key_id, m.chat_jid, m.sender_jid, m.from_me,
                m.timestamp_ms, m.message_type, m.body,
                m.quoted_wa_key_id,
                COALESCE(m.quoted_preview, qm.body, qm.media_caption) AS quoted_preview,
                qm.id AS quoted_message_id,
                qm.sender_jid AS quoted_sender_jid,
                qm.from_me AS quoted_from_me,
                qm.message_type AS quoted_message_type,
                qm.media_sha256 AS quoted_media_sha256,
                m.media_sha256, m.media_caption, m.missing_media_path, m.raw_meta_json,
                md.mime_type AS media_mime_type,
                md.original_name AS media_original_name,
                md.byte_size AS media_byte_size,
                md.duration_ms AS media_duration_ms
            FROM messages m
            LEFT JOIN media md ON md.sha256 = m.media_sha256
            LEFT JOIN messages qm ON qm.wa_key_id = m.quoted_wa_key_id
            {where_chat}
            ORDER BY m.timestamp_ms ASC, m.id ASC
            """,
            where_params,
        ).fetchall()

        msg_types_by_sha: dict[str, set[str]] = {}
        for r in msg_rows:
            if r["media_sha256"]:
                msg_types_by_sha.setdefault(r["media_sha256"], set()).add(
                    str(r["message_type"] or "")
                )

        sha_to_rel: dict[str, str] = {}
        for mrow in media_rows:
            sha = mrow["sha256"]
            mime = normalize_mime_type(mrow["mime_type"], mrow["original_name"])
            ext = _pick_extension(mime, mrow["original_name"])
            sha_to_rel[sha] = f"media/{sha[:20]}{ext}"

        react_rows = conn.execute(
            f"""
            SELECT r.message_wa_key_id, r.sender_jid, r.emoji, r.timestamp_ms
            FROM reactions r
            JOIN messages m ON m.wa_key_id = r.message_wa_key_id
            {where_chat}
            ORDER BY r.timestamp_ms ASC
            """,
            where_params,
        ).fetchall()
        reactions_by_key: dict[str, list[dict[str, Any]]] = {}
        for rr in react_rows:
            reactions_by_key.setdefault(rr["message_wa_key_id"], []).append(
                {
                    "sender_jid": rr["sender_jid"],
                    "emoji": rr["emoji"],
                    "timestamp_ms": rr["timestamp_ms"],
                }
            )

        starred_ids: set[int] = set()
        if _has_starred_table(conn):
            starred_ids = {
                int(sr["message_id"])
                for sr in conn.execute(
                    f"""
                    SELECT s.message_id
                    FROM starred_messages s
                    JOIN messages m ON m.id = s.message_id
                    {where_chat}
                    """,
                    where_params,
                ).fetchall()
            }

        # Always keep media/favorites.json in sync with archive stars without losing disk edits.
        fav_path = media_dir / "favorites.json"
        disk_favs = read_favorites_file(fav_path)
        for sid in starred_ids:
            disk_favs.setdefault(str(sid), True)
        write_favorites_file(fav_path, disk_favs)

        messages_out: list[dict[str, Any]] = []
        for row in msg_rows:
            sha = row["media_sha256"]
            q_sha = row["quoted_media_sha256"]
            mid = int(row["id"])
            is_star = disk_favs.get(str(mid), mid in starred_ids)
            messages_out.append(
                {
                    "id": mid,
                    "wa_key_id": row["wa_key_id"],
                    "chat_jid": row["chat_jid"],
                    "sender_jid": row["sender_jid"],
                    "from_me": bool(row["from_me"]),
                    "timestamp_ms": row["timestamp_ms"],
                    "message_type": row["message_type"],
                    "body": row["body"],
                    "quoted_wa_key_id": row["quoted_wa_key_id"],
                    "quoted_message_id": row["quoted_message_id"],
                    "quoted_sender_jid": row["quoted_sender_jid"],
                    "quoted_from_me": bool(row["quoted_from_me"])
                    if row["quoted_from_me"] is not None
                    else None,
                    "quoted_message_type": row["quoted_message_type"],
                    "quoted_media_sha256": q_sha,
                    "quoted_media_file": sha_to_rel.get(q_sha) if q_sha else None,
                    "quoted_preview": row["quoted_preview"],
                    "media_sha256": sha,
                    "media_file": sha_to_rel.get(sha) if sha else None,
                    "media_mime_type": normalize_mime_type(
                        row["media_mime_type"], row["media_original_name"]
                    )
                    if sha
                    else None,
                    "media_original_name": row["media_original_name"],
                    "media_byte_size": row["media_byte_size"],
                    "media_duration_ms": row["media_duration_ms"],
                    "media_caption": row["media_caption"],
                    "missing_media_path": row["missing_media_path"],
                    "raw_meta_json": row["raw_meta_json"],
                    "reactions": reactions_by_key.get(row["wa_key_id"], []),
                    "is_starred": bool(is_star),
                }
            )

        payload: dict[str, Any] = {
            "meta": meta,
            "contacts": contacts,
            "chats": chats_list,
            "messages": messages_out,
        }

        if packed:
            if on_log is not None:
                on_log(
                    f"Packing {len(media_rows):,} media blobs into {media_dir / 'archive.pack'}..."
                )
            _write_packed_archive(
                archive_path,
                media_dir / "archive.pack",
                media_rows,
                msg_types_by_sha,
                payload,
                on_progress=on_progress,
            )
        else:
            _write_individual_media(
                archive_path,
                media_dir,
                output_dir,
                media_rows,
                on_progress=on_progress,
            )
            _write_folder_data_files(output_dir, payload)

        _write_ui_and_launchers(
            output_dir,
            include_html=include_html,
            include_exe=include_exe,
            on_log=on_log,
        )
        return ExportSummary(
            output_dir=output_dir,
            chats_exported=len(chats_list),
            messages_exported=len(messages_out),
            media_files_written=len(sha_to_rel),
            mode=mode_label,
            include_html=include_html,
            include_exe=include_exe,
        )
    finally:
        conn.close()


def _write_individual_media(
    archive_path: Path,
    media_dir: Path,
    output_dir: Path,
    media_rows: list[Any],
    *,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> None:
    existing_sizes: dict[str, int] = {}
    with suppress(OSError), os.scandir(media_dir) as it:
        for entry in it:
            if entry.is_file():
                with suppress(OSError):
                    existing_sizes[entry.name] = entry.stat().st_size

    export_tasks: list[tuple[int, str, Path]] = []
    for mrow in media_rows:
        sha = mrow["sha256"]
        mime = normalize_mime_type(mrow["mime_type"], mrow["original_name"])
        ext = _pick_extension(mime, mrow["original_name"])
        filename = f"{sha[:20]}{ext}"
        dest = media_dir / filename
        expected_size = int(mrow["byte_size"] or 0)
        if existing_sizes.get(filename) != expected_size:
            export_tasks.append((int(mrow["rowid"]), filename, dest))

    total_media = len(media_rows)
    completed_media = total_media - len(export_tasks)
    if on_progress is not None and completed_media > 0:
        on_progress(
            completed_media,
            total_media,
            f"Resuming: {completed_media:,} files verified, {len(export_tasks):,} remaining",
        )

    if not export_tasks:
        return

    with _keep_awake():
        workers = (
            1 if _is_removable_drive(output_dir) else min(8, os.cpu_count() or 4, len(export_tasks))
        )
        chunk_sz = max(1, (len(export_tasks) + workers - 1) // workers)
        worker_slices = [
            export_tasks[i : i + chunk_sz] for i in range(0, len(export_tasks), chunk_sz)
        ]
        progress_lock = threading.Lock()

        def _extract_slice(slice_items: list[tuple[int, str, Path]]) -> None:
            nonlocal completed_media
            wconn = open_ro(archive_path)
            try:
                for rowid_i, fname_i, dest_i in slice_items:
                    with (
                        wconn.blobopen("media", "data", rowid_i, readonly=True) as blob,
                        dest_i.open("wb") as fp,
                    ):
                        while chunk := blob.read(BLOB_CHUNK_SIZE):
                            fp.write(chunk)
                    with progress_lock:
                        completed_media += 1
                        cur = completed_media
                    if on_progress is not None and (cur % 25 == 0 or cur == total_media):
                        on_progress(cur, total_media, fname_i)
            finally:
                wconn.close()

        if workers == 1:
            _extract_slice(export_tasks)
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for fut in as_completed([pool.submit(_extract_slice, s) for s in worker_slices]):
                    fut.result()


def _write_packed_archive(
    archive_path: Path,
    pack_path: Path,
    media_rows: list[Any],
    msg_types_by_sha: dict[str, set[str]],
    payload: dict[str, Any],
    *,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> None:
    """Stream all media blobs + JSON index into a single WAVPACK1 file."""
    pack_path.parent.mkdir(parents=True, exist_ok=True)
    estimated_bytes = sum(int(r["byte_size"] or 0) for r in media_rows) + (
        len(payload.get("messages") or []) * 700
    )
    _check_fat32_limit(pack_path, estimated_bytes)
    tmp_pack = pack_path.with_name(f".{pack_path.name}.{os.getpid()}.tmp")
    total_media = len(media_rows)
    media_index: dict[str, dict[str, Any]] = {}

    with _keep_awake():
        wconn = open_ro(archive_path)
        try:
            with tmp_pack.open("wb") as out_fp:
                # Reserve 24-byte header at offset 0.
                out_fp.write(b"\x00" * PACK_HEADER_SIZE)
                cursor = PACK_HEADER_SIZE

                for idx, mrow in enumerate(media_rows, start=1):
                    sha = mrow["sha256"]
                    mime = normalize_mime_type(mrow["mime_type"], mrow["original_name"])
                    ext = _pick_extension(mime, mrow["original_name"])
                    filename = f"{sha[:20]}{ext}"
                    kind = classify_media_kind(mime, msg_types_by_sha.get(sha))

                    start_off = cursor
                    written_bytes = 0
                    with wconn.blobopen("media", "data", int(mrow["rowid"]), readonly=True) as blob:
                        while chunk := blob.read(BLOB_CHUNK_SIZE):
                            out_fp.write(chunk)
                            written_bytes += len(chunk)
                    cursor += written_bytes
                    media_index[sha] = {
                        "offset": start_off,
                        "size": written_bytes,
                        "mime": mime,
                        "name": mrow["original_name"],
                        "filename": filename,
                        "kind": kind,
                    }
                    if on_progress is not None and (idx % 25 == 0 or idx == total_media):
                        on_progress(idx, total_media, filename)

                pack_payload = {
                    "format": "WAVPACK1",
                    **payload,
                    "media_index": media_index,
                }
                index_offset = cursor
                index_length = 0
                encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))
                for chunk_str in encoder.iterencode(pack_payload):
                    chunk_b = chunk_str.encode("utf-8")
                    out_fp.write(chunk_b)
                    index_length += len(chunk_b)

                out_fp.seek(0)
                out_fp.write(PACK_HEADER_STRUCT.pack(PACK_MAGIC, index_offset, index_length))
                out_fp.flush()
                os.fsync(out_fp.fileno())
        except BaseException:
            with suppress(OSError):
                tmp_pack.unlink(missing_ok=True)
            raise
        finally:
            wconn.close()

    os.replace(tmp_pack, pack_path)


def _write_folder_data_files(output_dir: Path, payload: dict[str, Any]) -> None:
    # Stream JSON chunks directly to atomic temp files to avoid duplicating hundreds of MB in RAM.
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))
    json_dest = output_dir / "messages.json"
    js_dest = output_dir / "messages.js"
    json_tmp = output_dir / f".messages.json.{os.getpid()}.tmp"
    js_tmp = output_dir / f".messages.js.{os.getpid()}.tmp"
    try:
        with (
            json_tmp.open("w", encoding="utf-8") as json_fp,
            js_tmp.open("w", encoding="utf-8") as js_fp,
        ):
            js_fp.write("window.__WA_VAULT_EXPORT__ = ")
            prev_lt = False
            for chunk in encoder.iterencode(payload):
                json_fp.write(chunk)
                if prev_lt and chunk.startswith("/"):
                    js_fp.write("\\/")
                    rest = chunk[1:]
                else:
                    rest = chunk
                js_fp.write(rest.replace("</", "<\\/"))
                prev_lt = chunk.endswith("<")
            js_fp.write(";\n")
            json_fp.flush()
            js_fp.flush()
            os.fsync(json_fp.fileno())
            os.fsync(js_fp.fileno())
        os.replace(json_tmp, json_dest)
        os.replace(js_tmp, js_dest)
    except BaseException:
        with suppress(OSError):
            json_tmp.unlink(missing_ok=True)
        with suppress(OSError):
            js_tmp.unlink(missing_ok=True)
        raise


def _write_ui_and_launchers(
    output_dir: Path,
    *,
    include_html: bool,
    include_exe: bool,
    on_log: Callable[[str], None] | None = None,
) -> None:
    if include_html:
        assets_dir = output_dir / "assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        styles_css = STATIC_STYLES_PATH.read_text(encoding="utf-8")
        (assets_dir / "styles.css").write_text(styles_css, encoding="utf-8")
        (assets_dir / "viewer.js").write_text(PORTABLE_VIEWER_JS, encoding="utf-8")
        (output_dir / "index.html").write_text(PORTABLE_INDEX_HTML, encoding="utf-8")

    if include_exe:
        exe_src = build_or_get_portable_exe(PORTABLE_INDEX_HTML, PORTABLE_VIEWER_JS, on_log=on_log)
        exe_dst = output_dir / portable_exe_filename()
        needs_copy = True
        if exe_dst.is_file() and exe_dst.stat().st_size == exe_src.stat().st_size:
            with suppress(OSError):
                if _file_sha256(exe_dst) == _file_sha256(exe_src):
                    needs_copy = False
        if needs_copy:
            tmp_exe = exe_dst.with_name(f".{exe_dst.name}.{os.getpid()}.tmp")
            shutil.copy2(exe_src, tmp_exe)
            os.replace(tmp_exe, exe_dst)


PORTABLE_INDEX_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>WhatsApp Portable Archive</title>
  <link rel="stylesheet" href="assets/styles.css">
</head>
<body class="wa-app">
  <div class="wa-shell">
    <aside class="wa-sidebar">
      <div class="wa-sidebar-header">
        <div class="wa-archive-summary">
          <span class="wa-archive-name">Portable Archive</span>
          <span id="metaCount" class="wa-sub mono"></span>
        </div>
      </div>
      <div class="wa-sidebar-search">
        <div class="wa-search-field">
          <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2">
            <circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>
          </svg>
          <input id="chatFilter" type="search" placeholder="Search chats or messages...">
        </div>
      </div>
      <div id="chatList" class="wa-chat-list"></div>
      <div id="sidebarMsgResults" class="wa-sidebar-msg-results hidden"></div>
    </aside>

    <main class="wa-chat-pane">
      <div class="wa-chat-header">
        <div class="wa-chat-header-left">
          <button id="btnToggleSidebar" class="wa-icon-btn" title="Show or hide chat list sidebar">
            <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.9">
              <rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/>
            </svg>
          </button>
          <div id="chatHeaderIdentity" class="wa-chat-identity" title="Click for Contact Info, Media, Docs & Links">
            <div id="activeAvatar" class="wa-avatar">?</div>
            <div class="wa-chat-title-wrap">
              <div id="activeTitle" class="wa-chat-title">Select a chat</div>
              <div id="activeSub" class="wa-chat-sub"></div>
            </div>
          </div>
        </div>
        <div class="wa-header-icons">
          <button id="btnSwapPerspective" class="wa-icon-btn" title="Swap perspective (view chat from the other person's side)">
            <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.9">
              <path d="M8 7H20m0 0-3-3m3 3-3 3M16 17H4m0 0 3-3m-3 3 3 3"/>
            </svg>
          </button>
          <button id="btnOpenStarred" class="wa-icon-btn" title="Starred messages">
            <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.9">
              <path d="m12 3 2.8 5.7 6.2.9-4.5 4.4 1.1 6.2L12 17.3 6.4 20.2l1.1-6.2L3 9.6l6.2-.9L12 3z"/>
            </svg>
          </button>
          <button id="btnSearchDrawer" class="wa-icon-btn" title="Search messages (Ctrl+F)">
            <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2">
              <circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>
            </svg>
          </button>
          <button id="btnInfoDrawer" class="wa-icon-btn" title="Contact info, Media, Docs & Links">
            <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8">
              <circle cx="12" cy="12" r="9"/><path d="M12 10v6m0-9h.01"/>
            </svg>
          </button>
        </div>
      </div>

      <div class="wa-chat-canvas">
        <div id="timeline" class="wa-timeline"></div>
        <button id="btnScrollBottom" class="wa-scroll-bottom hidden" title="Jump to latest">
          <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2.2">
            <path d="m6 9 6 6 6-6"/>
          </svg>
        </button>
      </div>

      <div class="wa-bottom-bar">
        <div class="wa-bottom-left">
          <button id="btnJumpFirst" class="wa-dock-btn">First</button>
          <button id="btnJumpLatest" class="wa-dock-btn">Latest</button>
          <button id="btnJumpRandom" class="wa-dock-btn">Random</button>
          <div class="wa-month-anchor">
            <button id="btnOpenMonths" class="wa-dock-btn wa-month-trigger" title="Jump to a month in this chat">
              <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.9">
                <rect x="3" y="4" width="18" height="17" rx="2"/><path d="M3 10h18M9 10v11M15 10v11"/>
              </svg>
              <span id="monthTriggerLbl">Months</span>
            </button>
            <div id="waMonthPop" class="wa-month-popover hidden" role="dialog" aria-label="Jump to month">
              <div class="wa-month-pop-header">
                <strong>Jump to month</strong>
                <span id="monthPopCount" class="wa-sub mono"></span>
              </div>
              <div id="waMonthList" class="wa-month-groups"></div>
            </div>
          </div>
        </div>
        <div class="wa-bottom-right">
          <div class="wa-cal-anchor">
            <button id="btnOpenCal" class="wa-dock-btn wa-cal-trigger">
              <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.9">
                <rect x="3" y="4" width="18" height="17" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/>
              </svg>
              <span id="calTriggerLbl">Calendar</span>
            </button>
            <div id="waCalPop" class="wa-cal-popover hidden">
              <div class="wa-cal-header">
                <button id="btnCalPrev" class="wa-icon-btn-sm">
                  <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2"><path d="M10 3 5 8l5 5"/></svg>
                </button>
                <div class="wa-cal-selects">
                  <select id="calMonthSel" class="wa-select-sm"></select>
                  <select id="calYearSel" class="wa-select-sm mono"></select>
                </div>
                <button id="btnCalNext" class="wa-icon-btn-sm">
                  <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2"><path d="m6 3 5 5-5 5"/></svg>
                </button>
              </div>
              <div class="wa-cal-weekdays"><span>Mo</span><span>Tu</span><span>We</span><span>Th</span><span>Fr</span><span>Sa</span><span>Su</span></div>
              <div id="waCalGrid" class="wa-cal-grid"></div>
              <div class="wa-cal-footer">
                <button id="btnCalFirst" class="wa-cal-foot-btn mono">First</button>
                <span id="calRangeTxt" class="wa-sub mono"></span>
                <button id="btnCalLast" class="wa-cal-foot-btn mono">Last</button>
              </div>
            </div>
          </div>
          <button id="btnDockSearch" class="wa-dock-btn wa-dock-accent">Search</button>
        </div>
      </div>
    </main>

    <!-- Search Messages Drawer -->
    <aside id="searchDrawer" class="wa-right-drawer hidden">
      <div class="wa-drawer-header">
        <button id="btnCloseSearch" class="wa-icon-btn" title="Close search">
          <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M18 6 6 18M6 6l12 12"/>
          </svg>
        </button>
        <span>Search messages</span>
      </div>
      <div class="wa-search-panel-controls">
        <div class="wa-search-row">
          <div class="wa-search-field">
            <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2">
              <circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>
            </svg>
            <input id="searchInput" type="search" placeholder="Search messages...">
          </div>
          <button id="btnSearchDates" class="wa-icon-btn" title="Date range filter">
            <svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="1.8">
              <rect x="3" y="4" width="18" height="17" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/>
            </svg>
          </button>
        </div>
        <div id="searchDateRow" class="wa-search-dates hidden">
          <input id="searchFrom" class="wa-date-input mono" type="date">
          <span class="wa-sub">to</span>
          <input id="searchTo" class="wa-date-input mono" type="date">
        </div>
        <div class="wa-filter-chips">
          <button class="wa-chip active" data-stype="">All</button>
          <button class="wa-chip" data-stype="image">Photos</button>
          <button class="wa-chip" data-stype="video">Videos</button>
          <button class="wa-chip" data-stype="audio">Voice</button>
          <button class="wa-chip" data-stype="document">Docs</button>
          <button class="wa-chip" data-stype="link">Links</button>
          <button class="wa-chip" data-stype="starred">Starred</button>
        </div>
        <div class="wa-search-subrow">
          <select id="searchSender" class="wa-select-sm">
            <option value="">Any sender</option>
            <option value="me">Sent by you</option>
            <option value="them">Received</option>
          </select>
          <select id="searchSort" class="wa-select-sm">
            <option value="desc">Newest</option>
            <option value="asc">Oldest</option>
          </select>
          <span id="searchMeta" class="wa-sub mono">Type or choose a filter</span>
          <div class="wa-nav-arrows">
            <button id="btnSearchPrev" class="wa-icon-btn-sm" disabled>
              <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2"><path d="m4 10 4-4 4 4"/></svg>
            </button>
            <button id="btnSearchNext" class="wa-icon-btn-sm" disabled>
              <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2"><path d="m4 6 4 4 4-4"/></svg>
            </button>
          </div>
        </div>
      </div>
      <div id="searchResults" class="wa-search-results"></div>
    </aside>

    <!-- Contact Info / Media, Docs & Links Drawer -->
    <aside id="infoDrawer" class="wa-right-drawer hidden">
      <div class="wa-drawer-header">
        <button id="btnCloseInfo" class="wa-icon-btn" title="Close info">
          <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M18 6 6 18M6 6l12 12"/>
          </svg>
        </button>
        <span>Contact info</span>
      </div>
      <div class="wa-info-scroll">
        <div class="wa-info-profile">
          <div id="infoAvatar" class="wa-avatar wa-avatar-lg">?</div>
          <div id="infoTitle" class="wa-info-name">-</div>
          <div id="infoPhone" class="wa-sub mono"></div>
        </div>
        <div class="wa-info-card">
          <div class="wa-info-label">Chat statistics</div>
          <div id="infoStats" class="wa-stats-grid"></div>
        </div>
        <div id="packToolsCard" class="wa-info-card hidden">
          <div class="wa-info-label">Packed Media Tools</div>
          <div class="wa-info-actions">
            <button id="btnOpenExtract" class="btn btn-sm btn-primary">Extract Media from Pack</button>
          </div>
          <div id="packToolsSub" class="wa-sub" style="margin-top:6px;">
            Extract all or selected categories (photos, videos, voice, stickers, docs) into your media folder.
          </div>
        </div>
        <div class="wa-info-card wa-info-media-card">
          <div class="wa-info-tabs">
            <button class="wa-info-tab active" data-itab="media">Media</button>
            <button class="wa-info-tab" data-itab="starred">Starred</button>
            <button class="wa-info-tab" data-itab="docs">Docs</button>
            <button class="wa-info-tab" data-itab="links">Links</button>
            <button class="wa-info-tab" data-itab="audit">Missing</button>
          </div>
          <div id="infoTabBody" class="wa-info-tab-body"></div>
        </div>
      </div>
    </aside>
  </div>

  <!-- Packed Archive Drop-Zone Overlay (shown only for file:// packed mode) -->
  <div id="packOverlay" class="pack-overlay hidden">
    <div id="packDropCard" class="pack-drop-card">
      <div class="pack-drop-icon">
        <svg viewBox="0 0 24 24" width="28" height="28" fill="none" stroke="currentColor" stroke-width="1.9">
          <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/>
        </svg>
      </div>
      <h2>Open Packed Archive</h2>
      <p>Drop <code>media/archive.pack</code> here or select it below. Only visible media is read on demand — zero RAM bloat, works offline in any browser.</p>
      <p class="wa-sub" style="margin-top:-8px;margin-bottom:14px;">Tip: On Windows, double-click <code>Open-Chat.exe</code> next to this file to open automatically with auto-saved favorites.</p>
      <div class="pack-drop-actions">
        <button id="btnPickPack" class="btn btn-primary">Choose media/archive.pack</button>
        <button id="btnPickFavsInit" class="btn btn-ghost btn-sm">Optional: Load media/favorites.json</button>
        <input id="inputPackFile" type="file" accept=".pack" class="hidden">
        <input id="inputFavFile" type="file" accept=".json" class="hidden">
      </div>
      <div id="packDropStatus" class="pack-drop-status mono"></div>
    </div>
  </div>

  <!-- Selective Media Extraction Modal -->
  <div id="extractModal" class="modal-overlay hidden" role="dialog" aria-modal="true">
    <div class="modal-card">
      <div class="modal-header">
        <strong>Extract Media from archive.pack</strong>
        <button id="btnExtractClose" class="wa-icon-btn" title="Close">
          <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M18 6 6 18M6 6l12 12"/>
          </svg>
        </button>
      </div>
      <div class="modal-body">
        <div class="wa-sub">Choose which media types to unpack into your media folder:</div>
        <div id="extractKindGrid" class="pack-extract-grid"></div>
        <label class="checkbox-label">
          <input id="extractOrganize" type="checkbox">
          <span>Organize into category subfolders (<code>photos/</code>, <code>videos/</code>, <code>audio/</code>, <code>stickers/</code>, <code>documents/</code>)</span>
        </label>
        <div id="extractProgressWrap" class="pack-extract-progress hidden">
          <div id="extractProgressLbl" class="wa-sub mono"></div>
          <div class="progress-track"><div id="extractProgressBar" class="progress-fill" style="width:0%"></div></div>
        </div>
        <p id="extractHint" class="modal-hint muted"></p>
      </div>
      <div class="modal-footer">
        <button id="btnExtractCancel" class="btn btn-ghost">Close</button>
        <button id="btnExtractRun" class="btn btn-primary">Extract Selected</button>
      </div>
    </div>
  </div>

  <!-- Full-Screen Media Lightbox -->
  <div id="lightbox" class="lightbox hidden" role="dialog" aria-modal="true">
    <div class="lightbox-bar">
      <div class="lightbox-sender">
        <strong id="lbTitle"></strong>
        <span id="lbMeta" class="mono muted"></span>
      </div>
      <div class="lightbox-actions">
        <button id="btnLbJump" class="btn btn-sm">Go to message</button>
        <a id="lbDownload" class="btn btn-sm" download>Download</a>
        <button id="btnLbClose" class="btn btn-sm">Close</button>
      </div>
    </div>
    <div class="lightbox-stage">
      <button id="btnLbPrev" class="lightbox-nav lightbox-prev">
        <svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="2"><path d="m15 18-6-6 6-6"/></svg>
      </button>
      <img id="lbImg" alt="">
      <button id="btnLbNext" class="lightbox-nav lightbox-next">
        <svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="2"><path d="m9 18 6-6-6-6"/></svg>
      </button>
    </div>
    <div id="lbCaption" class="lightbox-caption hidden"></div>
  </div>

  <script src="messages.js" onerror=""></script>
  <script src="assets/viewer.js"></script>
</body>
</html>
"""

PORTABLE_VIEWER_JS = r"""(async function () {
  const $ = (id) => document.getElementById(id);

  const WINDOW_SIZE = 120;
  const MAX_WINDOW = 260;
  const AVATAR_COLORS = [
    "#00a884", "#027eb5", "#8e5ea2", "#c87d32", "#b84a62", "#3a8f6c", "#4b7bec", "#a85c3a",
  ];
  const KIND_LABELS = {
    photos: "Photos",
    videos: "Videos & GIFs",
    audio: "Voice Notes & Audio",
    stickers: "Stickers",
    documents: "Documents",
  };
  const STAR_OUTLINE_SVG = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2"><path d="m12 3 2.8 5.7 6.2.9-4.5 4.4 1.1 6.2L12 17.3 6.4 20.2l1.1-6.2L3 9.6l6.2-.9L12 3z"/></svg>';
  const STAR_FILLED_SVG = '<svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor"><path d="m12 3 2.8 5.7 6.2.9-4.5 4.4 1.1 6.2L12 17.3 6.4 20.2l1.1-6.2L3 9.6l6.2-.9L12 3z"/></svg>';

  let data = null;
  let runtimeMode = "file-folder"; // "http-packed" | "http-folder" | "file-folder" | "file-packed"
  let canWriteFavorites = false;
  let packFile = null;
  let mediaIndex = {};
  const blobUrlCache = new Map();
  const MAX_BLOB_URLS = 800;
  const chatCache = new Map();

  const byChat = new Map();
  let activeJid = null;
  let winStart = 0;
  let winEnd = 0;
  let activeDrawer = null;
  let perspectiveFlipped = false;
  let searchType = "";
  let searchHits = [];
  let searchIdx = -1;
  let infoTab = "media";
  let infoLimit = 60;
  let infoMediaRendered = 0;
  let infoMediaObserver = null;
  let infoLoadObserver = null;
  let searchLoadObserver = null;
  let calDaysMap = new Map();
  let calYm = "", calMinYm = "", calMaxYm = "";
  let lbItems = [];
  let lbIdx = -1;
  let activeAudio = null;
  let activePlayBtn = null;
  let activeAudioSrc = null;

  let storeNs = "wa_vault_portable";
  const starOverrides = new Map();
  let pendingFileFavs = null;

  function collectActiveBlobUrls() {
    const active = new Set();
    if (activeAudioSrc) active.add(activeAudioSrc);
    const lbImgSrc = $("lbImg") && $("lbImg").src;
    if (lbImgSrc && lbImgSrc.startsWith("blob:")) active.add(lbImgSrc);
    document.querySelectorAll("#timeline img[src^='blob:'], #timeline video[src^='blob:'], #infoTabBody img[src^='blob:'], #infoTabBody video[src^='blob:']").forEach((el) => {
      if (el.src) active.add(el.src);
    });
    return active;
  }

  function mediaSrc(sha, fallbackFile, isDownload = false) {
    if (runtimeMode === "http-packed" && sha) {
      if (Object.keys(mediaIndex).length && !mediaIndex[sha]) return fallbackFile || "";
      return `/api/portable/blob/${encodeURIComponent(sha)}${isDownload ? "?download=1" : ""}`;
    }
    if (runtimeMode === "file-packed" && sha && packFile && mediaIndex[sha]) {
      if (blobUrlCache.has(sha)) {
        const u = blobUrlCache.get(sha);
        blobUrlCache.delete(sha);
        blobUrlCache.set(sha, u);
        return u;
      }
      const e = mediaIndex[sha];
      const u = URL.createObjectURL(packFile.slice(e.offset, e.offset + e.size, e.mime || "application/octet-stream"));
      blobUrlCache.set(sha, u);
      if (blobUrlCache.size > MAX_BLOB_URLS) {
        const protectedUrls = collectActiveBlobUrls();
        protectedUrls.add(u);
        for (const [k, url] of blobUrlCache.entries()) {
          if (blobUrlCache.size <= MAX_BLOB_URLS) break;
          if (k === sha || protectedUrls.has(url)) continue;
          URL.revokeObjectURL(url);
          blobUrlCache.delete(k);
        }
      }
      return u;
    }
    return fallbackFile || "";
  }

  function hasMedia(m) {
    return Boolean(m.media_sha256 ? (runtimeMode.endsWith("packed") ? mediaIndex[m.media_sha256] : m.media_file) : m.media_file);
  }

  function saveStarsLocal() {
    try {
      const obj = {};
      for (const [k, v] of starOverrides.entries()) obj[String(k)] = v;
      localStorage.setItem(storeNs + "_stars", JSON.stringify(obj));
    } catch {}
  }

  function buildFavoritesPayload() {
    const obj = {};
    if (data && data.messages) {
      for (const m of data.messages) {
        if (isStarred(m)) obj[String(m.id)] = true;
      }
    }
    // Preserve explicit false overrides so unstarring a baked-in star never resurrects on reload.
    for (const [k, v] of starOverrides.entries()) {
      obj[String(k)] = Boolean(v);
    }
    return { version: 1, starred: obj };
  }

  function downloadFavoritesJson() {
    const raw = JSON.stringify(buildFavoritesPayload(), null, 2);
    const blob = new Blob([raw], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "favorites.json";
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1500);
  }

  async function importFavoritesFile(file) {
    if (!file) return;
    try {
      const text = await file.text();
      const parsed = JSON.parse(text);
      const stars = parsed && parsed.starred;
      if (!stars || typeof stars !== "object") {
        throw new Error("File does not contain a valid 'starred' object.");
      }
      starOverrides.clear();
      const imported = new Map();
      if (Array.isArray(stars)) {
        for (const id of stars) imported.set(Number(id), true);
      } else {
        for (const [k, v] of Object.entries(stars)) imported.set(Number(k), Boolean(v));
      }
      if (data && data.messages) {
        for (const m of data.messages) {
          const val = imported.get(m.id) === true;
          if (m.is_starred !== val || val) starOverrides.set(m.id, val);
          m.is_starred = val;
        }
      } else {
        for (const [k, v] of imported.entries()) starOverrides.set(k, v);
      }
      saveStarsLocal();
      if (canWriteFavorites) {
        const res = await fetch("/api/portable/favorites", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ starred_map: buildFavoritesPayload().starred }),
        }).catch(() => null);
        if (res && res.status === 403) canWriteFavorites = false;
      }
      if (data) {
        renderWindow(null, "keep");
        if (activeDrawer === "info") renderInfoDrawer();
        if (activeDrawer === "search") runSearch();
      }
    } catch (err) {
      const statusEl = $("packDropStatus");
      if (statusEl && !$("packOverlay").classList.contains("hidden")) {
        statusEl.textContent = `Favorites error: ${err.message}`;
      } else {
        alert(`Could not load favorites JSON: ${err.message}`);
      }
    }
  }

  function effectiveFromMe(rawFromMe) {
    return perspectiveFlipped ? !Boolean(rawFromMe) : Boolean(rawFromMe);
  }

  function displaySenderName(rawFromMe, senderJid, fallbackJid) {
    if (effectiveFromMe(rawFromMe)) return "You";
    if (perspectiveFlipped && Boolean(rawFromMe)) return "Original Owner";
    return senderName(senderJid || fallbackJid);
  }

  function isStarred(m) {
    return starOverrides.has(m.id) ? starOverrides.get(m.id) : Boolean(m.is_starred);
  }

  function updateHeaderSubtitle() {
    const chat = data.chats.find((c) => c.jid === activeJid);
    const msgs = currentMessages();
    const title = chat ? chat.title : activeJid;
    const base = `${activeJid || ""} · ${msgs.length.toLocaleString()} messages`;
    $("activeSub").textContent = perspectiveFlipped ? `Viewing as ${title} · ${base}` : base;
    $("btnSwapPerspective").classList.toggle("active", perspectiveFlipped);
  }

  function toggleStar(m, btnEl, cardEl) {
    const next = !isStarred(m);
    starOverrides.set(m.id, next);
    m.is_starred = next;
    saveStarsLocal();
    if (canWriteFavorites) {
      fetch("/api/portable/favorites", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message_id: m.id, starred: next }),
      }).then((res) => {
        if (res && res.status === 403) {
          canWriteFavorites = false;
          if (activeDrawer === "info" && infoTab === "starred") renderInfoTab("starred", false);
        }
      }).catch(() => {});
    }
    if (btnEl) {
      btnEl.classList.toggle("starred", next);
      btnEl.title = next ? "Unstar message" : "Star message";
      btnEl.innerHTML = next ? STAR_FILLED_SVG : STAR_OUTLINE_SVG;
    }
    if (cardEl) {
      const foot = cardEl.querySelector(".msg-foot");
      if (foot) {
        const existing = foot.querySelector(".wa-star-inline");
        if (next && !existing) {
          const badge = document.createElement("span");
          badge.className = "wa-star-inline";
          badge.title = "Starred";
          badge.innerHTML = '<svg viewBox="0 0 24 24" width="11" height="11" fill="currentColor"><path d="m12 3 2.8 5.7 6.2.9-4.5 4.4 1.1 6.2L12 17.3 6.4 20.2l1.1-6.2L3 9.6l6.2-.9L12 3z"/></svg>';
          foot.prepend(badge);
        } else if (!next && existing) {
          existing.remove();
        }
      }
    }
    if (activeDrawer === "info" && infoTab === "starred") renderInfoTab("starred", false);
    if (activeDrawer === "search" && searchType === "starred") runSearch();
  }

  function avatarColor(seed) {
    let h = 0;
    const s = String(seed || "?");
    for (let i = 0; i < s.length; i += 1) h = (h * 31 + s.charCodeAt(i)) >>> 0;
    return AVATAR_COLORS[h % AVATAR_COLORS.length];
  }

  function avatarInitials(name) {
    const cleaned = String(name || "?").replace(/^\+/, "").trim();
    const parts = cleaned.split(/\s+/);
    if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
    return cleaned.slice(0, 2).toUpperCase() || "?";
  }

  function senderName(jid) {
    if (!jid) return "";
    if (jid === "me") return "You";
    const c = data.contacts[jid];
    return (c && (c.display_name || c.phone)) || jid;
  }

  function fmtBytes(b) {
    if (!b || b <= 0) return "0 B";
    const u = ["B", "KB", "MB", "GB"];
    let i = 0, v = b;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i += 1; }
    return `${v >= 10 || i === 0 ? v.toFixed(0) : v.toFixed(1)} ${u[i]}`;
  }

  function fmtDate(ts) {
    if (!ts) return "-";
    const d = new Date(ts);
    const y = d.getFullYear();
    const mo = String(d.getMonth() + 1).padStart(2, "0");
    const da = String(d.getDate()).padStart(2, "0");
    return `${y}-${mo}-${da}`;
  }
  function fmtTime(ts) { return ts ? new Date(ts).toTimeString().slice(0, 5) : ""; }
  function fmtDateTime(ts) { return ts ? `${fmtDate(ts)} ${fmtTime(ts)}` : "-"; }
  function fmtDayLabel(ts) {
    return ts ? new Date(ts).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" }) : "";
  }
  function fmtDur(ms) {
    if (!ms || ms <= 0) return "0:00";
    const s = Math.round(ms / 1000);
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  }

  function foldText(s) {
    return String(s || "").toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g, "").replace(/ı/g, "i");
  }

  function getMsgFold(m) {
    if (m._fold === undefined) {
      m._fold = foldText(`${m.body || ""} ${m.media_caption || ""}`);
    }
    return m._fold;
  }

  function parseLocalDateBound(ymd, endOfDay) {
    if (!ymd) return null;
    const parts = ymd.split("-").map(Number);
    if (parts.length !== 3 || parts.some(Number.isNaN)) return null;
    return endOfDay
      ? new Date(parts[0], parts[1] - 1, parts[2], 23, 59, 59, 999).getTime()
      : new Date(parts[0], parts[1] - 1, parts[2], 0, 0, 0, 0).getTime();
  }

  function makeTail(isOut) {
    const el = document.createElement("span");
    el.className = `bubble-tail ${isOut ? "out" : "in"}`;
    el.innerHTML = isOut
      ? '<svg viewBox="0 0 8 13" width="8" height="13"><path fill="currentColor" d="M5.188 1H0v11.193l6.467-8.625C7.145 2.57 6.64 1 5.188 1z"/></svg>'
      : '<svg viewBox="0 0 8 13" width="8" height="13"><path fill="currentColor" d="M1.533 3.568 8 12.193V1H2.812C1.042 1 .474 2.156 1.533 3.568z"/></svg>';
    return el;
  }

  function makeBlueTicks() {
    const el = document.createElement("span");
    el.className = "wa-ticks";
    el.innerHTML = '<svg viewBox="0 0 16 11" width="15" height="10"><path fill="#53bdeb" d="M11.07.43 4.57 6.93 1.93 4.29.5 5.72l4.07 4.07L12.5 1.86 11.07.43Zm4 0-1.43 1.43-6.5 6.5-.71-.72L5 9.07l2.14 2.14L16.5 1.86 15.07.43Z"/></svg>';
    return el;
  }

  function appendFormatted(parent, text) {
    const re = /(https?:\/\/[^\s<]+)|`([^`\n]+)`|\*([^*\n]+)\*|_([^_\n]+)_|~([^~\n]+)~/g;
    let last = 0, m;
    while ((m = re.exec(text)) !== null) {
      if (m.index > last) parent.appendChild(document.createTextNode(text.slice(last, m.index)));
      if (m[1]) {
        const a = document.createElement("a"); a.href = m[1]; a.textContent = m[1];
        a.target = "_blank"; a.rel = "noopener noreferrer"; parent.appendChild(a);
      } else if (m[2]) { const e = document.createElement("code"); e.textContent = m[2]; parent.appendChild(e); }
      else if (m[3]) { const e = document.createElement("strong"); e.textContent = m[3]; parent.appendChild(e); }
      else if (m[4]) { const e = document.createElement("em"); e.textContent = m[4]; parent.appendChild(e); }
      else if (m[5]) { const e = document.createElement("del"); e.textContent = m[5]; parent.appendChild(e); }
      last = re.lastIndex;
    }
    if (last < text.length) parent.appendChild(document.createTextNode(text.slice(last)));
  }

  function groupReacts(list) {
    const map = new Map();
    for (const r of list) {
      if (!map.has(r.emoji)) map.set(r.emoji, []);
      map.get(r.emoji).push(senderName(r.sender_jid));
    }
    return [...map.entries()].map(([emoji, senders]) => ({ emoji, count: senders.length, senders }));
  }

  function buildVoicePlayer(m) {
    const player = document.createElement("div");
    player.className = "wa-voice-player";
    const audio = new Audio();
    audio.preload = "none";
    let srcLoaded = false;

    function ensureAudioSrc() {
      if (!srcLoaded) {
        const u = mediaSrc(m.media_sha256, m.media_file);
        if (u) {
          audio.src = u;
          srcLoaded = true;
        }
      }
      return srcLoaded;
    }

    const playBtn = document.createElement("button");
    playBtn.className = "wa-voice-play";
    playBtn.type = "button";
    const playSvg = '<svg viewBox="0 0 24 24" width="22" height="22" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>';
    const pauseSvg = '<svg viewBox="0 0 24 24" width="22" height="22" fill="currentColor"><path d="M6 5h4v14H6zm8 0h4v14h-4z"/></svg>';
    playBtn.innerHTML = playSvg;

    const center = document.createElement("div");
    center.className = "wa-voice-center";
    const wave = document.createElement("div");
    wave.className = "wa-waveform";
    const seed = m.media_sha256 || "0123456789abcdef";
    const bars = [];
    for (let i = 0; i < 34; i += 1) {
      const b = parseInt(seed.slice((i * 2) % (seed.length - 1), (i * 2) % (seed.length - 1) + 2), 16) || 96;
      const bar = document.createElement("span");
      bar.className = "wa-wave-bar";
      bar.style.height = `${20 + (b % 76)}%`;
      wave.appendChild(bar);
      bars.push(bar);
    }

    const meta = document.createElement("div");
    meta.className = "wa-voice-meta mono";
    const timer = document.createElement("span");
    timer.textContent = fmtDur(m.media_duration_ms);
    const lbl = document.createElement("span");
    let isPtt = false;
    try { isPtt = Boolean(JSON.parse(m.raw_meta_json || "{}").ptt); } catch {}
    lbl.textContent = isPtt ? "Voice note" : (m.media_original_name || "Audio");
    meta.append(timer, lbl);
    center.append(wave, meta);

    const speeds = [1, 1.5, 2];
    let spIdx = 0;
    const spBtn = document.createElement("button");
    spBtn.className = "wa-speed-btn";
    spBtn.type = "button";
    spBtn.textContent = "1x";
    spBtn.onclick = () => {
      spIdx = (spIdx + 1) % speeds.length;
      audio.playbackRate = speeds[spIdx];
      spBtn.textContent = `${speeds[spIdx]}x`;
    };

    function updateBars() {
      const dur = audio.duration && Number.isFinite(audio.duration) ? audio.duration : (m.media_duration_ms || 0) / 1000;
      const lit = Math.round((dur > 0 ? audio.currentTime / dur : 0) * bars.length);
      for (let i = 0; i < bars.length; i += 1) bars[i].classList.toggle("played", i < lit);
      if (!audio.paused || audio.currentTime > 0) timer.textContent = fmtDur(audio.currentTime * 1000);
    }

    wave.onclick = (ev) => {
      const r = wave.getBoundingClientRect();
      const f = Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width));
      if (!ensureAudioSrc()) return;
      if (audio.duration && Number.isFinite(audio.duration)) {
        audio.currentTime = f * audio.duration;
        updateBars();
      } else {
        audio.addEventListener("loadedmetadata", () => {
          if (audio.duration && Number.isFinite(audio.duration)) {
            audio.currentTime = f * audio.duration;
            updateBars();
          }
        }, { once: true });
        audio.load();
      }
    };

    playBtn.onclick = () => {
      if (audio.paused) {
        if (!ensureAudioSrc()) return;
        if (activeAudio && activeAudio !== audio) {
          activeAudio.pause();
          if (activePlayBtn) activePlayBtn.innerHTML = playSvg;
        }
        activeAudio = audio;
        activePlayBtn = playBtn;
        activeAudioSrc = audio.src;
        audio.playbackRate = speeds[spIdx];
        playBtn.innerHTML = pauseSvg;
        const p = audio.play();
        if (p && typeof p.catch === "function") {
          p.catch(() => {
            playBtn.innerHTML = playSvg;
            if (activeAudio === audio) { activeAudio = null; activePlayBtn = null; activeAudioSrc = null; }
          });
        }
      } else {
        audio.pause();
        playBtn.innerHTML = playSvg;
      }
    };
    audio.addEventListener("timeupdate", updateBars);
    audio.addEventListener("ended", () => {
      playBtn.innerHTML = playSvg;
      audio.currentTime = 0;
      updateBars();
      if (activeAudio === audio) { activeAudio = null; activePlayBtn = null; activeAudioSrc = null; }
    });
    player.append(playBtn, center, spBtn);
    return player;
  }

  function currentMessages() { return byChat.get(activeJid) || []; }

  function renderChats() {
    const q = foldText($("chatFilter").value.trim());
    const list = $("chatList");
    list.innerHTML = "";
    for (const chat of data.chats) {
      if (q && !foldText(`${chat.title} ${chat.jid}`).includes(q)) continue;
      const row = document.createElement("div");
      row.className = "wa-chat-row" + (chat.jid === activeJid ? " active" : "");
      const av = document.createElement("div");
      av.className = "wa-avatar";
      av.style.background = avatarColor(chat.jid);
      av.textContent = avatarInitials(chat.title);
      const body = document.createElement("div");
      body.className = "wa-chat-row-body";
      const top = document.createElement("div");
      top.className = "wa-chat-row-top";
      const t = document.createElement("span"); t.className = "wa-chat-row-title"; t.textContent = chat.title;
      const dt = document.createElement("span"); dt.className = "wa-chat-row-time"; dt.textContent = fmtDate(chat.last_message_ts);
      top.append(t, dt);
      const sub = document.createElement("div"); sub.className = "wa-chat-row-sub";
      sub.textContent = `${chat.message_count.toLocaleString()} messages`;
      body.append(top, sub);
      row.append(av, body);
      row.onclick = () => selectChat(chat.jid);
      list.appendChild(row);
    }
  }

  function getChatMeta(jid) {
    if (chatCache.has(jid)) return chatCache.get(jid);
    const msgs = byChat.get(jid) || [];
    const mMap = new Map();
    const daysMap = new Map();
    const uniqueFiles = new Map();
    let rawSent = 0, rawRecv = 0, missing = 0, photos = 0, videos = 0, audios = 0, stickers = 0, docs = 0, audioMs = 0;
    let firstTs = 0, lastTs = 0;

    for (const m of msgs) {
      if (m.from_me) rawSent += 1; else rawRecv += 1;
      const mk = m.media_sha256 || m.media_file;
      if (mk && !uniqueFiles.has(mk)) uniqueFiles.set(mk, m.media_byte_size || 0);
      if (m.missing_media_path) missing += 1;
      if (m.message_type === "image") photos += 1;
      else if (m.message_type === "video" || m.message_type === "gif") videos += 1;
      else if (m.message_type === "audio") { audios += 1; audioMs += m.media_duration_ms || 0; }
      else if (m.message_type === "sticker") stickers += 1;
      else if (m.message_type === "document") docs += 1;
      if (m.timestamp_ms) {
        if (!firstTs || m.timestamp_ms < firstTs) firstTs = m.timestamp_ms;
        if (m.timestamp_ms > lastTs) lastTs = m.timestamp_ms;
        const dIso = fmtDate(m.timestamp_ms);
        const ym = dIso.slice(0, 7);
        let mo = mMap.get(ym);
        if (!mo) { mo = { ym, count: 0, firstTs: m.timestamp_ms }; mMap.set(ym, mo); }
        mo.count += 1;
        let dy = daysMap.get(dIso);
        if (!dy) { dy = { day: dIso, count: 0, firstId: m.id }; daysMap.set(dIso, dy); }
        dy.count += 1;
      }
    }
    let totalMediaBytes = 0;
    for (const sz of uniqueFiles.values()) totalMediaBytes += sz;
    let busiest = null;
    for (const entry of daysMap.values()) {
      if (!busiest || entry.count > busiest.count) busiest = entry;
    }
    const months = [...mMap.values()].sort((a, b) => (a.ym < b.ym ? 1 : a.ym > b.ym ? -1 : 0));
    const meta = {
      months,
      daysMap,
      stats: {
        total: msgs.length,
        rawSent,
        rawRecv,
        missing,
        photos,
        videos,
        audios,
        stickers,
        docs,
        audioMs,
        firstTs,
        lastTs,
        totalMediaBytes,
        uniqueCount: uniqueFiles.size,
        activeDays: daysMap.size,
        busiest,
      },
    };
    chatCache.set(jid, meta);
    return meta;
  }

  function buildChatImageList(msgs) {
    return msgs
      .filter((m) => hasMedia(m) && ((m.media_mime_type || "").startsWith("image/") || m.message_type === "sticker"))
      .map((m) => ({
        sha: m.media_sha256,
        file: m.media_file,
        name: m.media_original_name || m.media_file || "photo",
        id: m.id,
        sender: displaySenderName(m.from_me, m.sender_jid, activeJid),
        ts: m.timestamp_ms,
        caption: m.media_caption || m.body || "",
        size: m.media_byte_size,
      }));
  }

  function selectChat(jid) {
    if (activeAudio) {
      activeAudio.pause();
      activeAudio = null;
      activePlayBtn = null;
      activeAudioSrc = null;
    }
    activeJid = jid;
    renderChats();
    const chat = data.chats.find((c) => c.jid === jid);
    const msgs = currentMessages();
    const title = chat ? chat.title : jid;
    $("activeTitle").textContent = title;
    updateHeaderSubtitle();
    $("activeAvatar").textContent = avatarInitials(title);
    $("activeAvatar").style.background = avatarColor(jid);

    const meta = getChatMeta(jid);
    $("monthTriggerLbl").textContent = meta.months.length ? `Months (${meta.months.length})` : "Months";
    if (!$("waMonthPop").classList.contains("hidden")) renderMonthPop();
    calDaysMap = meta.daysMap;
    calMaxYm = meta.months.length ? meta.months[0].ym : "";
    calMinYm = meta.months.length ? meta.months[meta.months.length - 1].ym : "";
    calYm = calMaxYm;
    $("calTriggerLbl").textContent = calMinYm && calMaxYm ? `${calMinYm.slice(0, 4)}–${calMaxYm.slice(0, 4)}` : "Calendar";

    winEnd = msgs.length;
    winStart = Math.max(0, winEnd - WINDOW_SIZE);
    renderWindow(null, "bottom");
    if (activeDrawer === "info") renderInfoDrawer();
    if (activeDrawer === "search") runSearch();
  }

  function renderWindow(highlightId = null, scrollMode = "keep") {
    const msgs = currentMessages();
    const slice = msgs.slice(winStart, winEnd);
    const tl = $("timeline");

    // Capture a stable anchor element before replacing DOM so window trimming never jumps scroll.
    let anchorId = null;
    let anchorOffset = 0;
    if (scrollMode === "anchor" || scrollMode === "prepend") {
      const tlRect = tl.getBoundingClientRect();
      const cards = tl.querySelectorAll("[data-msg-id]");
      for (const el of cards) {
        const rect = el.getBoundingClientRect();
        if (rect.bottom >= tlRect.top + 8) {
          anchorId = el.dataset.msgId;
          anchorOffset = rect.top - tlRect.top;
          break;
        }
      }
    }
    const prevH = tl.scrollHeight;
    const prevTop = tl.scrollTop;

    const chat = data.chats.find((c) => c.jid === activeJid);
    const isGroup = Boolean(chat && chat.is_group);
    const frag = document.createDocumentFragment();
    let lastDay = "";
    let prevSender = null;

    for (const m of slice) {
      const day = fmtDate(m.timestamp_ms);
      if (day !== lastDay) {
        lastDay = day;
        prevSender = null;
        const sep = document.createElement("div");
        sep.className = "day-sep";
        sep.textContent = fmtDayLabel(m.timestamp_ms);
        frag.appendChild(sep);
      }

      const isOut = effectiveFromMe(m.from_me);
      const sk = m.message_type === "system" ? "__sys__" : isOut ? "__me__" : (m.sender_jid || "__them__");
      const burst = sk !== prevSender;
      prevSender = sk;

      const mHasMedia = hasMedia(m);
      const hasReacts = Boolean(m.reactions && m.reactions.length);
      const isStickerOnly = m.message_type === "sticker" && mHasMedia && !m.body && !m.quoted_preview;
      const text = m.body || m.media_caption;
      const isVisual = mHasMedia && !isStickerOnly && (
        (m.media_mime_type || "").startsWith("image/") ||
        (m.media_mime_type || "").startsWith("video/") ||
        m.message_type === "video" || m.message_type === "gif"
      );

      const row = document.createElement("div");
      row.className = "msg-row" + (burst ? " burst-start" : "") + (hasReacts ? " has-reactions" : "");

      const card = document.createElement("div");
      card.dataset.msgId = String(m.id);
      if (m.message_type === "system") {
        card.className = "msg system";
      } else {
        card.className =
          "msg" +
          (isOut ? " out" : "") +
          (burst && !isStickerOnly ? " has-tail" : "") +
          (isStickerOnly ? " sticker-msg" : "") +
          (isVisual ? " media-tight" : "");
        if (burst && !isStickerOnly) card.appendChild(makeTail(isOut));

        const starredNow = isStarred(m);
        const starBtn = document.createElement("button");
        starBtn.type = "button";
        starBtn.className = "msg-star-btn" + (starredNow ? " starred" : "");
        starBtn.title = starredNow ? "Unstar message" : "Star message";
        starBtn.innerHTML = starredNow ? STAR_FILLED_SVG : STAR_OUTLINE_SVG;
        starBtn.onclick = (ev) => { ev.stopPropagation(); toggleStar(m, starBtn, card); };
        card.appendChild(starBtn);
      }
      if (highlightId !== null && m.id === highlightId) card.classList.add("highlight");

      if (isGroup && !isOut && m.sender_jid && m.message_type !== "system" && burst) {
        const s = document.createElement("div");
        s.className = "msg-sender";
        s.style.color = avatarColor(m.sender_jid);
        s.textContent = displaySenderName(m.from_me, m.sender_jid, activeJid);
        card.appendChild(s);
      }

      if (m.quoted_preview || m.quoted_message_id) {
        const q = document.createElement("div");
        q.className = "msg-quote" + (m.quoted_message_id ? " clickable" : "");
        if (m.quoted_message_id) q.onclick = () => jumpToId(m.quoted_message_id);
        const qc = document.createElement("div"); qc.className = "msg-quote-content";
        if (m.quoted_from_me !== null && m.quoted_from_me !== undefined) {
          const qs = document.createElement("div"); qs.className = "msg-quote-sender";
          qs.textContent = displaySenderName(m.quoted_from_me, m.quoted_sender_jid, activeJid);
          qc.appendChild(qs);
        }
        const qt = document.createElement("div"); qt.className = "msg-quote-text";
        qt.textContent = m.quoted_preview || `[${m.quoted_message_type || "quoted"}]`;
        qc.appendChild(qt); q.appendChild(qc);
        if ((m.quoted_media_sha256 || m.quoted_media_file) && (m.quoted_message_type === "image" || m.quoted_message_type === "sticker")) {
          const thSrc = mediaSrc(m.quoted_media_sha256, m.quoted_media_file);
          if (thSrc) {
            const th = document.createElement("img"); th.className = "msg-quote-thumb"; th.src = thSrc;
            q.appendChild(th);
          }
        }
        card.appendChild(q);
      }

      let mediaWrap = null;
      if (mHasMedia) {
        mediaWrap = document.createElement("div"); mediaWrap.className = "msg-media";
        const mime = m.media_mime_type || "";
        const mUrl = mediaSrc(m.media_sha256, m.media_file);
        if (mime.startsWith("image/") || m.message_type === "sticker") {
          const img = document.createElement("img"); img.src = mUrl; img.loading = "lazy"; img.decoding = "async";
          if (m.message_type === "sticker") img.className = "sticker";
          img.onclick = () => {
            const fullImages = buildChatImageList(currentMessages());
            const idx = fullImages.findIndex((x) => x.id === m.id);
            openLightbox(fullImages, idx >= 0 ? idx : 0);
          };
          mediaWrap.appendChild(img);
        } else if (mime.startsWith("video/") || m.message_type === "video" || m.message_type === "gif") {
          const vid = document.createElement("video"); vid.src = mUrl; vid.controls = true; vid.preload = "metadata";
          if (m.message_type === "gif") {
            vid.loop = true; vid.muted = true; vid.playsInline = true;
            const gb = document.createElement("span"); gb.className = "gif-badge"; gb.textContent = "GIF";
            mediaWrap.appendChild(gb);
          }
          mediaWrap.appendChild(vid);
        } else if (mime.startsWith("audio/") || m.message_type === "audio") {
          mediaWrap.appendChild(buildVoicePlayer(m));
        } else {
          const doc = document.createElement("div"); doc.className = "doc-card";
          const fn = m.media_original_name || m.media_file || "file";
          const ext = (fn.includes(".") ? fn.split(".").pop() : "FILE").slice(0, 4).toUpperCase();
          const eb = document.createElement("div"); eb.className = "doc-ext"; eb.textContent = ext;
          const inf = document.createElement("div"); inf.className = "doc-info";
          const dn = document.createElement("div"); dn.className = "doc-name"; dn.textContent = fn;
          const ds = document.createElement("div"); ds.className = "doc-size mono"; ds.textContent = fmtBytes(m.media_byte_size);
          inf.append(dn, ds);
          const dl = document.createElement("a"); dl.className = "doc-dl"; dl.href = mediaSrc(m.media_sha256, m.media_file, true); dl.download = fn;
          dl.innerHTML = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 4v12m0 0-4-4m4 4 4-4M5 19h14"/></svg>';
          doc.append(eb, inf, dl);
          mediaWrap.appendChild(doc);
        }
        card.appendChild(mediaWrap);
      } else if (m.missing_media_path) {
        const miss = document.createElement("div"); miss.className = "missing-media-box mono";
        miss.textContent = `Missing media: ${m.missing_media_path}`;
        card.appendChild(miss);
      }

      if (text) {
        const isPh = m.message_type === "deleted" || m.message_type === "view_once";
        const b = document.createElement("div"); b.className = isPh ? "msg-body msg-placeholder" : "msg-body";
        if (isPh) b.textContent = text; else appendFormatted(b, text);
        card.appendChild(b);
      }

      if (m.message_type !== "system") {
        const foot = document.createElement("div");
        const isVideoLike = (m.media_mime_type || "").startsWith("video/") || m.message_type === "video" || m.message_type === "gif";
        const useOverlay = isVisual && !text && !isVideoLike;
        foot.className = useOverlay ? "msg-foot overlay" : "msg-foot";
        if (isStarred(m)) {
          const sb = document.createElement("span");
          sb.className = "wa-star-inline";
          sb.title = "Starred";
          sb.innerHTML = '<svg viewBox="0 0 24 24" width="11" height="11" fill="currentColor"><path d="m12 3 2.8 5.7 6.2.9-4.5 4.4 1.1 6.2L12 17.3 6.4 20.2l1.1-6.2L3 9.6l6.2-.9L12 3z"/></svg>';
          foot.appendChild(sb);
        }
        const t = document.createElement("span"); t.textContent = fmtTime(m.timestamp_ms);
        foot.appendChild(t);
        if (isOut) foot.appendChild(makeBlueTicks());
        if (useOverlay && mediaWrap) mediaWrap.appendChild(foot); else card.appendChild(foot);
      }

      if (hasReacts) {
        const rw = document.createElement("div"); rw.className = "msg-reactions";
        for (const g of groupReacts(m.reactions)) {
          const it = document.createElement("span"); it.className = "reaction-item"; it.title = g.senders.join(", ");
          const em = document.createElement("span"); em.textContent = g.emoji; it.appendChild(em);
          if (g.count > 1) { const c = document.createElement("span"); c.className = "reaction-count"; c.textContent = String(g.count); it.appendChild(c); }
          rw.appendChild(it);
        }
        card.appendChild(rw);
      }

      row.appendChild(card);
      frag.appendChild(row);
    }

    tl.innerHTML = "";
    tl.appendChild(frag);

    if (scrollMode === "bottom") {
      tl.scrollTop = tl.scrollHeight;
    } else if ((scrollMode === "anchor" || scrollMode === "prepend") && anchorId !== null) {
      const target = tl.querySelector(`[data-msg-id="${anchorId}"]`);
      if (target) {
        const newOffset = target.getBoundingClientRect().top - tl.getBoundingClientRect().top;
        tl.scrollTop += (newOffset - anchorOffset);
      } else if (scrollMode === "prepend") {
        tl.scrollTop = tl.scrollHeight - prevH + prevTop;
      }
    } else if (scrollMode === "prepend") {
      tl.scrollTop = tl.scrollHeight - prevH + prevTop;
    } else if (scrollMode === "center" && highlightId !== null) {
      const target = tl.querySelector(`[data-msg-id="${highlightId}"]`);
      if (target) target.scrollIntoView({ block: "center" });
    }
    updateScrollBtn();
  }

  function updateScrollBtn() {
    const tl = $("timeline");
    const msgs = currentMessages();
    const dist = tl.scrollHeight - tl.scrollTop - tl.clientHeight;
    $("btnScrollBottom").classList.toggle("hidden", winEnd >= msgs.length && dist < 260);
  }

  function jumpToId(id) {
    const msgs = currentMessages();
    const idx = msgs.findIndex((m) => m.id === id);
    if (idx === -1) return;
    if (idx < winStart || idx >= winEnd) {
      winStart = Math.max(0, idx - Math.floor(WINDOW_SIZE / 2));
      winEnd = Math.min(msgs.length, winStart + WINDOW_SIZE);
    }
    renderWindow(id, "center");
  }

  function setDrawer(name) {
    activeDrawer = activeDrawer === name ? null : name;
    $("searchDrawer").classList.toggle("hidden", activeDrawer !== "search");
    $("infoDrawer").classList.toggle("hidden", activeDrawer !== "info");
    $("btnSearchDrawer").classList.toggle("active", activeDrawer === "search");
    $("btnInfoDrawer").classList.toggle("active", activeDrawer === "info");
    if (activeDrawer === "search") $("searchInput").focus();
    if (activeDrawer === "info") renderInfoDrawer();
  }

  let searchVisibleLimit = 100;

  function appendHighlighted(parent, text, rawQuery) {
    const src = String(text || "");
    const q = String(rawQuery || "").trim();
    if (!q) { parent.textContent = src; return; }
    const terms = q.split(/\s+/).filter(Boolean).map((t) => foldText(t)).filter(Boolean);
    if (!terms.length) { parent.textContent = src; return; }
    // Map each folded code unit back to its source string index so Unicode/Turkish letters align accurately.
    let folded = "";
    const mapIdx = [];
    for (let i = 0; i < src.length; i += 1) {
      const f = foldText(src[i]);
      for (let j = 0; j < f.length; j += 1) {
        folded += f[j];
        mapIdx.push(i);
      }
    }
    mapIdx.push(src.length);

    let fPos = 0;
    let srcCursor = 0;
    while (fPos < folded.length) {
      let bestPos = -1, bestLen = 0;
      for (const term of terms) {
        const p = folded.indexOf(term, fPos);
        if (p !== -1 && (bestPos === -1 || p < bestPos || (p === bestPos && term.length > bestLen))) {
          bestPos = p;
          bestLen = term.length;
        }
      }
      if (bestPos === -1 || bestLen <= 0) {
        if (srcCursor < src.length) parent.appendChild(document.createTextNode(src.slice(srcCursor)));
        break;
      }
      const sStart = mapIdx[bestPos];
      const sEnd = mapIdx[Math.min(bestPos + bestLen, folded.length)];
      if (sStart > srcCursor) parent.appendChild(document.createTextNode(src.slice(srcCursor, sStart)));
      const mk = document.createElement("mark");
      mk.textContent = src.slice(sStart, sEnd);
      parent.appendChild(mk);
      srcCursor = sEnd;
      fPos = bestPos + bestLen;
    }
  }

  function renderSearchList(q) {
    const list = $("searchResults");
    list.innerHTML = "";
    if (!searchHits.length) {
      list.innerHTML = '<div class="wa-empty-note">No messages found.</div>';
      return;
    }
    const slice = searchHits.slice(0, searchVisibleLimit);
    slice.forEach((m, idx) => {
      const row = document.createElement("div");
      row.className = "wa-search-hit" + (idx === searchIdx ? " active" : "");
      const top = document.createElement("div"); top.className = "wa-search-hit-top";
      top.innerHTML = "<span></span><span></span>";
      top.children[0].textContent = displaySenderName(m.from_me, m.sender_jid, activeJid);
      top.children[1].textContent = fmtDateTime(m.timestamp_ms);
      const body = document.createElement("div"); body.className = "wa-search-hit-body";
      appendHighlighted(body, m.body || m.media_caption || `[${m.message_type}]`, q);
      row.append(top, body);
      row.onclick = () => selectSearchHit(idx);
      list.appendChild(row);
    });
    if (searchLoadObserver) { searchLoadObserver.disconnect(); searchLoadObserver = null; }
    if (searchVisibleLimit < searchHits.length) {
      const btn = document.createElement("button");
      btn.className = "wa-load-more mono";
      btn.textContent = `Load more (${searchVisibleLimit.toLocaleString()} / ${searchHits.length.toLocaleString()})`;
      const loadMoreSearch = () => {
        const prevTop = list.scrollTop;
        searchVisibleLimit += 100;
        renderSearchList(q);
        list.scrollTop = prevTop;
      };
      btn.onclick = loadMoreSearch;
      list.appendChild(btn);
      if (typeof IntersectionObserver === "function") {
        searchLoadObserver = new IntersectionObserver((entries) => {
          if (entries.some((e) => e.isIntersecting)) loadMoreSearch();
        }, { root: list, rootMargin: "240px 0px" });
        searchLoadObserver.observe(btn);
      }
    }
  }

  function runSearch() {
    const q = $("searchInput").value.trim();
    const qFold = foldText(q);
    const qTerms = qFold ? qFold.split(/\s+/).filter(Boolean) : [];
    const sender = $("searchSender").value;
    const sortDir = $("searchSort") ? $("searchSort").value : "desc";
    const fromTs = parseLocalDateBound($("searchFrom").value, false);
    const toTs = parseLocalDateBound($("searchTo").value, true);

    if (!qTerms.length && !searchType && !sender && !fromTs && !toTs) {
      searchHits = []; searchIdx = -1; searchVisibleLimit = 100;
      $("searchMeta").textContent = "Type or choose a filter";
      $("searchResults").innerHTML = "";
      $("btnSearchPrev").disabled = true; $("btnSearchNext").disabled = true;
      return;
    }

    const msgs = currentMessages();
    const matches = [];
    const startIdx = sortDir === "asc" ? 0 : msgs.length - 1;
    const step = sortDir === "asc" ? 1 : -1;
    for (let i = startIdx; sortDir === "asc" ? i < msgs.length : i >= 0; i += step) {
      const m = msgs[i];
      const out = effectiveFromMe(m.from_me);
      if (sender === "me" && !out) continue;
      if (sender === "them" && out) continue;
      if (fromTs && m.timestamp_ms < fromTs) continue;
      if (toTs && m.timestamp_ms > toTs) continue;
      if (searchType === "starred" && !isStarred(m)) continue;
      if (searchType === "image" && !["image", "sticker"].includes(m.message_type)) continue;
      if (searchType === "video" && !["video", "gif"].includes(m.message_type)) continue;
      if (searchType === "audio" && m.message_type !== "audio") continue;
      if (searchType === "document" && m.message_type !== "document") continue;
      if (searchType === "link" && !/https?:\/\//i.test(`${m.body || ""} ${m.media_caption || ""}`)) continue;
      if (qTerms.length) {
        const hay = getMsgFold(m);
        let allOk = true;
        for (const t of qTerms) {
          if (!hay.includes(t)) { allOk = false; break; }
        }
        if (!allOk) continue;
      }
      matches.push(m);
    }

    searchHits = matches;
    searchIdx = -1;
    searchVisibleLimit = 100;
    $("searchMeta").textContent = `${matches.length.toLocaleString()} matches`;
    $("btnSearchPrev").disabled = matches.length === 0;
    $("btnSearchNext").disabled = matches.length === 0;
    renderSearchList(q);
  }

  function selectSearchHit(idx) {
    if (!searchHits.length) return;
    searchIdx = ((idx % searchHits.length) + searchHits.length) % searchHits.length;
    $("searchResults").querySelectorAll(".wa-search-hit").forEach((el, i) => el.classList.toggle("active", i === searchIdx));
    $("searchMeta").textContent = `${searchIdx + 1} / ${searchHits.length}`;
    jumpToId(searchHits[searchIdx].id);
  }

  function fmtHoursMins(ms) {
    if (!ms || ms <= 0) return "0m";
    const mins = Math.round(ms / 60000);
    const h = Math.floor(mins / 60), m = mins % 60;
    if (h <= 0) return `${m}m`;
    return m > 0 ? `${h.toLocaleString()}h ${m}m` : `${h.toLocaleString()}h`;
  }

  function renderInfoDrawer() {
    const chat = data.chats.find((c) => c.jid === activeJid);
    const msgs = currentMessages();
    const title = chat ? chat.title : activeJid;
    $("infoAvatar").textContent = avatarInitials(title);
    $("infoAvatar").style.background = avatarColor(activeJid);
    $("infoTitle").textContent = title;
    $("infoPhone").textContent = activeJid || "";

    const st = getChatMeta(activeJid).stats;
    const sent = perspectiveFlipped ? st.rawRecv : st.rawSent;
    const recv = perspectiveFlipped ? st.rawSent : st.rawRecv;
    let starred = 0;
    for (const m of msgs) {
      if (isStarred(m)) starred += 1;
    }
    const spanDays = st.firstTs && st.lastTs >= st.firstTs ? Math.max(1, Math.floor((st.lastTs - st.firstTs) / 86400000) + 1) : st.activeDays;
    const avgDay = st.activeDays ? (st.total / st.activeDays).toFixed(1) : "0";

    const cards = [
      { k: "Messages", v: st.total.toLocaleString(), s: `${sent.toLocaleString()} sent · ${recv.toLocaleString()} recv` },
      { k: "Days talked", v: `${st.activeDays.toLocaleString()} / ${spanDays.toLocaleString()} d`, s: `${avgDay} msgs / active day` },
      { k: "Voice notes", v: fmtHoursMins(st.audioMs), s: `${st.audios.toLocaleString()} audio clips` },
      { k: "Photos & Videos", v: `${st.photos.toLocaleString()} / ${st.videos.toLocaleString()}`, s: `${st.stickers.toLocaleString()} stickers · ${st.docs.toLocaleString()} docs` },
      { k: "Media storage", v: fmtBytes(st.totalMediaBytes), s: `${st.uniqueCount.toLocaleString()} unique files` },
      { k: "First → Latest", v: st.firstTs ? fmtDate(st.firstTs) : "-", s: st.lastTs ? `to ${fmtDate(st.lastTs)}` : "" },
    ];
    if (st.busiest) {
      cards.push({ k: "Busiest day", v: st.busiest.day, s: `${st.busiest.count.toLocaleString()} msgs (click to jump)`, fn: () => jumpToId(st.busiest.firstId) });
    }
    if (starred > 0 || st.missing > 0) {
      cards.push({ k: "Starred / Missing", v: `${starred.toLocaleString()} ★ · ${st.missing.toLocaleString()} miss`, s: "Saved offline" });
    }
    const grid = $("infoStats");
    grid.innerHTML = "";
    for (const c of cards) {
      const box = document.createElement("div");
      box.className = "wa-stat-item" + (c.fn ? " clickable" : "");
      const kEl = document.createElement("div"); kEl.className = "wa-stat-key"; kEl.textContent = c.k;
      const vEl = document.createElement("div"); vEl.className = "wa-stat-val"; vEl.textContent = c.v;
      const sEl = document.createElement("div"); sEl.className = "wa-stat-sub"; sEl.textContent = c.s || "";
      box.append(kEl, vEl, sEl);
      if (c.fn) box.onclick = c.fn;
      grid.appendChild(box);
    }
    renderInfoTab(infoTab);
  }

  function renderInfoTab(tab, resetLimit = true) {
    if (infoMediaObserver && (resetLimit || tab !== "media")) {
      infoMediaObserver.disconnect();
      infoMediaObserver = null;
    }
    if (infoLoadObserver) {
      infoLoadObserver.disconnect();
      infoLoadObserver = null;
    }
    infoTab = tab;
    if (resetLimit) {
      infoLimit = 90;
      infoMediaRendered = 0;
    }
    document.querySelectorAll("[data-itab]").forEach((b) => b.classList.toggle("active", b.dataset.itab === tab));
    const body = $("infoTabBody");
    const infoScroll = document.querySelector("#infoDrawer .wa-info-scroll");
    const msgs = currentMessages();

    function addMoreBtn(total) {
      const existing = body.querySelector(".wa-load-more");
      if (existing) existing.remove();
      if (infoLoadObserver) {
        infoLoadObserver.disconnect();
        infoLoadObserver = null;
      }
      if (infoLimit < total) {
        const btn = document.createElement("button");
        btn.className = "wa-load-more mono";
        btn.textContent = `Load more (${infoLimit.toLocaleString()} / ${total.toLocaleString()})`;
        const triggerMore = () => {
          const prevTop = infoScroll ? infoScroll.scrollTop : 0;
          infoLimit += 90;
          renderInfoTab(tab, false);
          if (infoScroll && tab !== "media") infoScroll.scrollTop = prevTop;
        };
        btn.onclick = triggerMore;
        body.appendChild(btn);
        if (typeof IntersectionObserver === "function") {
          infoLoadObserver = new IntersectionObserver((entries) => {
            if (entries.some((e) => e.isIntersecting)) triggerMore();
          }, { root: infoScroll || null, rootMargin: "320px 0px" });
          infoLoadObserver.observe(btn);
        }
      }
    }

    if (tab === "media") {
      const allItems = msgs.filter((m) => hasMedia(m) && ["image", "video", "gif"].includes(m.message_type)).reverse();
      if (!allItems.length) { body.innerHTML = '<div class="wa-empty-note">No photos or videos.</div>'; return; }
      let grid = resetLimit ? null : body.querySelector(".wa-media-grid");
      if (!grid) {
        body.innerHTML = "";
        grid = document.createElement("div");
        grid.className = "wa-media-grid";
        body.appendChild(grid);
        infoMediaRendered = 0;
      }
      if (!infoMediaObserver && typeof IntersectionObserver === "function") {
        infoMediaObserver = new IntersectionObserver((entries) => {
          for (const entry of entries) {
            if (!entry.isIntersecting) continue;
            const el = entry.target;
            if (!el.getAttribute("src") && (el.dataset.sha || el.dataset.file)) {
              const u = mediaSrc(el.dataset.sha || "", el.dataset.file || "");
              if (u) {
                if (el.tagName === "VIDEO") {
                  const isBlob = u.startsWith("blob:");
                  el.src = isBlob ? u : u + "#t=0.1";
                  if (isBlob) {
                    el.addEventListener("loadedmetadata", () => { try { if (el.duration > 0.2) el.currentTime = 0.1; } catch {} }, { once: true });
                  }
                } else {
                  el.src = u;
                }
              }
            }
            infoMediaObserver.unobserve(el);
          }
        }, { root: infoScroll || null, rootMargin: "400px 0px" });
      }
      const nextSlice = allItems.slice(infoMediaRendered, infoLimit);
      const frag = document.createDocumentFragment();
      for (const m of nextSlice) {
        const tile = document.createElement("div"); tile.className = "wa-media-tile";
        const isImg = (m.media_mime_type || "").startsWith("image/") || m.message_type === "image";
        if (isImg) {
          const img = document.createElement("img");
          img.className = "media-loading";
          img.decoding = "async";
          img.onload = () => img.classList.remove("media-loading");
          let retries = 0;
          img.onerror = () => {
            if (retries < 2) {
              retries += 1;
              if (runtimeMode === "file-packed" && m.media_sha256) blobUrlCache.delete(m.media_sha256);
              setTimeout(() => {
                const fresh = mediaSrc(m.media_sha256, m.media_file);
                if (fresh) img.src = fresh.startsWith("blob:") ? fresh : `${fresh}${fresh.includes("?") ? "&" : "?"}_r=${retries}`;
              }, retries * 400);
            } else {
              img.classList.remove("media-loading");
            }
          };
          if (infoMediaObserver) {
            if (m.media_sha256) img.dataset.sha = m.media_sha256;
            if (m.media_file) img.dataset.file = m.media_file;
            infoMediaObserver.observe(img);
          } else {
            img.src = mediaSrc(m.media_sha256, m.media_file);
          }
          tile.appendChild(img);
          tile.onclick = () => {
            const fullImages = buildChatImageList(currentMessages());
            openLightbox(fullImages, Math.max(0, fullImages.findIndex((x) => x.id === m.id)));
          };
        } else {
          const vid = document.createElement("video");
          vid.preload = "metadata"; vid.muted = true; vid.playsInline = true;
          if (infoMediaObserver) {
            if (m.media_sha256) vid.dataset.sha = m.media_sha256;
            if (m.media_file) vid.dataset.file = m.media_file;
            infoMediaObserver.observe(vid);
          } else {
            const u = mediaSrc(m.media_sha256, m.media_file);
            const isBlob = u.startsWith("blob:");
            vid.src = isBlob ? u : u + "#t=0.1";
          }
          const pi = document.createElement("span"); pi.className = "wa-media-play-icon";
          pi.innerHTML = '<svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>';
          const badge = document.createElement("span"); badge.className = "wa-media-tile-badge";
          badge.textContent = m.message_type === "gif" ? "GIF" : fmtDur(m.media_duration_ms);
          tile.append(vid, pi, badge);
          tile.onclick = () => jumpToId(m.id);
        }
        frag.appendChild(tile);
      }
      grid.appendChild(frag);
      infoMediaRendered = Math.min(infoLimit, allItems.length);
      addMoreBtn(allItems.length);
    } else if (tab === "starred") {
      body.innerHTML = "";
      const bar = document.createElement("div"); bar.className = "wa-fav-bar";
      const lbl = document.createElement("span"); lbl.className = "wa-sub mono";
      lbl.textContent = canWriteFavorites ? "Auto-saved to media/favorites.json" : "Browser storage (read-only)";
      const acts = document.createElement("div"); acts.className = "wa-fav-bar-actions";
      const btnSave = document.createElement("button"); btnSave.className = "btn btn-sm btn-ghost"; btnSave.textContent = "Save JSON";
      btnSave.onclick = downloadFavoritesJson;
      const btnLoad = document.createElement("button"); btnLoad.className = "btn btn-sm btn-ghost"; btnLoad.textContent = "Load JSON";
      btnLoad.onclick = () => $("inputFavFile").click();
      acts.append(btnSave, btnLoad);
      bar.append(lbl, acts);
      body.appendChild(bar);

      const allItems = msgs.filter((m) => isStarred(m)).reverse();
      const items = allItems.slice(0, infoLimit);
      if (!items.length) {
        const empty = document.createElement("div"); empty.className = "wa-empty-note";
        empty.textContent = "No starred messages yet. Hover any message and click the star icon to save favorites.";
        body.appendChild(empty);
        return;
      }
      const list = document.createElement("div"); list.className = "wa-info-list";
      for (const m of items) {
        const r = document.createElement("div"); r.className = "wa-info-list-row";
        const top = document.createElement("div"); top.className = "wa-search-hit-top";
        top.innerHTML = "<span></span><span></span>";
        top.children[0].textContent = displaySenderName(m.from_me, m.sender_jid, activeJid);
        top.children[1].textContent = fmtDateTime(m.timestamp_ms);
        const b = document.createElement("div"); b.className = "wa-search-hit-body";
        b.textContent = m.body || m.media_caption || `[${m.message_type}]`;
        r.append(top, b);
        r.onclick = () => jumpToId(m.id);
        list.appendChild(r);
      }
      body.appendChild(list);
      addMoreBtn(allItems.length);
    } else if (tab === "docs") {
      body.innerHTML = "";
      const allItems = msgs.filter((m) => hasMedia(m) && m.message_type === "document").reverse();
      const items = allItems.slice(0, infoLimit);
      if (!items.length) { body.innerHTML = '<div class="wa-empty-note">No documents.</div>'; return; }
      const list = document.createElement("div"); list.className = "wa-info-list";
      for (const m of items) {
        const r = document.createElement("div"); r.className = "wa-info-list-row";
        r.innerHTML = '<div class="doc-name"></div><div class="wa-sub mono"></div>';
        r.children[0].textContent = m.media_original_name || m.media_file;
        r.children[1].textContent = `${fmtBytes(m.media_byte_size)} · ${fmtDate(m.timestamp_ms)}`;
        r.onclick = () => jumpToId(m.id);
        list.appendChild(r);
      }
      body.appendChild(list);
      addMoreBtn(allItems.length);
    } else if (tab === "links") {
      body.innerHTML = "";
      const urlRe = /https?:\/\/[^\s<"]+/i;
      const allItems = msgs.filter((m) => urlRe.test(`${m.body || ""} ${m.media_caption || ""}`)).reverse();
      const items = allItems.slice(0, infoLimit);
      if (!items.length) { body.innerHTML = '<div class="wa-empty-note">No links shared.</div>'; return; }
      const list = document.createElement("div"); list.className = "wa-info-list";
      for (const m of items) {
        const url = (`${m.body || ""} ${m.media_caption || ""}`).match(urlRe)[0];
        const r = document.createElement("div"); r.className = "wa-info-list-row";
        const a = document.createElement("a"); a.href = url; a.textContent = url; a.target = "_blank"; a.rel = "noopener noreferrer";
        a.onclick = (e) => e.stopPropagation();
        const sub = document.createElement("div"); sub.className = "wa-sub mono"; sub.textContent = fmtDateTime(m.timestamp_ms);
        r.append(a, sub); r.onclick = () => jumpToId(m.id);
        list.appendChild(r);
      }
      body.appendChild(list);
      addMoreBtn(allItems.length);
    } else {
      body.innerHTML = "";
      const allItems = msgs.filter((m) => m.missing_media_path).reverse();
      const items = allItems.slice(0, infoLimit);
      if (!items.length) { body.innerHTML = '<div class="wa-empty-note">No missing media.</div>'; return; }
      const list = document.createElement("div"); list.className = "wa-info-list";
      for (const m of items) {
        const r = document.createElement("div"); r.className = "wa-info-list-row";
        r.innerHTML = '<div class="mono" style="color:#e6a84c"></div><div class="wa-sub mono"></div>';
        r.children[0].textContent = m.missing_media_path;
        r.children[1].textContent = `${m.message_type} · ${fmtDateTime(m.timestamp_ms)}`;
        r.onclick = () => jumpToId(m.id);
        list.appendChild(r);
      }
      body.appendChild(list);
      addMoreBtn(allItems.length);
    }
  }

  function renderLightbox() {
    const it = lbItems[lbIdx];
    if (!it) return;
    $("lbImg").src = mediaSrc(it.sha, it.file);
    $("lbDownload").href = mediaSrc(it.sha, it.file, true);
    $("lbDownload").download = it.name || "photo";
    $("lbTitle").textContent = it.sender || "Photo";
    $("lbMeta").textContent = `${fmtDateTime(it.ts)} · ${fmtBytes(it.size)} · ${lbIdx + 1}/${lbItems.length}`;
    $("btnLbPrev").disabled = lbIdx <= 0;
    $("btnLbNext").disabled = lbIdx >= lbItems.length - 1;
    $("lbCaption").textContent = it.caption || "";
    $("lbCaption").classList.toggle("hidden", !it.caption);
  }
  function openLightbox(items, idx) {
    if (!items.length) return;
    lbItems = items; lbIdx = idx;
    renderLightbox();
    $("lightbox").classList.remove("hidden");
  }
  function closeLightbox() { $("lightbox").classList.add("hidden"); $("lbImg").src = ""; }

  function runSidebarUnifiedSearch() {
    renderChats();
    const q = $("chatFilter").value.trim();
    const qFold = foldText(q);
    const qTerms = qFold ? qFold.split(/\s+/).filter(Boolean) : [];
    const box = $("sidebarMsgResults");
    if (!qTerms.length) { box.classList.add("hidden"); box.innerHTML = ""; return; }
    box.classList.remove("hidden");
    const hits = [];
    for (let i = data.messages.length - 1; i >= 0; i -= 1) {
      const m = data.messages[i];
      const hay = getMsgFold(m);
      let ok = true;
      for (const t of qTerms) {
        if (!hay.includes(t)) { ok = false; break; }
      }
      if (ok) {
        hits.push(m);
        if (hits.length >= 60) break;
      }
    }
    box.innerHTML = "";
    const hdr = document.createElement("div"); hdr.className = "wa-sidebar-section-label";
    hdr.textContent = `Messages (${hits.length}${hits.length === 60 ? "+" : ""})`;
    box.appendChild(hdr);
    if (!hits.length) { box.innerHTML += '<div class="wa-empty-note">No matching messages.</div>'; return; }
    for (const m of hits) {
      const row = document.createElement("div"); row.className = "wa-search-hit";
      const top = document.createElement("div"); top.className = "wa-search-hit-top";
      top.innerHTML = "<span></span><span></span>";
      top.children[0].textContent = displaySenderName(m.from_me, m.sender_jid, m.chat_jid);
      top.children[1].textContent = fmtDateTime(m.timestamp_ms);
      const b = document.createElement("div"); b.className = "wa-search-hit-body";
      appendHighlighted(b, m.body || m.media_caption || `[${m.message_type}]`, q);
      row.append(top, b);
      row.onclick = () => { if (m.chat_jid !== activeJid) selectChat(m.chat_jid); jumpToId(m.id); };
      box.appendChild(row);
    }
  }

  // Wiring
  const sidebarEl = document.querySelector(".wa-sidebar");
  const applySidebarState = (collapsed) => {
    if (!sidebarEl) return;
    sidebarEl.classList.toggle("collapsed", collapsed);
    $("btnToggleSidebar").classList.toggle("active", collapsed);
    $("btnToggleSidebar").title = collapsed ? "Show chat list sidebar" : "Hide chat list sidebar";
  };
  try { applySidebarState(localStorage.getItem("wa_vault_sidebar_collapsed") === "1"); } catch {}
  $("btnToggleSidebar").onclick = () => {
    if (!sidebarEl) return;
    const next = !sidebarEl.classList.contains("collapsed");
    applySidebarState(next);
    try { localStorage.setItem("wa_vault_sidebar_collapsed", next ? "1" : "0"); } catch {}
  };

  let sideTimer = null;
  $("chatFilter").oninput = () => { clearTimeout(sideTimer); sideTimer = setTimeout(runSidebarUnifiedSearch, 180); };
  $("btnSwapPerspective").onclick = () => {
    perspectiveFlipped = !perspectiveFlipped;
    try { localStorage.setItem(storeNs + "_flipped", perspectiveFlipped ? "1" : "0"); } catch {}
    updateHeaderSubtitle();
    renderWindow(null, "anchor");
    if (activeDrawer === "search") runSearch();
    if (activeDrawer === "info") renderInfoDrawer();
    if ($("chatFilter").value.trim()) runSidebarUnifiedSearch();
  };
  $("btnOpenStarred").onclick = () => {
    infoTab = "starred";
    if (activeDrawer !== "info") setDrawer("info");
    else renderInfoTab("starred", true);
  };
  $("btnSearchDrawer").onclick = () => setDrawer("search");
  $("btnDockSearch").onclick = () => { if (activeDrawer !== "search") setDrawer("search"); else $("searchInput").focus(); };
  $("btnInfoDrawer").onclick = () => setDrawer("info");
  $("chatHeaderIdentity").onclick = () => setDrawer("info");
  $("btnCloseSearch").onclick = () => setDrawer(null);
  $("btnCloseInfo").onclick = () => setDrawer(null);

  $("btnJumpFirst").onclick = () => {
    const msgs = currentMessages();
    winStart = 0; winEnd = Math.min(msgs.length, WINDOW_SIZE);
    renderWindow(null, "top");
    $("timeline").scrollTop = 0;
  };
  $("btnJumpLatest").onclick = () => {
    const msgs = currentMessages();
    winEnd = msgs.length; winStart = Math.max(0, winEnd - WINDOW_SIZE);
    renderWindow(null, "bottom");
  };
  $("btnJumpRandom").onclick = () => {
    const msgs = currentMessages();
    if (!msgs.length) return;
    const pick = msgs[Math.floor(Math.random() * msgs.length)];
    jumpToId(pick.id);
  };
  const MONTH_SHORT = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
  function fmtCompactCount(n) { return n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n); }
  function renderMonthPop() {
    const list = $("waMonthList");
    const countEl = $("monthPopCount");
    list.innerHTML = "";
    const months = activeJid ? getChatMeta(activeJid).months : [];
    if (!months.length) {
      countEl.textContent = "0 months";
      list.innerHTML = '<div class="wa-empty-note">No dated messages in this chat.</div>';
      return;
    }
    countEl.textContent = `${months.length} months`;
    const byYear = new Map();
    for (const item of months) {
      const [yr, mo] = item.ym.split("-");
      if (!byYear.has(yr)) byYear.set(yr, []);
      byYear.get(yr).push({ ...item, moIdx: Number(mo) - 1 });
    }
    for (const [yr, items] of byYear.entries()) {
      const grp = document.createElement("div");
      const hdr = document.createElement("div");
      hdr.className = "wa-month-year-label mono";
      hdr.textContent = yr;
      const grid = document.createElement("div");
      grid.className = "wa-month-grid";
      for (const item of items) {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "wa-month-pill";
        b.title = `${item.ym} · ${item.count.toLocaleString()} messages`;
        const nm = document.createElement("span"); nm.className = "wa-month-pill-name"; nm.textContent = MONTH_SHORT[item.moIdx] || item.ym;
        const cnt = document.createElement("span"); cnt.className = "wa-month-pill-count mono"; cnt.textContent = `${fmtCompactCount(item.count)} msgs`;
        b.append(nm, cnt);
        b.onclick = () => {
          $("waMonthPop").classList.add("hidden");
          const hit = currentMessages().find((m) => m.timestamp_ms >= item.firstTs);
          if (hit) jumpToId(hit.id);
        };
        grid.appendChild(b);
      }
      grp.append(hdr, grid);
      list.appendChild(grp);
    }
  }
  $("btnOpenMonths").onclick = (e) => {
    e.stopPropagation();
    $("waCalPop").classList.add("hidden");
    const pop = $("waMonthPop");
    const open = pop.classList.contains("hidden");
    pop.classList.toggle("hidden", !open);
    if (open) renderMonthPop();
  };
  $("btnScrollBottom").onclick = () => {
    const msgs = currentMessages();
    if (winEnd < msgs.length) {
      winEnd = msgs.length; winStart = Math.max(0, winEnd - WINDOW_SIZE);
      renderWindow(null, "bottom");
    } else {
      $("timeline").scrollTo({ top: $("timeline").scrollHeight, behavior: "smooth" });
    }
  };
  let scrollPending = false;
  $("timeline").addEventListener("scroll", () => {
    if (scrollPending) return;
    scrollPending = true;
    requestAnimationFrame(() => {
      scrollPending = false;
      const tl = $("timeline");
      const total = currentMessages().length;
      updateScrollBtn();
      if (tl.scrollTop < 350 && winStart > 0) {
        winStart = Math.max(0, winStart - WINDOW_SIZE);
        if (winEnd - winStart > MAX_WINDOW) winEnd = winStart + MAX_WINDOW;
        renderWindow(null, "prepend");
      } else if (tl.scrollHeight - tl.scrollTop - tl.clientHeight < 350 && winEnd < total) {
        winEnd = Math.min(total, winEnd + WINDOW_SIZE);
        if (winEnd - winStart > MAX_WINDOW) winStart = winEnd - MAX_WINDOW;
        renderWindow(null, "anchor");
      }
    });
  });

  const CAL_MONTHS = ["January","February","March","April","May","June","July","August","September","October","November","December"];
  function renderCal(targetYm) {
    if (!calMaxYm) return;
    let ym = targetYm || calYm || calMaxYm;
    if (ym < calMinYm) ym = calMinYm;
    if (ym > calMaxYm) ym = calMaxYm;
    calYm = ym;
    const [y, m] = ym.split("-").map(Number);
    const minY = Number(calMinYm.slice(0, 4)), maxY = Number(calMaxYm.slice(0, 4));
    const ySel = $("calYearSel"); ySel.innerHTML = "";
    for (let yr = maxY; yr >= minY; yr -= 1) {
      const o = document.createElement("option"); o.value = String(yr); o.textContent = String(yr);
      if (yr === y) o.selected = true; ySel.appendChild(o);
    }
    const mSel = $("calMonthSel"); mSel.innerHTML = "";
    for (let mo = 1; mo <= 12; mo += 1) {
      const c = `${y}-${String(mo).padStart(2, "0")}`;
      if (c < calMinYm || c > calMaxYm) continue;
      const o = document.createElement("option"); o.value = String(mo).padStart(2, "0"); o.textContent = CAL_MONTHS[mo - 1];
      if (mo === m) o.selected = true; mSel.appendChild(o);
    }
    $("btnCalPrev").disabled = ym <= calMinYm;
    $("btnCalNext").disabled = ym >= calMaxYm;
    $("calRangeTxt").textContent = `${calMinYm} .. ${calMaxYm}`;
    const grid = $("waCalGrid"); grid.innerHTML = "";
    const firstWd = (new Date(Date.UTC(y, m - 1, 1)).getUTCDay() + 6) % 7;
    const days = new Date(Date.UTC(y, m, 0)).getUTCDate();
    for (let p = 0; p < firstWd; p += 1) grid.appendChild(document.createElement("div"));
    for (let d = 1; d <= days; d += 1) {
      const iso = `${ym}-${String(d).padStart(2, "0")}`;
      const info = calDaysMap.get(iso);
      const b = document.createElement("button"); b.type = "button";
      b.className = "wa-cal-day" + (info ? " has-msgs" : "");
      b.innerHTML = `<span>${d}</span>`;
      if (info) {
        const dot = document.createElement("span"); dot.className = "wa-cal-dot"; b.appendChild(dot);
        b.title = `${iso} · ${info.count.toLocaleString()} messages`;
        b.onclick = () => { $("waCalPop").classList.add("hidden"); jumpToId(info.firstId); };
      } else { b.disabled = true; }
      grid.appendChild(b);
    }
  }
  $("btnOpenCal").onclick = (e) => {
    e.stopPropagation();
    $("waMonthPop").classList.add("hidden");
    const pop = $("waCalPop"); const open = pop.classList.contains("hidden");
    pop.classList.toggle("hidden", !open);
    if (open) renderCal();
  };
  $("btnCalPrev").onclick = () => { const [y, m] = calYm.split("-").map(Number); const d = new Date(Date.UTC(y, m - 2, 1)); renderCal(`${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, "0")}`); };
  $("btnCalNext").onclick = () => { const [y, m] = calYm.split("-").map(Number); const d = new Date(Date.UTC(y, m, 1)); renderCal(`${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, "0")}`); };
  $("calYearSel").onchange = () => renderCal(`${$("calYearSel").value}-${$("calMonthSel").value || "01"}`);
  $("calMonthSel").onchange = () => renderCal(`${$("calYearSel").value}-${$("calMonthSel").value}`);
  $("btnCalFirst").onclick = () => { $("waCalPop").classList.add("hidden"); $("btnJumpFirst").click(); };
  $("btnCalLast").onclick = () => { $("waCalPop").classList.add("hidden"); $("btnJumpLatest").click(); };
  document.addEventListener("click", (e) => {
    if (!$("waCalPop").classList.contains("hidden") && !e.target.closest(".wa-cal-anchor")) $("waCalPop").classList.add("hidden");
    if (!$("waMonthPop").classList.contains("hidden") && !e.target.closest(".wa-month-anchor")) $("waMonthPop").classList.add("hidden");
  });

  let sTimer = null;
  $("searchInput").oninput = () => { clearTimeout(sTimer); sTimer = setTimeout(runSearch, 180); };
  $("searchInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && searchHits.length) {
      e.preventDefault();
      selectSearchHit(e.shiftKey ? searchIdx - 1 : searchIdx + 1);
    }
  });
  $("searchSender").onchange = runSearch;
  if ($("searchSort")) $("searchSort").onchange = runSearch;
  $("searchFrom").onchange = runSearch;
  $("searchTo").onchange = runSearch;
  $("btnSearchDates").onclick = () => $("searchDateRow").classList.toggle("hidden");
  $("btnSearchPrev").onclick = () => selectSearchHit(searchIdx - 1);
  $("btnSearchNext").onclick = () => selectSearchHit(searchIdx + 1);
  document.querySelectorAll("[data-stype]").forEach((b) => {
    b.onclick = () => {
      document.querySelectorAll("[data-stype]").forEach((x) => x.classList.remove("active"));
      b.classList.add("active"); searchType = b.dataset.stype || ""; runSearch();
    };
  });
  document.querySelectorAll("[data-itab]").forEach((b) => { b.onclick = () => renderInfoTab(b.dataset.itab); });

  $("btnLbClose").onclick = closeLightbox;
  $("btnLbPrev").onclick = () => { if (lbIdx > 0) { lbIdx -= 1; renderLightbox(); } };
  $("btnLbNext").onclick = () => { if (lbIdx < lbItems.length - 1) { lbIdx += 1; renderLightbox(); } };
  $("btnLbJump").onclick = () => { const it = lbItems[lbIdx]; closeLightbox(); if (it) jumpToId(it.id); };
  $("lightbox").onclick = (e) => { if (e.target === $("lightbox") || e.target.classList.contains("lightbox-stage")) closeLightbox(); };

  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "f") {
      e.preventDefault();
      if (activeDrawer !== "search") setDrawer("search"); else $("searchInput").focus();
      return;
    }
    if (!$("lightbox").classList.contains("hidden")) {
      if (e.key === "ArrowLeft") $("btnLbPrev").click();
      if (e.key === "ArrowRight") $("btnLbNext").click();
      if (e.key === "Escape") closeLightbox();
      return;
    }
    if (!$("waMonthPop").classList.contains("hidden")) {
      if (e.key === "Escape") $("waMonthPop").classList.add("hidden");
      return;
    }
    if (!$("waCalPop").classList.contains("hidden")) {
      if (e.key === "Escape") $("waCalPop").classList.add("hidden");
      return;
    }
    if (!$("extractModal").classList.contains("hidden")) {
      if (e.key === "Escape") $("extractModal").classList.add("hidden");
      return;
    }
    if (e.key === "Escape" && activeDrawer) setDrawer(null);
  });

  function pollExtractStatus() {
    const poll = async () => {
      try {
        const res = await fetch("/api/portable/extract/status");
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const st = await res.json();
        const pct = st.total ? Math.round((st.current / st.total) * 100) : 100;
        $("extractProgressWrap").classList.remove("hidden");
        $("extractProgressBar").style.width = `${pct}%`;
        $("extractProgressLbl").textContent = `${st.current.toLocaleString()} / ${st.total.toLocaleString()} (${pct}%) · ${st.detail || ""}`;
        if (st.error) {
          $("extractHint").textContent = `Error: ${st.error}`;
          $("btnExtractRun").disabled = false;
          return;
        }
        if (st.running) {
          $("btnExtractRun").disabled = true;
          setTimeout(poll, 350);
        } else {
          $("extractHint").textContent = `Done: ${st.extracted.toLocaleString()} extracted, ${st.skipped.toLocaleString()} skipped -> ${st.output_dir}`;
          $("btnExtractRun").disabled = false;
        }
      } catch (err) {
        $("extractHint").textContent = `Status check failed: ${err.message}`;
        $("btnExtractRun").disabled = false;
      }
    };
    poll();
  }

  function openExtractModal() {
    const grid = $("extractKindGrid");
    grid.innerHTML = "";
    const counts = { photos: 0, videos: 0, audio: 0, stickers: 0, documents: 0 };
    const sizes = { photos: 0, videos: 0, audio: 0, stickers: 0, documents: 0 };
    for (const entry of Object.values(mediaIndex || {})) {
      const k = counts[entry.kind] !== undefined ? entry.kind : "documents";
      counts[k] += 1;
      sizes[k] += Number(entry.size || 0);
    }
    for (const [k, label] of Object.entries(KIND_LABELS)) {
      if (!counts[k]) continue;
      const row = document.createElement("label");
      row.className = "pack-extract-row";
      row.innerHTML = `<span class="pack-extract-row-left"><input type="checkbox" value="${k}" checked><span>${label}</span></span><span class="wa-sub mono">${counts[k].toLocaleString()} · ${fmtBytes(sizes[k])}</span>`;
      grid.appendChild(row);
    }
    $("extractProgressWrap").classList.add("hidden");
    $("extractHint").textContent = runtimeMode === "http-packed"
      ? "Files will be extracted directly into your USB media folder (existing files are skipped)."
      : "Your browser will ask you to pick a destination folder (e.g. your media/ folder).";
    $("btnExtractRun").disabled = false;
    $("extractModal").classList.remove("hidden");
    if (runtimeMode === "http-packed") {
      fetch("/api/portable/extract/status").then((r) => r.ok ? r.json() : null).then((st) => {
        if (st && st.running) pollExtractStatus();
      }).catch(() => {});
    }
  }

  async function runExtraction() {
    const kinds = [...$("extractKindGrid").querySelectorAll("input:checked")].map((i) => i.value);
    if (!kinds.length) {
      $("extractHint").textContent = "Select at least one category.";
      return;
    }
    const organize = $("extractOrganize").checked;
    $("btnExtractRun").disabled = true;
    $("extractProgressWrap").classList.remove("hidden");
    $("extractProgressBar").style.width = "0%";

    if (runtimeMode === "http-packed") {
      try {
        const res = await fetch("/api/portable/extract", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ kinds, organize }),
        });
        const initSt = await res.json();
        if (!res.ok) throw new Error(initSt.error || "Extraction failed");
        pollExtractStatus();
      } catch (err) {
        $("extractHint").textContent = `Error: ${err.message}`;
        $("btnExtractRun").disabled = false;
      }
      return;
    }

    if (runtimeMode === "file-packed" && packFile) {
      if (typeof window.showDirectoryPicker !== "function") {
        $("extractHint").textContent = "Your browser does not support folder writing from file://. Open with Open-Chat.exe or Chrome/Edge.";
        $("btnExtractRun").disabled = false;
        return;
      }
      try {
        const rootHandle = await window.showDirectoryPicker({ mode: "readwrite" });
        const allowed = new Set(kinds);
        const items = Object.entries(mediaIndex).filter(([, e]) => allowed.has(e.kind || "documents"));
        let done = 0;
        const subHandles = new Map();
        const usedByDir = new Map();
        for (const [sha, entry] of items) {
          let dirHandle = rootHandle;
          const dirKey = organize ? (entry.kind || "documents") : "__root__";
          if (!usedByDir.has(dirKey)) usedByDir.set(dirKey, new Set());
          const used = usedByDir.get(dirKey);
          const hashFn = entry.filename || `${sha.slice(0, 20)}.bin`;
          let fname = hashFn;
          if (organize) {
            const k = entry.kind || "documents";
            if (!subHandles.has(k)) subHandles.set(k, await rootHandle.getDirectoryHandle(k, { create: true }));
            dirHandle = subHandles.get(k);
            if (entry.name) {
              const clean = String(entry.name).replace(/[<>:"/\\|?*\x00-\x1f]+/g, "_").replace(/^[ .]+|[ .]+$/g, "");
              if (clean) {
                const expDot = hashFn.lastIndexOf(".");
                const expExt = expDot > 0 ? hashFn.slice(expDot) : "";
                const curDot = clean.lastIndexOf(".");
                const stem = curDot > 0 ? clean.slice(0, curDot) : clean;
                const curExt = curDot > 0 ? clean.slice(curDot) : "";
                fname = (expExt && curExt.toLowerCase() !== expExt.toLowerCase()) ? `${stem}${expExt}` : clean;
              }
            }
            if (used.has(fname.toLowerCase())) {
              const d = fname.lastIndexOf(".");
              fname = d > 0 ? `${fname.slice(0, d)}_${sha.slice(0, 8)}${fname.slice(d)}` : `${fname}_${sha.slice(0, 8)}`;
            }
          }
          used.add(fname.toLowerCase());
          const fh = await dirHandle.getFileHandle(fname, { create: true });
          const wr = await fh.createWritable();
          await wr.write(packFile.slice(entry.offset, entry.offset + entry.size));
          await wr.close();
          done += 1;
          if (done % 5 === 0 || done === items.length) {
            const pct = Math.round((done / items.length) * 100);
            $("extractProgressBar").style.width = `${pct}%`;
            $("extractProgressLbl").textContent = `${done.toLocaleString()} / ${items.length.toLocaleString()} (${pct}%) · ${fname}`;
          }
        }
        $("extractHint").textContent = `Done: ${done.toLocaleString()} files extracted!`;
      } catch (err) {
        if (err.name !== "AbortError") $("extractHint").textContent = `Error: ${err.message}`;
      } finally {
        $("btnExtractRun").disabled = false;
      }
    }
  }

  async function parsePackFile(file) {
    $("packDropStatus").textContent = "Reading WAVPACK1 header...";
    const hdrBuf = await file.slice(0, 24).arrayBuffer();
    if (hdrBuf.byteLength < 24) throw new Error("File is too small to be a valid archive.pack.");
    const magic = new TextDecoder().decode(hdrBuf.slice(0, 8));
    if (magic !== "WAVPACK1") throw new Error("Not a valid WAVPACK1 archive.pack file.");
    const dv = new DataView(hdrBuf);
    const idxOff = Number(dv.getBigUint64(8, true));
    const idxLen = Number(dv.getBigUint64(16, true));
    if (!Number.isSafeInteger(idxOff) || !Number.isSafeInteger(idxLen) || idxOff < 24 || idxLen <= 0 || idxOff + idxLen > file.size) {
      throw new Error("Corrupt archive.pack: index bounds exceed file size.");
    }
    $("packDropStatus").textContent = `Loading index (${fmtBytes(idxLen)})...`;
    const idxText = await file.slice(idxOff, idxOff + idxLen).text();
    const parsed = JSON.parse(idxText);
    packFile = file;
    runtimeMode = "file-packed";
    canWriteFavorites = false;
    await initArchiveData(parsed);
    $("packOverlay").classList.add("hidden");
  }

  async function initArchiveData(loadedData) {
    data = loadedData;
    mediaIndex = data.media_index || {};
    byChat.clear();
    chatCache.clear();
    for (const m of data.messages || []) {
      if (!byChat.has(m.chat_jid)) byChat.set(m.chat_jid, []);
      byChat.get(m.chat_jid).push(m);
    }
    const modeTag = runtimeMode === "http-packed" ? "Packed · EXE"
      : runtimeMode === "http-folder" ? "Folder · EXE"
      : runtimeMode === "file-packed" ? "Packed · HTML" : "Folder · HTML";
    $("metaCount").textContent = `${(data.messages || []).length.toLocaleString()} msgs · ${modeTag}`;
    const firstJid = data.chats && data.chats[0] ? data.chats[0].jid : "empty";
    storeNs = `wa_vault_${String((data.meta && data.meta.created_at) || "portable")}_${firstJid}_${(data.messages || []).length}`;
    try {
      perspectiveFlipped = localStorage.getItem(storeNs + "_flipped") === "1";
      if (!canWriteFavorites) {
        const rawStars = JSON.parse(localStorage.getItem(storeNs + "_stars") || "{}");
        for (const [k, v] of Object.entries(rawStars)) starOverrides.set(Number(k), Boolean(v));
      }
    } catch {}
    if (pendingFileFavs) {
      await importFavoritesFile(pendingFileFavs);
      pendingFileFavs = null;
    }
    const isPacked = runtimeMode === "http-packed" || runtimeMode === "file-packed";
    $("packToolsCard").classList.toggle("hidden", !isPacked);

    activeJid = data.chats && data.chats[0] ? data.chats[0].jid : null;
    renderChats();
    if (activeJid) selectChat(activeJid);
  }

  $("btnOpenExtract").onclick = openExtractModal;
  $("btnExtractClose").onclick = () => $("extractModal").classList.add("hidden");
  $("btnExtractCancel").onclick = () => $("extractModal").classList.add("hidden");
  $("extractModal").addEventListener("click", (e) => {
    if (e.target === $("extractModal")) $("extractModal").classList.add("hidden");
  });
  $("btnExtractRun").onclick = runExtraction;
  $("inputFavFile").onchange = async (ev) => {
    const f = ev.target.files && ev.target.files[0];
    if (!f) return;
    if (data) await importFavoritesFile(f);
    else { pendingFileFavs = f; $("packDropStatus").textContent = `Queued favorites: ${f.name}`; }
    ev.target.value = "";
  };
  $("btnPickFavsInit").onclick = () => $("inputFavFile").click();
  $("btnPickPack").onclick = () => $("inputPackFile").click();
  $("inputPackFile").onchange = async (ev) => {
    const f = ev.target.files && ev.target.files[0];
    if (!f) return;
    try { await parsePackFile(f); } catch (err) { $("packDropStatus").textContent = `Error: ${err.message}`; }
  };
  const dropCard = $("packDropCard");
  dropCard.addEventListener("dragover", (e) => { e.preventDefault(); dropCard.classList.add("dragover"); });
  dropCard.addEventListener("dragleave", () => dropCard.classList.remove("dragover"));
  dropCard.addEventListener("drop", async (e) => {
    e.preventDefault();
    dropCard.classList.remove("dragover");
    const files = [...(e.dataTransfer?.files || [])];
    const favF = files.find((f) => f.name.toLowerCase().endsWith(".json"));
    const packF = files.find((f) => f.name.toLowerCase().endsWith(".pack")) || (favF ? null : files[0]);
    if (favF) {
      pendingFileFavs = favF;
      $("packDropStatus").textContent = `Queued favorites: ${favF.name}. Now drop media/archive.pack.`;
    }
    if (packF) {
      try { await parsePackFile(packF); } catch (err) { $("packDropStatus").textContent = `Error: ${err.message}`; }
    }
  });

  // Auto-detect startup mode (Open-Chat.exe HTTP -> folder messages.js -> packed file:// drop-zone)
  if (location.protocol.startsWith("http")) {
    try {
      const mRes = await fetch("/api/portable/mode");
      if (mRes.ok) {
        const modeInfo = await mRes.json();
        if (modeInfo.mode === "empty") {
          $("packDropStatus").textContent = "No archive.pack or messages.json found next to Open-Chat.exe. Drop archive.pack below to inspect it.";
          $("packOverlay").classList.remove("hidden");
          return;
        }
        runtimeMode = modeInfo.mode === "packed" ? "http-packed" : "http-folder";
        canWriteFavorites = Boolean(modeInfo.can_write_favorites);
        const [dRes, fRes] = await Promise.all([
          fetch("/api/portable/data"),
          fetch("/api/portable/favorites"),
        ]);
        if (!dRes.ok) {
          throw new Error(`Archive data unavailable (HTTP ${dRes.status})`);
        }
        const favJson = fRes.ok ? await fRes.json() : { starred: {} };
        for (const [k, v] of Object.entries(favJson.starred || {})) {
          starOverrides.set(Number(k), Boolean(v));
        }
        await initArchiveData(await dRes.json());
        return;
      }
    } catch (err) {
      $("packDropStatus").textContent = `Could not auto-load archive: ${err.message}`;
    }
  }

  if (window.__WA_VAULT_EXPORT__) {
    runtimeMode = "file-folder";
    await initArchiveData(window.__WA_VAULT_EXPORT__);
  } else {
    $("packOverlay").classList.remove("hidden");
  }
})();
"""
