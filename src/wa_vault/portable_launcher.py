"""Standalone stdlib portable archive server (compiled to Open-Chat.exe via PyInstaller).

Works seamlessly with BOTH export layouts in its folder:
  - Packed mode: media/archive.pack (+ media/favorites.json)
  - Folder mode: messages.json + media/* (+ media/favorites.json)

Serves the exact WhatsApp Dark Mode viewer UI with HTTP 206 video/audio seeking,
persistent USB favorites in media/favorites.json, and 1-click selective media extraction.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import mimetypes
import os
import re
import socket
import struct
import sys
import threading
import webbrowser
from contextlib import contextmanager, suppress
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse

PACK_MAGIC = b"WAVPACK1"
PACK_HEADER_STRUCT = struct.Struct("<8sQQ")
PACK_HEADER_SIZE = PACK_HEADER_STRUCT.size
CHUNK_SIZE = 262_144
MAX_POST_BYTES = 16 * 1024 * 1024
VALID_KINDS = ("photos", "videos", "audio", "stickers", "documents")
_UNSAFE_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_DANGEROUS_INLINE_MIMES = frozenset(
    {
        "text/html",
        "application/xhtml+xml",
        "image/svg+xml",
        "text/xml",
        "application/xml",
        "text/javascript",
        "application/javascript",
    }
)
_WINDOWS_RESERVED_STEMS = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _sanitize_name(name: str, fallback: str) -> str:
    cleaned = _UNSAFE_NAME_RE.sub("_", Path(name).name).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    p = Path(cleaned)
    stem = p.stem[:140].strip(" .")
    suffix = p.suffix[:16]
    if not stem:
        return fallback
    if stem.upper() in _WINDOWS_RESERVED_STEMS:
        stem = f"_{stem}"
    return f"{stem}{suffix}"


def _extract_hostname(host_or_origin: str) -> str:
    raw = host_or_origin.strip()
    if "://" in raw:
        return (urlparse(raw).hostname or "").lower()
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end].lower() if end != -1 else raw.lower()
    return raw.split(":", 1)[0].lower()


def _content_disposition_attachment(filename: str) -> str:
    clean = re.sub(r'[\r\n"\\]+', "_", Path(filename).name).strip() or "download"
    ascii_fallback = clean.encode("ascii", "replace").decode("ascii").replace("?", "_")
    utf8_encoded = quote(clean, safe="")
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{utf8_encoded}"


def _file_matches_sha256(path: Path, expected_sha: str) -> bool:
    if len(expected_sha) != 64:
        return True
    h = hashlib.sha256()
    try:
        with path.open("rb") as fp:
            while True:
                chunk = fp.read(CHUNK_SIZE)
                if not chunk:
                    break
                h.update(chunk)
    except OSError:
        return False
    return h.hexdigest().lower() == expected_sha.lower()


def _fast_load_media_index(fp: Any, idx_off: int, idx_len: int) -> dict[str, dict[str, Any]]:
    """Extract only the trailing 'media_index' dict without parsing huge message arrays into RAM."""
    marker = b'"media_index":'
    # Scan backwards from the tail of the JSON index in 4 MiB windows.
    end_pos = idx_off + idx_len
    window = min(idx_len, 4 * 1024 * 1024)
    tail_buf = b""
    cursor = end_pos
    found_offset = -1
    while cursor > idx_off:
        read_start = max(idx_off, cursor - window)
        fp.seek(read_start)
        chunk = fp.read(cursor - read_start)
        # Keep overlap so marker split across window boundaries is still matched.
        probe = chunk + tail_buf[: len(marker) + 16]
        pos = probe.rfind(marker)
        if pos != -1:
            found_offset = read_start + pos
            break
        tail_buf = chunk
        cursor = read_start
        window = min(window * 2, 32 * 1024 * 1024)

    if found_offset != -1:
        fp.seek(found_offset + len(marker))
        raw_tail = fp.read(end_pos - (found_offset + len(marker)))
        trimmed = raw_tail.rstrip()
        if trimmed.endswith(b"}"):
            # Strip the single enclosing root object closing brace.
            candidate = trimmed[:-1].strip()
            with suppress(UnicodeDecodeError, json.JSONDecodeError):
                parsed = json.loads(candidate.decode("utf-8"))
                if isinstance(parsed, dict):
                    return parsed

    # Fallback: parse full JSON index (for older or differently ordered WAVPACK1 files).
    fp.seek(idx_off)
    full = json.loads(fp.read(idx_len).decode("utf-8"))
    mi = full.get("media_index") if isinstance(full, dict) else None
    return mi if isinstance(mi, dict) else {}


@contextmanager
def _keep_awake():
    if os.name == "nt":
        with suppress(Exception):
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
    try:
        yield
    finally:
        if os.name == "nt":
            with suppress(Exception):
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)


def _parse_range(header: str, total: int) -> tuple[int, int]:
    if total <= 0:
        raise ValueError("Empty resource")
    h = header.strip()
    if not h.lower().startswith("bytes="):
        raise ValueError("Unsupported range unit")
    spec = h[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        raise ValueError("Malformed range")
    s_raw, e_raw = spec.split("-", 1)
    if not s_raw:
        suffix = int(e_raw)
        if suffix <= 0:
            raise ValueError("Invalid suffix")
        return max(0, total - suffix), total - 1
    start = int(s_raw)
    end = int(e_raw) if e_raw else total - 1
    if start < 0 or start >= total or end < start:
        raise ValueError("Range out of bounds")
    return start, min(end, total - 1)


class PortableRuntime:
    """In-memory index and thread-safe state for a portable archive directory."""

    def __init__(self, base_dir: Path, embedded_ui_dir: Path | None = None) -> None:
        self.base_dir = base_dir.resolve()
        self.embedded_ui_dir = embedded_ui_dir.resolve() if embedded_ui_dir else None
        raw_media = self.base_dir / "media"
        self.media_dir = raw_media.resolve() if raw_media.exists() else raw_media
        self.pack_path = self.media_dir / "archive.pack"
        self.messages_json_path = self.base_dir / "messages.json"
        self.favorites_path = self.media_dir / "favorites.json"

        self.mode: str = "empty"
        self.index_offset: int = 0
        self.index_length: int = 0
        self.pack_file_size: int = 0
        self.media_index: dict[str, dict[str, Any]] = {}
        self.media_counts: dict[str, int] = {k: 0 for k in VALID_KINDS}
        self.media_bytes: dict[str, int] = {k: 0 for k in VALID_KINDS}
        self.can_write_favorites: bool = self._probe_writable()

        self._tls = threading.local()
        self._pack_handles: list[Any] = []
        self._pack_handles_lock = threading.Lock()
        self.fav_lock = threading.Lock()
        self.extract_lock = threading.Lock()
        self.extract_state: dict[str, Any] = {
            "running": False,
            "current": 0,
            "total": 0,
            "detail": "",
            "extracted": 0,
            "skipped": 0,
            "output_dir": "",
            "error": None,
        }

        self._detect()

    def _probe_writable(self) -> bool:
        try:
            if self.favorites_path.is_file():
                with self.favorites_path.open("r+b"):
                    return True
            target_dir = self.media_dir if self.media_dir.is_dir() else self.base_dir
            probe = target_dir / f".wa_vault_probe_{os.getpid()}.tmp"
            probe.write_bytes(b"")
            probe.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    def get_pack_handle(self) -> Any:
        fp = getattr(self._tls, "pack_fp", None)
        if fp is None or fp.closed:
            fp = self.pack_path.open("rb")
            self._tls.pack_fp = fp
            with self._pack_handles_lock:
                self._pack_handles.append(fp)
        return fp

    def close(self) -> None:
        with self._pack_handles_lock:
            handles = list(self._pack_handles)
            self._pack_handles.clear()
        for fp in handles:
            with suppress(OSError):
                fp.close()

    def _detect(self) -> None:
        if self.pack_path.is_file():
            file_size = self.pack_path.stat().st_size
            with self.pack_path.open("rb") as fp:
                raw_hdr = fp.read(PACK_HEADER_SIZE)
                if len(raw_hdr) != PACK_HEADER_SIZE:
                    raise ValueError("Truncated archive.pack header.")
                magic, idx_off, idx_len = PACK_HEADER_STRUCT.unpack(raw_hdr)
                if magic != PACK_MAGIC:
                    raise ValueError("Unrecognized archive.pack magic header.")
                if idx_off < PACK_HEADER_SIZE or idx_off + idx_len > file_size:
                    raise ValueError("Invalid archive.pack: index bounds exceed file size.")
                media_index = _fast_load_media_index(fp, idx_off, idx_len)
            self.mode = "packed"
            self.index_offset = idx_off
            self.index_length = idx_len
            self.pack_file_size = file_size
            self.media_index = media_index
            counts = {k: 0 for k in VALID_KINDS}
            sizes = {k: 0 for k in VALID_KINDS}
            for entry in self.media_index.values():
                kind = str(entry.get("kind") or "documents").lower()
                if kind not in counts:
                    kind = "documents"
                counts[kind] += 1
                sizes[kind] += int(entry.get("size") or 0)
            self.media_counts = counts
            self.media_bytes = sizes
        elif self.messages_json_path.is_file():
            self.mode = "folder"
        else:
            self.mode = "empty"

    def resolve_ui_asset(self, rel_path: str) -> Path | None:
        clean = rel_path.lstrip("/")
        if ".." in Path(clean).parts:
            return None
        disk_cand = (self.base_dir / clean).resolve()
        if self.base_dir in disk_cand.parents and disk_cand.is_file():
            return disk_cand
        if self.embedded_ui_dir is not None:
            emb_cand = (self.embedded_ui_dir / clean).resolve()
            if (
                self.embedded_ui_dir in emb_cand.parents or emb_cand == self.embedded_ui_dir
            ) and emb_cand.is_file():
                return emb_cand
        return None

    def read_favorites(self) -> dict[str, bool]:
        with self.fav_lock:
            if not self.favorites_path.is_file():
                return {}
            try:
                raw = json.loads(self.favorites_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return {}
            stars = raw.get("starred") if isinstance(raw, dict) else None
            if isinstance(stars, dict):
                return {str(k): bool(v) for k, v in stars.items()}
            if isinstance(stars, list):
                return {str(k): True for k in stars}
            return {}

    def update_favorites(self, payload: dict[str, Any]) -> dict[str, bool]:
        with self.fav_lock:
            current: dict[str, bool] = {}
            if self.favorites_path.is_file():
                try:
                    raw = json.loads(self.favorites_path.read_text(encoding="utf-8"))
                    s = raw.get("starred") if isinstance(raw, dict) else None
                    if isinstance(s, dict):
                        current = {str(k): bool(v) for k, v in s.items()}
                    elif isinstance(s, list):
                        current = {str(k): True for k in s}
                except (OSError, json.JSONDecodeError):
                    current = {}

            if "starred_map" in payload and isinstance(payload["starred_map"], dict):
                current = {str(k): bool(v) for k, v in payload["starred_map"].items()}
            elif "message_id" in payload:
                current[str(payload["message_id"])] = bool(payload.get("starred", True))

            self.favorites_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.favorites_path.with_name(f".{self.favorites_path.name}.{os.getpid()}.tmp")
            with tmp.open("w", encoding="utf-8") as fp:
                json.dump({"version": 1, "starred": current}, fp, ensure_ascii=False, indent=2)
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(tmp, self.favorites_path)
            self.can_write_favorites = True
            return current

    def start_extract(self, kinds: list[str] | None, organize: bool) -> dict[str, Any]:
        if self.mode != "packed":
            raise ValueError("Extraction is only needed for packed archives (media/archive.pack).")
        with self.extract_lock:
            if self.extract_state["running"]:
                return dict(self.extract_state)
            allowed = {k.lower() for k in kinds} if kinds else set(VALID_KINDS)
            selected = [
                (sha, entry)
                for sha, entry in self.media_index.items()
                if str(entry.get("kind") or "documents").lower() in allowed
            ]
            selected.sort(key=lambda item: int(item[1].get("offset", 0)))
            dest_root = (self.media_dir / "extracted") if organize else self.media_dir
            self.extract_state = {
                "running": True,
                "current": 0,
                "total": len(selected),
                "detail": "Starting extraction...",
                "extracted": 0,
                "skipped": 0,
                "output_dir": str(dest_root),
                "error": None,
            }

        def _worker() -> None:
            try:
                with _keep_awake():
                    dest_root.mkdir(parents=True, exist_ok=True)
                    file_size = self.pack_path.stat().st_size
                    extracted = 0
                    skipped = 0
                    seen_names: dict[Path, set[str]] = {}
                    with self.pack_path.open("rb") as src_fp:
                        for idx, (sha, entry) in enumerate(selected, start=1):
                            offset = int(entry["offset"])
                            size = int(entry["size"])
                            if offset < PACK_HEADER_SIZE or size < 0 or offset + size > file_size:
                                raise ValueError(
                                    f"Corrupt archive.pack entry bounds for {sha[:12]}."
                                )
                            kind = str(entry.get("kind") or "documents").lower()
                            hash_fn = _sanitize_name(
                                str(entry.get("filename") or f"{sha[:20]}.bin"),
                                f"{sha[:20]}.bin",
                            )
                            if organize:
                                tdir = dest_root / kind
                                tdir.mkdir(parents=True, exist_ok=True)
                                dir_seen = seen_names.setdefault(tdir, set())
                                orig = entry.get("name")
                                if orig:
                                    base = _sanitize_name(str(orig), hash_fn)
                                    exp_ext = Path(hash_fn).suffix
                                    if exp_ext and Path(base).suffix.lower() != exp_ext.lower():
                                        base = f"{Path(base).stem}{exp_ext}"
                                    out_p = tdir / base
                                    name_key = base.lower()
                                    if name_key in dir_seen or (
                                        out_p.is_file()
                                        and (
                                            out_p.stat().st_size != size
                                            or not _file_matches_sha256(out_p, sha)
                                        )
                                    ):
                                        alt = f"{Path(base).stem}_{sha[:8]}{Path(base).suffix}"
                                        out_p = tdir / alt
                                        name_key = alt.lower()
                                    dir_seen.add(name_key)
                                else:
                                    out_p = tdir / hash_fn
                                    dir_seen.add(hash_fn.lower())
                            else:
                                out_p = dest_root / hash_fn

                            if (
                                out_p.is_file()
                                and out_p.stat().st_size == size
                                and _file_matches_sha256(out_p, sha)
                            ):
                                skipped += 1
                            else:
                                src_fp.seek(offset)
                                rem = size
                                digest = hashlib.sha256()
                                tmp_p = out_p.with_name(f".{out_p.name}.{os.getpid()}.tmp")
                                try:
                                    with tmp_p.open("wb") as out_fp:
                                        while rem > 0:
                                            buf = src_fp.read(min(CHUNK_SIZE, rem))
                                            if not buf:
                                                raise ValueError(
                                                    f"Unexpected EOF extracting {sha[:12]}."
                                                )
                                            digest.update(buf)
                                            out_fp.write(buf)
                                            rem -= len(buf)
                                        out_fp.flush()
                                    if len(sha) == 64 and digest.hexdigest().lower() != sha.lower():
                                        raise ValueError(
                                            f"SHA-256 verification failed for {out_p.name}."
                                        )
                                    os.replace(tmp_p, out_p)
                                except BaseException:
                                    with suppress(OSError):
                                        tmp_p.unlink(missing_ok=True)
                                    raise
                                extracted += 1

                            if idx % 10 == 0 or idx == len(selected):
                                with self.extract_lock:
                                    self.extract_state["current"] = idx
                                    self.extract_state["extracted"] = extracted
                                    self.extract_state["skipped"] = skipped
                                    self.extract_state["detail"] = out_p.name

                    with self.extract_lock:
                        self.extract_state["running"] = False
                        self.extract_state["current"] = len(selected)
                        self.extract_state["extracted"] = extracted
                        self.extract_state["skipped"] = skipped
                        self.extract_state["detail"] = "Done"
            except Exception as exc:
                with self.extract_lock:
                    self.extract_state["running"] = False
                    self.extract_state["error"] = str(exc)

        threading.Thread(target=_worker, daemon=True).start()
        with self.extract_lock:
            return dict(self.extract_state)


class _PortableHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    block_on_close = False
    request_queue_size = 128


def make_portable_handler(runtime: PortableRuntime) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 15

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _check_local_host(self) -> bool:
            host_hdr = self.headers.get("Host")
            if host_hdr and _extract_hostname(host_hdr) not in _LOOPBACK_HOSTS:
                self._send_json({"error": "Forbidden Host header"}, status=403)
                return False
            return True

        def _send_json(self, obj: Any, status: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(raw)
            except (
                BrokenPipeError,
                ConnectionResetError,
                ConnectionAbortedError,
                TimeoutError,
                OSError,
            ):
                self.close_connection = True

        def _stream_file_range(
            self,
            path: Path,
            base_offset: int,
            total_size: int,
            mime_type: str,
            *,
            download_name: str | None = None,
            cache_immutable: bool = True,
            sandbox_media: bool = False,
            use_pack_handle: bool = False,
        ) -> None:
            range_hdr = self.headers.get("Range")
            base_mime = mime_type.split(";", 1)[0].strip().lower()
            force_attach = bool(download_name) or (
                sandbox_media and base_mime in _DANGEROUS_INLINE_MIMES
            )
            try:
                if range_hdr:
                    try:
                        start, end = _parse_range(range_hdr, total_size)
                    except ValueError:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header("Content-Range", f"bytes */{total_size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    length = (end - start) + 1
                    self.send_response(HTTPStatus.PARTIAL_CONTENT)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
                else:
                    start = 0
                    end = total_size - 1
                    length = total_size
                    self.send_response(HTTPStatus.OK)

                self.send_header("Content-Type", mime_type)
                self.send_header("Content-Length", str(length))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("X-Content-Type-Options", "nosniff")
                if sandbox_media:
                    self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
                if cache_immutable:
                    self.send_header("Cache-Control", "private, max-age=31536000, immutable")
                else:
                    self.send_header("Cache-Control", "no-store")
                if force_attach:
                    dl_name = download_name or path.name or "download"
                    self.send_header(
                        "Content-Disposition", _content_disposition_attachment(dl_name)
                    )
                self.end_headers()
            except (
                BrokenPipeError,
                ConnectionResetError,
                ConnectionAbortedError,
                TimeoutError,
                OSError,
            ):
                self.close_connection = True
                return

            if self.command == "HEAD" or length <= 0:
                return
            try:
                if use_pack_handle:
                    fp = runtime.get_pack_handle()
                    fp.seek(base_offset + start)
                    rem = length
                    while rem > 0:
                        chunk = fp.read(min(CHUNK_SIZE, rem))
                        if not chunk:
                            self.close_connection = True
                            break
                        self.wfile.write(chunk)
                        rem -= len(chunk)
                else:
                    with path.open("rb") as fp:
                        fp.seek(base_offset + start)
                        rem = length
                        while rem > 0:
                            chunk = fp.read(min(CHUNK_SIZE, rem))
                            if not chunk:
                                self.close_connection = True
                                break
                            self.wfile.write(chunk)
                            rem -= len(chunk)
            except (
                BrokenPipeError,
                ConnectionResetError,
                ConnectionAbortedError,
                TimeoutError,
                OSError,
            ):
                self.close_connection = True
                return

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_local_host():
                return
            parsed = urlparse(self.path)
            route = unquote(parsed.path)

            if route in ("/", "/index.html"):
                asset = runtime.resolve_ui_asset("index.html")
                if asset is None:
                    self.send_error(404, "index.html not found")
                    return
                self._stream_file_range(
                    asset,
                    0,
                    asset.stat().st_size,
                    "text/html; charset=utf-8",
                    cache_immutable=False,
                )
                return

            if route.startswith("/assets/"):
                asset = runtime.resolve_ui_asset(route)
                if asset is None:
                    self.send_error(404, "Asset not found")
                    return
                mime = "text/css; charset=utf-8"
                if asset.suffix == ".js":
                    mime = "application/javascript; charset=utf-8"
                self._stream_file_range(asset, 0, asset.stat().st_size, mime, cache_immutable=False)
                return

            if route == "/api/portable/mode":
                self._send_json(
                    {
                        "mode": runtime.mode,
                        "can_write_favorites": runtime.can_write_favorites,
                        "can_extract": runtime.mode == "packed",
                        "favorites_path": str(runtime.favorites_path),
                        "media_counts": runtime.media_counts,
                        "media_bytes": runtime.media_bytes,
                    }
                )
                return

            if route == "/api/portable/data":
                if runtime.mode == "packed":
                    self._stream_file_range(
                        runtime.pack_path,
                        runtime.index_offset,
                        runtime.index_length,
                        "application/json; charset=utf-8",
                        cache_immutable=False,
                        use_pack_handle=True,
                    )
                    return
                if runtime.mode == "folder":
                    self._stream_file_range(
                        runtime.messages_json_path,
                        0,
                        runtime.messages_json_path.stat().st_size,
                        "application/json; charset=utf-8",
                        cache_immutable=False,
                    )
                    return
                self._send_json({"error": "No archive found next to launcher."}, status=404)
                return

            if route == "/api/portable/favorites":
                self._send_json({"starred": runtime.read_favorites()})
                return

            if route == "/api/portable/extract/status":
                with runtime.extract_lock:
                    self._send_json(dict(runtime.extract_state))
                return

            if route.startswith("/api/portable/blob/"):
                sha = route[len("/api/portable/blob/") :].strip("/")
                entry = runtime.media_index.get(sha)
                if entry is None:
                    self.send_error(404, "Media blob not found")
                    return
                dl_name = None
                if "download=1" in (parsed.query or ""):
                    dl_name = str(entry.get("name") or entry.get("filename") or f"{sha[:16]}.bin")
                self._stream_file_range(
                    runtime.pack_path,
                    int(entry["offset"]),
                    int(entry["size"]),
                    str(entry.get("mime") or "application/octet-stream"),
                    download_name=dl_name,
                    cache_immutable=True,
                    sandbox_media=True,
                    use_pack_handle=True,
                )
                return

            if route.startswith("/media/"):
                rel = route[len("/media/") :]
                if ".." in Path(rel).parts:
                    self.send_error(403, "Invalid path")
                    return
                media_root = runtime.media_dir.resolve()
                fpath = (media_root / rel).resolve()
                if media_root not in fpath.parents or not fpath.is_file():
                    self.send_error(404, "Media file not found")
                    return
                ext = fpath.suffix.lower()
                if ext == ".opus":
                    mime = "audio/ogg; codecs=opus"
                elif ext == ".webp":
                    mime = "image/webp"
                else:
                    mime = mimetypes.guess_type(fpath.name)[0] or "application/octet-stream"
                self._stream_file_range(
                    fpath,
                    0,
                    fpath.stat().st_size,
                    mime,
                    cache_immutable=True,
                    sandbox_media=True,
                )
                return

            if route == "/favicon.ico":
                self.send_response(HTTPStatus.NO_CONTENT)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if route == "/messages.js":
                # Data is loaded once via /api/portable/data in launcher mode; return a tiny stub
                # so Folder Mode never downloads a 190 MB messages.js script twice.
                stub = b"/* loaded via /api/portable/data */\n"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(stub)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(stub)
                return

            self.send_error(404, "Not found")

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_local_host():
                return
            origin_hdr = self.headers.get("Origin")
            if origin_hdr and _extract_hostname(origin_hdr) not in _LOOPBACK_HOSTS:
                self._send_json({"error": "Cross-origin request blocked"}, status=403)
                return
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype and ctype != "application/json":
                self._send_json({"error": "Content-Type must be application/json"}, status=415)
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._send_json({"error": "Invalid Content-Length"}, status=400)
                return
            if length < 0 or length > MAX_POST_BYTES:
                self._send_json({"error": "Request body too large"}, status=413)
                return

            parsed = urlparse(self.path)
            route = unquote(parsed.path)
            body_raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(body_raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json({"error": "Invalid JSON body"}, status=400)
                return
            if not isinstance(body, dict):
                self._send_json({"error": "JSON body must be an object"}, status=400)
                return

            if route == "/api/portable/favorites":
                try:
                    updated = runtime.update_favorites(body)
                except OSError as exc:
                    runtime.can_write_favorites = False
                    self._send_json(
                        {
                            "error": f"Archive media is read-only ({exc}).",
                            "read_only": True,
                        },
                        status=403,
                    )
                    return
                self._send_json({"starred": updated})
                return

            if route == "/api/portable/extract":
                try:
                    kinds = body.get("kinds")
                    organize = bool(body.get("organize", False))
                    st = runtime.start_extract(kinds, organize)
                    self._send_json(st)
                except (ValueError, OSError) as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            self._send_json({"error": "Not found"}, status=404)

    return Handler


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def start_portable_server(
    base_dir: Path,
    *,
    embedded_ui_dir: Path | None = None,
    port: int = 0,
) -> tuple[ThreadingHTTPServer, int, PortableRuntime]:
    runtime = PortableRuntime(base_dir, embedded_ui_dir=embedded_ui_dir)
    server = _PortableHTTPServer(("127.0.0.1", port), make_portable_handler(runtime))
    bound_port = int(server.server_address[1])
    return server, bound_port, runtime


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            with suppress(Exception):
                stream.reconfigure(encoding="utf-8", errors="replace")

    args = [a for a in sys.argv[1:] if a != "--no-browser"]
    no_browser = "--no-browser" in sys.argv[1:]

    if getattr(sys, "frozen", False):
        base_dir = Path(args[0]).resolve() if args else Path(sys.executable).resolve().parent
        meipass = getattr(sys, "_MEIPASS", None)
        embedded_ui = Path(meipass) / "ui" if meipass else None
    else:
        base_dir = Path(args[0]).resolve() if args else Path.cwd()
        embedded_ui = None

    try:
        server, port, runtime = start_portable_server(base_dir, embedded_ui_dir=embedded_ui)
    except Exception as exc:
        print(f"Error starting portable archive viewer: {exc}", flush=True)
        if getattr(sys, "frozen", False) and not no_browser:
            input("Press Enter to exit...")
        return 1

    url = f"http://127.0.0.1:{port}/"
    print(f"WhatsApp Portable Archive ({runtime.mode} mode) running at {url}", flush=True)
    print(f"Archive folder: {base_dir}", flush=True)
    print("Keep this window open while reading. Close this window to stop.", flush=True)
    if not no_browser:
        timer = threading.Timer(0.4, lambda: webbrowser.open(url))
        timer.daemon = True
        timer.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        runtime.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
