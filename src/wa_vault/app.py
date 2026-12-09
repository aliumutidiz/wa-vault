"""FastAPI web server, SSE job manager, and HTTP Range media streaming for wa-vault."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr

from wa_vault import __version__
from wa_vault.adb import (
    AdbError,
    check_environment,
    check_remote_files,
    find_msgstore,
    install_platform_tools,
    list_remote_files_under,
    normalize_relative_media_path,
    pull_file,
    pull_known_media_files,
    resolve_authorized_serial,
)
from wa_vault.compactor import (
    CompactionError,
    compact_archive_videos,
    compact_video_file,
    detect_video_encoder,
    find_ffmpeg_executable,
    find_ffprobe_executable,
    install_ffmpeg,
)
from wa_vault.container import (
    get_archive_info,
    get_chat_stats,
    get_media_blob_info,
    get_messages,
    get_missing_media,
    get_timeline_days,
    get_timeline_months,
    iter_media_range_by_sha,
    list_links,
    list_media,
    list_starred_messages,
    search_messages,
    set_message_starred,
    sync_chat_into_archive,
    update_contact_alias,
)
from wa_vault.decrypt import DecryptionError, decrypt_crypt15, secure_delete
from wa_vault.exe_builder import pyinstaller_available
from wa_vault.exporter import export_static
from wa_vault.wa_schema import SchemaError, extract_chat, list_chats

STATIC_DIR = Path(__file__).resolve().parent / "static"
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver"})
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


@contextmanager
def _prevent_system_sleep() -> Iterator[None]:
    """Keep Windows awake while long-running ADB or compaction jobs execute."""
    if os.name != "nt":
        yield
        return
    es_continuous = 0x80000000
    es_system_required = 0x00000001
    with suppress(Exception):
        ctypes.windll.kernel32.SetThreadExecutionState(es_continuous | es_system_required)
    try:
        yield
    finally:
        with suppress(Exception):
            ctypes.windll.kernel32.SetThreadExecutionState(es_continuous)


@dataclass
class JobState:
    job_id: str
    kind: str
    status: str = "running"
    events: list[dict[str, Any]] = field(default_factory=list)
    last_progress: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    _last_progress_emit: float = field(default=0.0, repr=False)
    _last_progress_phase: str | None = field(default=None, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _notify: threading.Condition = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._notify = threading.Condition(self._lock)

    def emit(self, event_type: str, payload: dict[str, Any]) -> None:
        with self._notify:
            if event_type == "progress":
                self.last_progress = payload
                now = time.monotonic()
                phase = str(payload.get("phase") or "")
                cur = payload.get("current")
                tot = payload.get("total")
                is_terminal = tot is not None and cur is not None and cur >= tot
                if (
                    not is_terminal
                    and phase == self._last_progress_phase
                    and (now - self._last_progress_emit) < 0.12
                ):
                    return
                self._last_progress_emit = now
                self._last_progress_phase = phase
            self.events.append({"event": event_type, "data": payload})
            if event_type == "done":
                self.status = "done"
                self.result = payload
            elif event_type == "error":
                self.status = "error"
                self.error = str(payload.get("message", "Job failed"))
            self._notify.notify_all()


class JobManager:
    def __init__(self) -> None:
        self._jobs: dict[str, JobState] = {}
        self._lock = threading.Lock()

    def start(self, kind: str, target: Callable[[JobState], dict[str, Any]]) -> JobState:
        job = JobState(job_id=uuid.uuid4().hex[:12], kind=kind)
        with self._lock:
            self._jobs[job.job_id] = job

        def _runner() -> None:
            with _prevent_system_sleep():
                try:
                    result = target(job)
                    job.emit("done", result)
                except (
                    AdbError,
                    DecryptionError,
                    SchemaError,
                    CompactionError,
                    sqlite3.Error,
                    ValueError,
                    OSError,
                ) as exc:
                    job.emit("error", {"message": str(exc)})
                except (
                    Exception
                ) as exc:  # pragma: no cover - defensive boundary for background thread
                    job.emit("error", {"message": f"Unexpected error: {exc}"})

        thread = threading.Thread(target=_runner, name=f"wa-vault-{kind}-{job.job_id}", daemon=True)
        thread.start()
        return job

    def get(self, job_id: str) -> JobState | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list_active(self) -> list[dict[str, Any]]:
        with self._lock:
            jobs = list(self._jobs.values())
        return [
            {
                "job_id": j.job_id,
                "kind": j.kind,
                "status": j.status,
                "progress": j.last_progress,
                "event_count": len(j.events),
            }
            for j in jobs
            if j.status == "running"
        ]

    async def stream_sse(self, job: JobState, start_idx: int = 0) -> AsyncIterator[str]:
        idx = max(0, start_idx)
        while True:
            batch, finished = await asyncio.to_thread(self._wait_for_events, job, idx)
            if not batch and not finished:
                # Heartbeat comment keeps idle HTTP/SSE connections alive across proxies/tabs.
                yield ": keepalive\n\n"
                continue
            for item in batch:
                idx += 1
                data_json = json.dumps(item["data"], ensure_ascii=False)
                yield f"id: {idx}\nevent: {item['event']}\ndata: {data_json}\n\n"
            if finished and idx >= len(job.events):
                break

    @staticmethod
    def _wait_for_events(job: JobState, start_idx: int) -> tuple[list[dict[str, Any]], bool]:
        with job._notify:
            if start_idx >= len(job.events) and job.status == "running":
                job._notify.wait(timeout=1.0)
            batch = list(job.events[start_idx:])
            finished = job.status in ("done", "error")
            return batch, finished


class PullDbRequest(BaseModel):
    serial: str | None = None


class InspectRequest(BaseModel):
    source_path: str | None = None
    hex_key: SecretStr | None = None
    media_root: str | None = None


class SyncRunRequest(BaseModel):
    chat_jids: list[str] = Field(min_length=1)
    archive_name: str = Field(min_length=1)
    serial: str | None = None
    local_media_dir: str | None = None
    compact_videos: bool = False
    compact_min_mb: float = 5.0
    compact_crf: int = 25


class OpenArchiveRequest(BaseModel):
    path: str = Field(min_length=1)


class ContactAliasRequest(BaseModel):
    archive: str
    jid: str
    display_name: str = Field(min_length=1)


class StarMessageRequest(BaseModel):
    archive: str
    message_id: int
    starred: bool = True


class ExportRequest(BaseModel):
    archive: str
    output_dir: str = Field(min_length=1)
    chat_jid: str | None = None
    packed: bool = False
    include_html: bool = True
    include_exe: bool = False


class CompactRequest(BaseModel):
    archive: str
    min_mb: float = 5.0
    crf: int = 25
    compact_images: bool = False
    compact_audio: bool = False


class AppState:
    def __init__(self, workspace_dir: Path, initial_archive: Path | None, keep_temp: bool) -> None:
        self.workspace_dir = workspace_dir.resolve()
        self.keep_temp = keep_temp
        self.jobs = JobManager()
        self.lock = threading.Lock()

        self.pulled_crypt_path: Path | None = None
        existing_crypt = self.workspace_dir / "tmp" / "msgstore.db.crypt15"
        if existing_crypt.is_file():
            self.pulled_crypt_path = existing_crypt
        self.remote_media_root: str | None = None
        self.remote_flavor: str | None = None
        self.decrypted_db_path: Path | None = None
        self.decrypted_is_temp: bool = False

        self.registered_archives: dict[str, Path] = {}
        self._active_archive_writers: set[str] = set()
        self.initial_archive: Path | None = None
        if initial_archive is not None:
            resolved = initial_archive.resolve()
            if resolved.is_file():
                self.registered_archives[os.path.normcase(str(resolved))] = resolved
                self.initial_archive = resolved

        if not self.keep_temp:
            self._sweep_orphaned_temp_dbs()

    def _sweep_orphaned_temp_dbs(self) -> None:
        tmp = self.workspace_dir / "tmp"
        if not tmp.is_dir():
            return
        for orphan in tmp.glob("msgstore_*.db*"):
            if orphan.is_file():
                with suppress(OSError):
                    secure_delete(orphan)

    def acquire_archive_writer(self, archive_path: Path) -> str:
        key = os.path.normcase(str(archive_path.resolve()))
        with self.lock:
            if key in self._active_archive_writers:
                raise HTTPException(
                    status_code=409,
                    detail=f"Another write operation is already running on {archive_path.name}.",
                )
            self._active_archive_writers.add(key)
        return key

    def release_archive_writer(self, key: str) -> None:
        with self.lock:
            self._active_archive_writers.discard(key)

    def register_archive(self, path: Path) -> Path:
        resolved = path.resolve()
        with self.lock:
            self.registered_archives[os.path.normcase(str(resolved))] = resolved
        return resolved

    @property
    def tmp_dir(self) -> Path:
        path = self.workspace_dir / "tmp"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def archives_dir(self) -> Path:
        path = self.workspace_dir / "archives"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def cleanup_decrypted_db(self, force: bool = False) -> None:
        with self.lock:
            path = self.decrypted_db_path
            is_temp = self.decrypted_is_temp
            if path is not None and is_temp and (force or not self.keep_temp):
                secure_delete(path)
                self.decrypted_db_path = None
                self.decrypted_is_temp = False

    def list_archives(self) -> list[dict[str, Any]]:
        with self.lock:
            found: dict[str, Path] = dict(self.registered_archives)
        archives_root = self.workspace_dir / "archives"
        if archives_root.is_dir():
            for item in sorted(archives_root.glob("*.waarchive")):
                if item.is_file():
                    resolved = item.resolve()
                    found[os.path.normcase(str(resolved))] = resolved
        results: list[dict[str, Any]] = []
        for path in sorted(found.values(), key=lambda p: p.name.lower()):
            if not path.is_file():
                continue
            resolved_str = str(path)
            results.append(
                {
                    "id": resolved_str,
                    "name": path.name,
                    "path": resolved_str,
                    "size": path.stat().st_size,
                }
            )
        return results

    def resolve_archive(self, archive_ref: str) -> Path:
        if not archive_ref:
            raise HTTPException(status_code=400, detail="Missing archive parameter.")

        norm_ref = os.path.normcase(archive_ref)
        with self.lock:
            reg = self.registered_archives.get(norm_ref)
        if reg is not None and reg.is_file():
            return reg

        candidate = Path(archive_ref)
        archives_root = (self.workspace_dir / "archives").resolve()

        if not candidate.is_absolute():
            in_workspace = (archives_root / candidate).resolve()
            if in_workspace.parent == archives_root and in_workspace.is_file():
                return in_workspace

        resolved = candidate.resolve()
        norm_resolved = os.path.normcase(str(resolved))
        with self.lock:
            is_registered = norm_resolved in self.registered_archives
        if resolved.is_file() and (resolved.parent == archives_root or is_registered):
            return resolved

        raise HTTPException(status_code=404, detail=f"Archive not found: {archive_ref}")

    def resolve_target_archive_for_write(self, archive_name: str) -> Path:
        cleaned = archive_name.strip()
        if not cleaned:
            raise ValueError("Archive name cannot be empty.")

        candidate = Path(cleaned)
        if candidate.is_absolute():
            if candidate.suffix.lower() != ".waarchive":
                candidate = candidate.with_suffix(".waarchive")
            return self.register_archive(candidate)

        safe_name = Path(cleaned).name
        if not safe_name.lower().endswith(".waarchive"):
            safe_name += ".waarchive"
        target = (self.archives_dir / safe_name).resolve()
        return self.register_archive(target)


def parse_byte_range(range_header: str, total_size: int) -> tuple[int, int]:
    """Parse an HTTP single-range header into an inclusive (start, end) pair."""
    match = _RANGE_RE.match(range_header.strip())
    if not match or total_size <= 0:
        raise ValueError("Invalid range")

    start_s, end_s = match.group(1), match.group(2)
    if not start_s and not end_s:
        raise ValueError("Empty range")

    if not start_s:
        suffix_len = int(end_s)
        if suffix_len <= 0:
            raise ValueError("Zero suffix range")
        start = max(0, total_size - suffix_len)
        end = total_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else total_size - 1
        if start >= total_size:
            raise ValueError("Range start past EOF")
        end = min(end, total_size - 1)
        if end < start:
            raise ValueError("Range end before start")

    return start, end


def _sanitize_archive_slug(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")
    return slug or "whatsapp_chat"


def create_app(
    workspace_dir: Path | None = None,
    initial_archive: Path | None = None,
    keep_temp: bool = False,
    allow_remote: bool = False,
) -> FastAPI:
    ws = workspace_dir or Path("./workspace")
    state = AppState(ws, initial_archive, keep_temp=keep_temp)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            state.cleanup_decrypted_db(force=not state.keep_temp)

    app = FastAPI(title="wa-vault", version=__version__, lifespan=lifespan)
    app.state.vault = state

    @app.middleware("http")
    async def _local_origin_guard(request: Request, call_next: Callable[..., Any]) -> Response:
        if not allow_remote:
            host_hdr = request.headers.get("host")
            if host_hdr and _extract_hostname(host_hdr) not in _LOOPBACK_HOSTS:
                return JSONResponse(status_code=403, content={"detail": "Forbidden Host header."})
            if request.method in ("POST", "PATCH", "PUT", "DELETE"):
                origin_hdr = request.headers.get("origin")
                if origin_hdr and _extract_hostname(origin_hdr) not in _LOOPBACK_HOSTS:
                    return JSONResponse(
                        status_code=403, content={"detail": "Cross-origin request blocked."}
                    )
        return await call_next(request)

    @app.exception_handler(sqlite3.OperationalError)
    async def _handle_sqlite_operational(
        _request: Request, exc: sqlite3.OperationalError
    ) -> JSONResponse:
        msg = str(exc)
        status = 503 if "locked" in msg.lower() or "busy" in msg.lower() else 400
        return JSONResponse(
            status_code=status, content={"detail": f"Archive database error: {msg}"}
        )

    @app.exception_handler(sqlite3.Error)
    async def _handle_sqlite_error(_request: Request, exc: sqlite3.Error) -> JSONResponse:
        return JSONResponse(
            status_code=400, content={"detail": f"Invalid or corrupt archive: {exc}"}
        )

    @app.exception_handler(FileNotFoundError)
    async def _handle_file_not_found(_request: Request, exc: FileNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/preflight")
    def api_preflight() -> dict[str, Any]:
        env = check_environment()
        ffmpeg_path = find_ffmpeg_executable()
        ffprobe_path = find_ffprobe_executable()
        encoder = detect_video_encoder() if ffmpeg_path else None
        return {
            "version": __version__,
            "adb_available": env.adb_available,
            "adb_path": env.adb_path,
            "ffmpeg_available": ffmpeg_path is not None,
            "ffmpeg_path": ffmpeg_path,
            "ffprobe_available": ffprobe_path is not None,
            "video_encoder": encoder,
            "pyinstaller_available": pyinstaller_available(),
            "devices": [
                {"serial": d.serial, "state": d.state, "model": d.model} for d in env.devices
            ],
            "workspace_dir": str(state.workspace_dir),
            "pulled_db": str(state.pulled_crypt_path)
            if (state.pulled_crypt_path and state.pulled_crypt_path.is_file())
            else None,
            "pulled_db_size": state.pulled_crypt_path.stat().st_size
            if (state.pulled_crypt_path and state.pulled_crypt_path.is_file())
            else 0,
            "remote_media_root": state.remote_media_root,
            "decrypted_ready": state.decrypted_db_path is not None
            and state.decrypted_db_path.is_file(),
            "active_jobs": state.jobs.list_active(),
            "initial_archive": str(state.initial_archive) if state.initial_archive else None,
            "archives": state.list_archives(),
        }

    @app.get("/api/jobs")
    def api_list_jobs() -> dict[str, Any]:
        return {"active_jobs": state.jobs.list_active()}

    @app.get("/api/jobs/{job_id}")
    def api_job_status(job_id: str, after: int = Query(0, ge=0)) -> dict[str, Any]:
        job = state.jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        with job._lock:
            events_slice = list(job.events[after:])
            total_events = len(job.events)
            status = job.status
            progress = job.last_progress
            result = job.result
            error = job.error
        return {
            "job_id": job.job_id,
            "kind": job.kind,
            "status": status,
            "progress": progress,
            "events": events_slice,
            "next_index": total_events,
            "result": result,
            "error": error,
        }

    @app.get("/api/jobs/{job_id}/events")
    async def api_job_events(job_id: str, after: int = Query(0, ge=0)) -> StreamingResponse:
        job = state.jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        return StreamingResponse(
            state.jobs.stream_sse(job, start_idx=after),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/tools/install-adb")
    def api_install_adb() -> dict[str, str]:
        def _run(job: JobState) -> dict[str, Any]:
            job.emit(
                "log", {"message": "Downloading official Android Platform Tools from Google..."}
            )
            adb_bin = install_platform_tools(
                on_progress=lambda cur, tot, detail: job.emit(
                    "progress",
                    {"phase": "adb-install", "current": cur, "total": tot, "detail": detail},
                )
            )
            job.emit("log", {"message": f"Installed ADB at {adb_bin}"})
            return {"adb_path": str(adb_bin)}

        job = state.jobs.start("install-adb", _run)
        return {"job_id": job.job_id}

    @app.post("/api/tools/install-ffmpeg")
    def api_install_ffmpeg() -> dict[str, str]:
        def _run(job: JobState) -> dict[str, Any]:
            job.emit("log", {"message": "Downloading static ffmpeg build..."})
            ffmpeg_bin = install_ffmpeg(
                on_progress=lambda cur, tot, detail: job.emit(
                    "progress",
                    {"phase": "ffmpeg-install", "current": cur, "total": tot, "detail": detail},
                )
            )
            encoder = detect_video_encoder()
            job.emit("log", {"message": f"Installed ffmpeg at {ffmpeg_bin} (encoder: {encoder})"})
            return {"ffmpeg_path": str(ffmpeg_bin), "video_encoder": encoder}

        job = state.jobs.start("install-ffmpeg", _run)
        return {"job_id": job.job_id}

    @app.post("/api/sync/pull-db")
    def api_pull_db(req: PullDbRequest) -> dict[str, str]:
        def _run(job: JobState) -> dict[str, Any]:
            job.emit("log", {"message": "Checking connected ADB device..."})
            serial = resolve_authorized_serial(req.serial)
            job.emit("log", {"message": f"Using device {serial}. Locating msgstore.db.crypt15..."})
            remote = find_msgstore(serial=serial)
            job.emit("log", {"message": f"Found {remote.db_path} ({remote.flavor}). Pulling..."})
            local_crypt = state.tmp_dir / "msgstore.db.crypt15"
            pull_file(remote.db_path, local_crypt, serial=serial)
            size = local_crypt.stat().st_size
            with state.lock:
                state.pulled_crypt_path = local_crypt
                state.remote_media_root = remote.media_root
                state.remote_flavor = remote.flavor
            job.emit("log", {"message": f"Pulled msgstore.db.crypt15 ({size:,} bytes)."})
            return {
                "path": str(local_crypt),
                "size": size,
                "media_root": remote.media_root,
                "flavor": remote.flavor,
            }

        job = state.jobs.start("pull-db", _run)
        return {"job_id": job.job_id}

    @app.post("/api/sync/inspect")
    def api_inspect_db(req: InspectRequest) -> dict[str, Any]:
        source = (
            Path(req.source_path).expanduser().resolve()
            if req.source_path
            else state.pulled_crypt_path
        )
        if source is None or not source.is_file():
            raise HTTPException(
                status_code=400,
                detail="No database available. Pull msgstore.db.crypt15 via ADB or specify a local file path.",
            )

        state.cleanup_decrypted_db(force=True)

        if source.name.endswith(".crypt15"):
            raw_key = req.hex_key.get_secret_value() if req.hex_key is not None else ""
            if not raw_key:
                raise HTTPException(
                    status_code=400,
                    detail="A 64-character hex E2EE backup key is required to decrypt .crypt15 files.",
                )
            temp_db = state.tmp_dir / f"msgstore_{uuid.uuid4().hex[:8]}.db"
            try:
                decrypt_crypt15(source, raw_key, temp_db)
            except DecryptionError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            decrypted_path = temp_db
            is_temp = True
        else:
            decrypted_path = source
            is_temp = False

        try:
            chats = list_chats(decrypted_path)
        except (SchemaError, OSError) as exc:
            if is_temp:
                secure_delete(decrypted_path)
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        with state.lock:
            state.decrypted_db_path = decrypted_path
            state.decrypted_is_temp = is_temp
            if req.media_root:
                state.remote_media_root = req.media_root

        return {
            "chat_count": len(chats),
            "chats": [
                {
                    "jid": c.jid,
                    "title": c.title,
                    "phone": c.phone,
                    "is_group": c.is_group,
                    "message_count": c.message_count,
                    "first_ts_ms": c.first_ts_ms,
                    "last_ts_ms": c.last_ts_ms,
                    "media_count": c.media_count,
                    "media_bytes": c.media_bytes,
                    "suggested_archive": _sanitize_archive_slug(c.title) + ".waarchive",
                }
                for c in chats
            ],
        }

    @app.post("/api/sync/cleanup")
    def api_cleanup_temp() -> dict[str, bool]:
        state.cleanup_decrypted_db(force=True)
        return {"cleaned": True}

    @app.post("/api/sync/run")
    def api_sync_run(req: SyncRunRequest) -> dict[str, str]:
        with state.lock:
            db_path = state.decrypted_db_path
            media_root = state.remote_media_root
        if db_path is None or not db_path.is_file():
            raise HTTPException(
                status_code=400,
                detail="No decrypted msgstore.db loaded. Run Inspect first.",
            )

        if req.compact_videos and detect_video_encoder() is None:
            raise HTTPException(
                status_code=400,
                detail="Compact Videos requires ffmpeg with libx265/libx264/libsvtav1 in PATH.",
            )

        target_archive = state.resolve_target_archive_for_write(req.archive_name)
        writer_key = state.acquire_archive_writer(target_archive)
        min_bytes = int(max(0.1, req.compact_min_mb) * 1024 * 1024)
        local_media_root = (
            Path(req.local_media_dir).expanduser().resolve() if req.local_media_dir else None
        )

        def _run(job: JobState) -> dict[str, Any]:
            try:
                return _run_sync(job)
            finally:
                state.release_archive_writer(writer_key)

        def _run_sync(job: JobState) -> dict[str, Any]:
            results: list[dict[str, Any]] = []
            total_chats = len(req.chat_jids)
            encoder = detect_video_encoder() if req.compact_videos else None

            # Pre-index device Media/ directory ONCE via `find` so 30k+ path checks take ~2s.
            remote_root = (media_root or "/sdcard/Android/media/com.whatsapp/WhatsApp").rstrip("/")
            device_index: set[str] | None = None
            resolved_serial: str | None = None
            if local_media_root is None:
                resolved_serial = resolve_authorized_serial(req.serial)
                job.emit("log", {"message": "Scanning WhatsApp Media directory on phone..."})
                device_index = list_remote_files_under(
                    f"{remote_root}/Media", serial=resolved_serial
                )
                if device_index is not None:
                    job.emit(
                        "log",
                        {"message": f"Indexed {len(device_index):,} media files on device."},
                    )

            with tempfile.TemporaryDirectory(prefix="wa-vault-media-") as stage_raw:
                stage_dir = Path(stage_raw)
                compact_counter = 0

                def _compact_video(src: Path, _mime: str | None) -> tuple[Path, bool, int]:
                    nonlocal compact_counter
                    compact_counter += 1
                    out_file = stage_dir / f"compact_{compact_counter}.mp4"
                    outcome = compact_video_file(
                        src,
                        out_file,
                        min_bytes=min_bytes,
                        crf=req.compact_crf,
                        encoder=encoder,
                    )
                    if outcome.compacted:
                        job.emit(
                            "log",
                            {
                                "message": (
                                    f"Compacted video {src.name}: "
                                    f"{outcome.original_bytes:,} -> {outcome.final_bytes:,} bytes"
                                )
                            },
                        )
                    return outcome.output_path, outcome.compacted, outcome.bytes_saved

                def _make_batch_resolver(
                    est_total: int,
                ) -> Callable[[list[str]], tuple[dict[str, Path], list[str]]]:
                    started_at = time.monotonic()
                    pulled_so_far = 0
                    batch_seq = 0

                    def _resolve_batch(
                        batch_rels: list[str],
                    ) -> tuple[dict[str, Path], list[str]]:
                        nonlocal pulled_so_far, batch_seq
                        batch_seq += 1
                        if not batch_rels:
                            return {}, []
                        if local_media_root is not None:
                            found: dict[str, Path] = {}
                            missing: list[str] = []
                            for rel in batch_rels:
                                norm = normalize_relative_media_path(rel)
                                candidate = (local_media_root / norm).resolve()
                                if local_media_root in candidate.parents and candidate.is_file():
                                    found[norm] = candidate
                                else:
                                    missing.append(norm)
                                pulled_so_far += 1
                                job.emit(
                                    "progress",
                                    {
                                        "phase": "media",
                                        "current": pulled_so_far,
                                        "total": max(est_total, pulled_so_far),
                                        "detail": norm,
                                    },
                                )
                            return found, missing

                        norm_rels = [normalize_relative_media_path(r) for r in batch_rels]
                        rel_to_remote = {r: f"{remote_root}/{r}" for r in norm_rels}
                        if device_index is not None:
                            media_prefix = f"{remote_root}/Media/"
                            outside = [
                                rem
                                for rem in rel_to_remote.values()
                                if not rem.startswith(media_prefix)
                            ]
                            present_remotes = device_index.intersection(rel_to_remote.values())
                            if outside:
                                present_remotes |= check_remote_files(
                                    outside, serial=resolved_serial
                                )
                        else:
                            present_remotes = check_remote_files(
                                list(rel_to_remote.values()), serial=resolved_serial
                            )

                        present = [r for r, rem in rel_to_remote.items() if rem in present_remotes]
                        missing = [
                            r for r, rem in rel_to_remote.items() if rem not in present_remotes
                        ]

                        def _on_item(_c: int, _t: int, rel_name: str) -> None:
                            nonlocal pulled_so_far
                            pulled_so_far += 1
                            elapsed = max(0.1, time.monotonic() - started_at)
                            rate = pulled_so_far / elapsed
                            remaining = max(0, est_total - pulled_so_far)
                            eta_sec = int(remaining / rate) if rate > 0 else 0
                            job.emit(
                                "progress",
                                {
                                    "phase": "media",
                                    "current": pulled_so_far,
                                    "total": max(est_total, pulled_so_far),
                                    "rate": round(rate, 1),
                                    "eta_sec": eta_sec,
                                    "detail": Path(rel_name).name,
                                },
                            )

                        pulled, failed = pull_known_media_files(
                            remote_root,
                            present,
                            stage_dir / f"b_{batch_seq}",
                            serial=resolved_serial,
                            on_progress=_on_item,
                        )
                        missing.extend(failed)
                        return pulled, missing

                    return _resolve_batch

                for idx, jid in enumerate(req.chat_jids, start=1):
                    job.emit("log", {"message": f"[{idx}/{total_chats}] Extracting chat {jid}..."})
                    summary, messages, reactions, contacts = extract_chat(db_path, jid)
                    sync_res = sync_chat_into_archive(
                        target_archive,
                        summary,
                        messages,
                        reactions,
                        contacts,
                        media_resolver=_make_batch_resolver(summary.media_count),
                        video_compactor=_compact_video if req.compact_videos else None,
                        media_batch_size=200,
                        cleanup_pulled=(local_media_root is None),
                        on_log=lambda m: job.emit("log", {"message": m}),
                        on_batch_committed=lambda done, tot: (
                            job.emit(
                                "log",
                                {
                                    "message": (
                                        f"Checkpoint saved: {done:,}/{tot:,} media paths processed "
                                        "(safe to resume if interrupted)."
                                    )
                                },
                            )
                            if tot > 200 and (done % 600 == 0 or done == tot)
                            else None
                        ),
                    )
                    results.append(
                        {
                            "chat_jid": sync_res.chat_jid,
                            "title": summary.title,
                            "messages_added": sync_res.messages_added,
                            "messages_skipped": sync_res.messages_skipped,
                            "media_added": sync_res.media_added,
                            "media_deduplicated": sync_res.media_deduplicated,
                            "media_reused_existing": sync_res.media_reused_existing,
                            "media_backfilled": sync_res.media_backfilled,
                            "media_missing": sync_res.media_missing,
                            "reactions_upserted": sync_res.reactions_upserted,
                            "videos_compacted": sync_res.videos_compacted,
                            "bytes_saved": sync_res.bytes_saved,
                        }
                    )
                    job.emit(
                        "log",
                        {
                            "message": (
                                f"Synced {summary.title}: +{sync_res.messages_added} msgs, "
                                f"+{sync_res.media_added} media ({sync_res.media_deduplicated} dedup, "
                                f"{sync_res.media_backfilled} backfilled, {sync_res.media_missing} missing)."
                            )
                        },
                    )

            if not state.keep_temp:
                state.cleanup_decrypted_db(force=True)
                job.emit("log", {"message": "Deleted transient decrypted msgstore.db."})

            missing_audit = get_missing_media(target_archive)
            return {
                "archive": str(target_archive),
                "archive_name": target_archive.name,
                "archive_size": target_archive.stat().st_size,
                "chats": results,
                "missing_media_count": len(missing_audit),
            }

        job = state.jobs.start("sync", _run)
        return {"job_id": job.job_id}

    @app.get("/api/archives")
    def api_list_archives() -> dict[str, Any]:
        return {"archives": state.list_archives()}

    @app.post("/api/archives/open")
    def api_open_archive(req: OpenArchiveRequest) -> dict[str, Any]:
        resolved = Path(req.path).expanduser().resolve()
        if not resolved.is_file():
            raise HTTPException(status_code=404, detail=f"File not found: {resolved}")
        try:
            info = get_archive_info(resolved)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid .waarchive file: {exc}") from exc
        state.register_archive(resolved)
        return info

    @app.get("/api/archive/info")
    def api_archive_info(archive: str = Query(...)) -> dict[str, Any]:
        path = state.resolve_archive(archive)
        return get_archive_info(path)

    @app.get("/api/archive/messages")
    def api_archive_messages(
        archive: str = Query(...),
        chat_jid: str = Query(...),
        limit: int = Query(100, ge=1, le=500),
        before_ts: int | None = Query(None),
        before_id: int | None = Query(None),
        after_ts: int | None = Query(None),
        after_id: int | None = Query(None),
        around_id: int | None = Query(None),
        jump_ts: int | None = Query(None),
        oldest: bool = Query(False),
    ) -> dict[str, Any]:
        path = state.resolve_archive(archive)
        return get_messages(
            path,
            chat_jid,
            limit=limit,
            before_ts=before_ts,
            before_id=before_id,
            after_ts=after_ts,
            after_id=after_id,
            around_id=around_id,
            jump_ts=jump_ts,
            oldest=oldest,
        )

    @app.get("/api/archive/months")
    def api_archive_months(
        archive: str = Query(...),
        chat_jid: str = Query(...),
    ) -> dict[str, Any]:
        path = state.resolve_archive(archive)
        return {"months": get_timeline_months(path, chat_jid)}

    @app.get("/api/archive/days")
    def api_archive_days(
        archive: str = Query(...),
        chat_jid: str = Query(...),
        ym: str = Query(...),
    ) -> dict[str, Any]:
        path = state.resolve_archive(archive)
        try:
            return get_timeline_days(path, chat_jid, ym)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/archive/search")
    def api_archive_search(
        archive: str = Query(...),
        q: str = Query(""),
        chat_jid: str | None = Query(None),
        sender: str | None = Query(None),
        msg_type: str | None = Query(None),
        date_from_ms: int | None = Query(None),
        date_to_ms: int | None = Query(None),
        starred: bool = Query(False),
        sort: str = Query("desc"),
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        path = state.resolve_archive(archive)
        return search_messages(
            path,
            q,
            chat_jid=chat_jid,
            sender=sender,
            msg_type=msg_type,
            date_from_ms=date_from_ms,
            date_to_ms=date_to_ms,
            starred_only=starred,
            sort=sort,
            limit=limit,
            offset=offset,
        )

    @app.post("/api/archive/star")
    def api_archive_star(req: StarMessageRequest) -> dict[str, Any]:
        path = state.resolve_archive(req.archive)
        try:
            return set_message_starred(path, req.message_id, req.starred)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/archive/starred")
    def api_archive_starred(
        archive: str = Query(...),
        chat_jid: str | None = Query(None),
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        path = state.resolve_archive(archive)
        return list_starred_messages(path, chat_jid=chat_jid, limit=limit, offset=offset)

    @app.get("/api/archive/links")
    def api_archive_links(
        archive: str = Query(...),
        chat_jid: str | None = Query(None),
        limit: int = Query(120, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        path = state.resolve_archive(archive)
        return list_links(path, chat_jid=chat_jid, limit=limit, offset=offset)

    @app.get("/api/archive/stats")
    def api_archive_stats(
        archive: str = Query(...),
        chat_jid: str = Query(...),
    ) -> dict[str, Any]:
        path = state.resolve_archive(archive)
        return get_chat_stats(path, chat_jid)

    @app.get("/api/archive/media")
    def api_archive_media(
        archive: str = Query(...),
        chat_jid: str | None = Query(None),
        kind: str | None = Query(None),
        limit: int = Query(120, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        path = state.resolve_archive(archive)
        return list_media(path, chat_jid=chat_jid, kind=kind, limit=limit, offset=offset)

    @app.get("/api/archive/audit")
    def api_archive_audit(
        archive: str = Query(...),
        chat_jid: str | None = Query(None),
    ) -> dict[str, Any]:
        path = state.resolve_archive(archive)
        items = get_missing_media(path, chat_jid=chat_jid)
        return {"count": len(items), "items": items}

    @app.patch("/api/archive/contacts")
    def api_update_contact(req: ContactAliasRequest) -> dict[str, str]:
        path = state.resolve_archive(req.archive)
        try:
            return update_contact_alias(path, req.jid, req.display_name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.api_route("/api/archive/blob/{sha256}", methods=["GET", "HEAD"])
    def api_archive_blob(
        sha256: str,
        request: Request,
        archive: str = Query(...),
        download: bool = Query(False),
    ) -> Response:
        path = state.resolve_archive(archive)
        info = get_media_blob_info(path, sha256)
        if info is None:
            raise HTTPException(status_code=404, detail="Media blob not found.")

        total = info.byte_size
        base_mime = info.mime_type.split(";", 1)[0].strip().lower()
        force_attachment = download or base_mime in _DANGEROUS_INLINE_MIMES
        base_headers = {
            "Accept-Ranges": "bytes",
            "ETag": f'"{info.sha256}"',
            "Cache-Control": "private, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        }
        if force_attachment:
            dl_name = info.original_name or f"{info.sha256[:16]}.bin"
            base_headers["Content-Disposition"] = _content_disposition_attachment(dl_name)

        range_header = request.headers.get("range")
        if range_header:
            try:
                start, end = parse_byte_range(range_header, total)
            except ValueError:
                return Response(
                    status_code=416,
                    headers={**base_headers, "Content-Range": f"bytes */{total}"},
                )
            content_length = (end - start) + 1
            headers = {
                **base_headers,
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Content-Length": str(content_length),
            }
            if request.method == "HEAD":
                return Response(status_code=206, headers=headers, media_type=info.mime_type)
            return StreamingResponse(
                iter_media_range_by_sha(path, info.sha256, start, end),
                status_code=206,
                headers=headers,
                media_type=info.mime_type,
            )

        headers = {**base_headers, "Content-Length": str(total)}
        if request.method == "HEAD":
            return Response(status_code=200, headers=headers, media_type=info.mime_type)
        if total == 0:
            return Response(
                content=b"", status_code=200, headers=headers, media_type=info.mime_type
            )
        return StreamingResponse(
            iter_media_range_by_sha(path, info.sha256, 0, total - 1),
            status_code=200,
            headers=headers,
            media_type=info.mime_type,
        )

    @app.post("/api/archive/export")
    def api_archive_export(req: ExportRequest) -> dict[str, str]:
        path = state.resolve_archive(req.archive)
        out_dir = Path(req.output_dir).expanduser()
        if not out_dir.is_absolute():
            out_dir = (state.workspace_dir / "exports" / out_dir).resolve()
        else:
            out_dir = out_dir.resolve()

        def _run(job: JobState) -> dict[str, Any]:
            mode_txt = "packed archive.pack" if req.packed else "classic media folder"
            job.emit("log", {"message": f"Exporting {path.name} ({mode_txt}) to {out_dir}..."})
            summary = export_static(
                path,
                out_dir,
                chat_jid=req.chat_jid,
                packed=req.packed,
                include_html=req.include_html,
                include_exe=req.include_exe,
                on_progress=lambda cur, tot, name: job.emit(
                    "progress",
                    {"phase": "export", "current": cur, "total": tot, "detail": name},
                ),
                on_log=lambda msg: job.emit("log", {"message": msg}),
            )
            job.emit(
                "log",
                {
                    "message": (
                        f"Exported {summary.messages_exported:,} messages and "
                        f"{summary.media_files_written:,} media items ({summary.mode} mode)."
                    )
                },
            )
            return {
                "output_dir": str(summary.output_dir),
                "chats_exported": summary.chats_exported,
                "messages_exported": summary.messages_exported,
                "media_files_written": summary.media_files_written,
                "mode": summary.mode,
                "include_html": summary.include_html,
                "include_exe": summary.include_exe,
            }

        job = state.jobs.start("export", _run)
        return {"job_id": job.job_id}

    @app.post("/api/archive/compact")
    def api_archive_compact(req: CompactRequest) -> dict[str, str]:
        path = state.resolve_archive(req.archive)
        if find_ffmpeg_executable() is None:
            raise HTTPException(
                status_code=400,
                detail="ffmpeg is not installed. Click Install FFmpeg or run 'wa-vault setup-ffmpeg'.",
            )
        writer_key = state.acquire_archive_writer(path)
        min_bytes = int(max(0.1, req.min_mb) * 1024 * 1024)

        def _run(job: JobState) -> dict[str, Any]:
            try:
                return _run_compact(job)
            finally:
                state.release_archive_writer(writer_key)

        def _run_compact(job: JobState) -> dict[str, Any]:
            extras = [
                label
                for enabled, label in (
                    (req.compact_images, "large photos"),
                    (req.compact_audio, "large MP3/M4A audio"),
                )
                if enabled
            ]
            suffix = f" + {', '.join(extras)}" if extras else ""
            job.emit(
                "log",
                {"message": f"Scanning {path.name} for videos >= {req.min_mb} MB{suffix}..."},
            )
            summary = compact_archive_videos(
                path,
                min_bytes=min_bytes,
                crf=req.crf,
                compact_images=req.compact_images,
                compact_audio=req.compact_audio,
                on_progress=lambda cur, tot, msg: job.emit(
                    "progress",
                    {"phase": "compact", "current": cur, "total": tot, "detail": msg},
                ),
            )
            job.emit(
                "log",
                {
                    "message": (
                        f"Compacted {summary.compacted} videos, {summary.images_compacted} photos, "
                        f"and {summary.audio_compacted} audio files using {summary.encoder}, "
                        f"saved {summary.bytes_saved:,} bytes."
                    )
                },
            )
            return {
                "candidates": summary.candidates,
                "compacted": summary.compacted,
                "images_compacted": summary.images_compacted,
                "audio_compacted": summary.audio_compacted,
                "skipped": summary.skipped,
                "bytes_saved": summary.bytes_saved,
                "encoder": summary.encoder,
                "archive_size": path.stat().st_size,
            }

        job = state.jobs.start("compact", _run)
        return {"job_id": job.job_id}

    return app
