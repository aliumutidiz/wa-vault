"""Opt-in GPU/CPU media compaction and automatic ffmpeg discovery/setup."""

from __future__ import annotations

import http.client
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wa_vault.container import (
    BLOB_CHUNK_SIZE,
    finalize_single_file,
    hash_file_sha256,
    open_rw,
)


class CompactionError(RuntimeError):
    """Raised when ffmpeg is unavailable or media compaction fails."""


@dataclass(frozen=True)
class CompactionOutcome:
    output_path: Path
    compacted: bool
    original_bytes: int
    final_bytes: int
    encoder: str | None = None

    @property
    def bytes_saved(self) -> int:
        return max(0, self.original_bytes - self.final_bytes)


@dataclass(frozen=True)
class ArchiveCompactionSummary:
    candidates: int
    compacted: int
    skipped: int
    bytes_saved: int
    encoder: str
    images_compacted: int = 0
    audio_compacted: int = 0


FFMPEG_STATIC_MIRRORS: dict[str, tuple[str, ...]] = {
    "win32": (
        "https://github.com/GyanD/codexffmpeg/releases/download/7.1.1/ffmpeg-7.1.1-essentials_build.zip",
        "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
        "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
    ),
    "darwin": ("https://evermeet.cx/ffmpeg/getrelease/zip",),
    "linux": (
        "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-gpl.tar.xz",
        "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz",
    ),
}

_ENCODER_PRIORITY: tuple[str, ...] = (
    "hevc_nvenc",
    "hevc_qsv",
    "hevc_amf",
    "hevc_videotoolbox",
    "h264_nvenc",
    "h264_qsv",
    "h264_amf",
    "h264_videotoolbox",
    "libx265",
    "libx264",
    "libsvtav1",
)

_ENCODER_LOCK = threading.Lock()
_CACHED_ENCODER: tuple[str, str | None] | None = None


def managed_ffmpeg_dir() -> Path:
    """Return the user-scoped directory where wa-vault caches a downloaded ffmpeg binary."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "wa-vault" / "ffmpeg"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "wa-vault" / "ffmpeg"
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
    return base / "wa-vault" / "ffmpeg"


def find_ffmpeg_executable() -> str | None:
    """Locate ffmpeg from WA_VAULT_FFMPEG, PATH, managed cache, or common install paths."""
    override = os.environ.get("WA_VAULT_FFMPEG")
    if override and Path(override).is_file():
        return override

    on_path = shutil.which("ffmpeg")
    if on_path:
        return on_path

    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    managed = managed_ffmpeg_dir()
    candidates = [managed / "bin" / exe, managed / exe]

    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            winget_root = Path(local_app) / "Microsoft" / "WinGet" / "Links"
            candidates.append(winget_root / exe)
        candidates.append(Path.home() / "scoop" / "shims" / exe)
        candidates.append(Path("C:/ProgramData/chocolatey/bin") / exe)
    else:
        candidates.extend(
            [
                Path("/opt/homebrew/bin/ffmpeg"),
                Path("/usr/local/bin/ffmpeg"),
                Path("/usr/bin/ffmpeg"),
            ]
        )

    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    try:
        import imageio_ffmpeg  # type: ignore[import-not-found]

        bundled = imageio_ffmpeg.get_ffmpeg_exe()
        if bundled and Path(bundled).is_file():
            return str(bundled)
    except Exception:
        pass
    return None


def find_ffprobe_executable() -> str | None:
    on_path = shutil.which("ffprobe")
    if on_path:
        return on_path
    ffmpeg_bin = find_ffmpeg_executable()
    if ffmpeg_bin:
        sibling = Path(ffmpeg_bin).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
        if sibling.is_file():
            return str(sibling)
    return None


def _safe_extract_archive(archive_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    if archive_path.suffix == ".zip":
        with zipfile.ZipFile(archive_path, "r") as zf:
            for member in zf.infolist():
                if stat.S_ISLNK(member.external_attr >> 16):
                    raise CompactionError(
                        f"Refusing to extract symlink zip entry: {member.filename}"
                    )
                target = (dest_resolved / member.filename).resolve()
                if dest_resolved not in target.parents and target != dest_resolved:
                    raise CompactionError(
                        f"Refusing to extract unsafe zip entry: {member.filename}"
                    )
            zf.extractall(dest_resolved)
    else:
        with tarfile.open(archive_path, "r:*") as tf:
            for member in tf.getmembers():
                if member.issym() or member.islnk() or member.isdev():
                    raise CompactionError(
                        f"Refusing to extract unsafe tar link/device entry: {member.name}"
                    )
                target = (dest_resolved / member.name).resolve()
                if dest_resolved not in target.parents and target != dest_resolved:
                    raise CompactionError(f"Refusing to extract unsafe tar entry: {member.name}")
            tf.extractall(dest_resolved, filter="data")


def install_ffmpeg(
    dest_dir: Path | None = None,
    *,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> Path:
    """Download and extract a static ffmpeg build into wa-vault's managed cache."""
    global _CACHED_ENCODER
    plat = "linux" if sys.platform.startswith("linux") else sys.platform
    mirrors = FFMPEG_STATIC_MIRRORS.get(plat)
    if not mirrors:
        raise CompactionError(f"Automatic ffmpeg download is not supported on platform '{plat}'.")

    target_dir = (dest_dir or managed_ffmpeg_dir()).resolve()
    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    probe_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"

    with tempfile.TemporaryDirectory(prefix="wa-vault-ffmpeg-") as tmp_raw:
        tmp = Path(tmp_raw)
        archive_path: Path | None = None
        last_err: Exception | None = None

        for url in mirrors:
            ext = ".zip" if url.endswith("zip") else ".tar.xz"
            candidate = tmp / f"ffmpeg{ext}"
            req = urllib.request.Request(url, headers={"User-Agent": "wa-vault"})
            try:
                with (
                    urllib.request.urlopen(req, timeout=45) as resp,
                    candidate.open("wb") as out,
                ):
                    total = int(resp.headers.get("Content-Length") or 0)
                    downloaded = 0
                    while chunk := resp.read(262_144):
                        out.write(chunk)
                        downloaded += len(chunk)
                        if on_progress is not None:
                            on_progress(downloaded, total, "Downloading ffmpeg")
                if total > 0 and downloaded < total:
                    raise OSError(f"Incomplete download ({downloaded}/{total} bytes)")
                archive_path = candidate
                break
            except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
                last_err = exc
                candidate.unlink(missing_ok=True)
                continue

        if archive_path is None:
            raise CompactionError(f"Failed to download ffmpeg from all mirrors: {last_err}")

        extract_root = tmp / "extracted"
        extract_root.mkdir(parents=True, exist_ok=True)
        if on_progress is not None:
            on_progress(1, 1, "Extracting ffmpeg")
        try:
            _safe_extract_archive(archive_path, extract_root)
        except (zipfile.BadZipFile, tarfile.TarError) as exc:
            raise CompactionError("Downloaded ffmpeg archive is corrupted.") from exc

        found_ffmpeg = next((p for p in extract_root.rglob(exe_name) if p.is_file()), None)
        if found_ffmpeg is None:
            raise CompactionError(f"Could not find '{exe_name}' inside downloaded archive.")

        bin_dir = target_dir / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        final_ffmpeg = bin_dir / exe_name
        shutil.copy2(found_ffmpeg, final_ffmpeg)

        found_probe = next((p for p in extract_root.rglob(probe_name) if p.is_file()), None)
        if found_probe is not None:
            shutil.copy2(found_probe, bin_dir / probe_name)

    if os.name != "nt":
        for binary in (target_dir / "bin").iterdir():
            if binary.is_file():
                binary.chmod(binary.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    _CACHED_ENCODER = None
    return final_ffmpeg


def _probe_encoder_usable(ffmpeg_bin: str, encoder: str) -> bool:
    """Verify a hardware encoder actually initializes on this machine."""
    if encoder.startswith("lib"):
        return True
    try:
        res = subprocess.run(
            [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=256x256:d=0.1",
                "-frames:v",
                "1",
                "-c:v",
                encoder,
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            timeout=15,
            shell=False,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return res.returncode == 0


def detect_video_encoder() -> str | None:
    """Return the fastest verified ffmpeg video encoder (GPU preferred, CPU fallback)."""
    global _CACHED_ENCODER
    ffmpeg_bin = find_ffmpeg_executable()
    if ffmpeg_bin is None:
        return None
    with _ENCODER_LOCK:
        if _CACHED_ENCODER is not None and _CACHED_ENCODER[0] == ffmpeg_bin:
            return _CACHED_ENCODER[1]

    try:
        res = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            shell=False,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if res.returncode != 0:
        return None
    stdout = res.stdout
    chosen: str | None = None
    for encoder in _ENCODER_PRIORITY:
        if f" {encoder} " in stdout and _probe_encoder_usable(ffmpeg_bin, encoder):
            chosen = encoder
            break
    with _ENCODER_LOCK:
        _CACHED_ENCODER = (ffmpeg_bin, chosen)
    return chosen


def _encoder_args(encoder: str, crf: int) -> list[str]:
    if encoder == "hevc_nvenc":
        return [
            "-c:v",
            "hevc_nvenc",
            "-rc",
            "vbr",
            "-cq",
            str(crf + 1),
            "-preset",
            "p5",
            "-tag:v",
            "hvc1",
        ]
    if encoder == "h264_nvenc":
        return [
            "-c:v",
            "h264_nvenc",
            "-rc",
            "vbr",
            "-cq",
            str(crf),
            "-preset",
            "p5",
            "-pix_fmt",
            "yuv420p",
        ]
    if encoder == "hevc_qsv":
        return [
            "-c:v",
            "hevc_qsv",
            "-global_quality",
            str(crf + 1),
            "-preset",
            "medium",
            "-tag:v",
            "hvc1",
        ]
    if encoder == "h264_qsv":
        return [
            "-c:v",
            "h264_qsv",
            "-global_quality",
            str(crf),
            "-preset",
            "medium",
            "-pix_fmt",
            "yuv420p",
        ]
    if encoder == "hevc_amf":
        return [
            "-c:v",
            "hevc_amf",
            "-rc",
            "cqp",
            "-qp_i",
            str(crf + 1),
            "-qp_p",
            str(crf + 1),
            "-tag:v",
            "hvc1",
        ]
    if encoder == "h264_amf":
        return [
            "-c:v",
            "h264_amf",
            "-rc",
            "cqp",
            "-qp_i",
            str(crf),
            "-qp_p",
            str(crf),
            "-pix_fmt",
            "yuv420p",
        ]
    if encoder == "hevc_videotoolbox":
        return ["-c:v", "hevc_videotoolbox", "-q:v", "62", "-tag:v", "hvc1"]
    if encoder == "h264_videotoolbox":
        return ["-c:v", "h264_videotoolbox", "-q:v", "65", "-pix_fmt", "yuv420p"]
    if encoder == "libx265":
        return ["-c:v", "libx265", "-crf", str(crf), "-preset", "fast", "-tag:v", "hvc1"]
    if encoder == "libx264":
        return [
            "-c:v",
            "libx264",
            "-crf",
            str(max(18, crf - 1)),
            "-preset",
            "fast",
            "-pix_fmt",
            "yuv420p",
        ]
    return ["-c:v", encoder, "-crf", str(crf), "-preset", "6"]


def compact_video_file(
    src_path: Path,
    dst_path: Path,
    *,
    min_bytes: int = 5 * 1024 * 1024,
    crf: int = 25,
    min_savings_ratio: float = 0.15,
    encoder: str | None = None,
) -> CompactionOutcome:
    """Re-encode a video if it exceeds min_bytes and the output is meaningfully smaller."""
    orig_size = src_path.stat().st_size
    if orig_size < min_bytes:
        return CompactionOutcome(src_path, False, orig_size, orig_size)

    ffmpeg_bin = find_ffmpeg_executable()
    chosen = encoder or detect_video_encoder()
    if ffmpeg_bin is None or chosen is None:
        raise CompactionError("ffmpeg with a supported H.265/H.264/AV1 encoder is not available.")

    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src_path),
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        *_encoder_args(chosen, crf),
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(dst_path),
    ]

    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1800,
            shell=False,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        dst_path.unlink(missing_ok=True)
        return CompactionOutcome(src_path, False, orig_size, orig_size, encoder=chosen)
    if res.returncode != 0 or not dst_path.is_file():
        dst_path.unlink(missing_ok=True)
        return CompactionOutcome(src_path, False, orig_size, orig_size, encoder=chosen)

    new_size = dst_path.stat().st_size
    threshold = int(orig_size * (1.0 - min_savings_ratio))
    if new_size <= 0 or new_size > threshold:
        dst_path.unlink(missing_ok=True)
        return CompactionOutcome(src_path, False, orig_size, orig_size, encoder=chosen)

    return CompactionOutcome(dst_path, True, orig_size, new_size, encoder=chosen)


def compact_image_file(
    src_path: Path,
    dst_path: Path,
    *,
    min_bytes: int = 150 * 1024,
    quality: int = 82,
    min_savings_ratio: float = 0.20,
) -> CompactionOutcome:
    """Convert a large JPEG/PNG photo to visually transparent WebP if at least 20% smaller."""
    orig_size = src_path.stat().st_size
    if orig_size < min_bytes:
        return CompactionOutcome(src_path, False, orig_size, orig_size)

    ffmpeg_bin = find_ffmpeg_executable()
    if ffmpeg_bin is None:
        return CompactionOutcome(src_path, False, orig_size, orig_size)

    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src_path),
        "-frames:v",
        "1",
        "-c:v",
        "libwebp",
        "-quality",
        str(quality),
        str(dst_path),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=60, shell=False, check=False)
    except (subprocess.TimeoutExpired, OSError):
        dst_path.unlink(missing_ok=True)
        return CompactionOutcome(src_path, False, orig_size, orig_size, encoder="libwebp")
    if res.returncode != 0 or not dst_path.is_file():
        dst_path.unlink(missing_ok=True)
        return CompactionOutcome(src_path, False, orig_size, orig_size, encoder="libwebp")

    new_size = dst_path.stat().st_size
    threshold = int(orig_size * (1.0 - min_savings_ratio))
    if new_size <= 0 or new_size > threshold:
        dst_path.unlink(missing_ok=True)
        return CompactionOutcome(src_path, False, orig_size, orig_size, encoder="libwebp")

    return CompactionOutcome(dst_path, True, orig_size, new_size, encoder="libwebp")


def compact_audio_file(
    src_path: Path,
    dst_path: Path,
    *,
    min_bytes: int = 512 * 1024,
    bitrate: str = "64k",
    min_savings_ratio: float = 0.20,
) -> CompactionOutcome:
    """Convert large MP3/M4A/WAV audio to 64 kbps VBR Opus if at least 20% smaller."""
    orig_size = src_path.stat().st_size
    if orig_size < min_bytes:
        return CompactionOutcome(src_path, False, orig_size, orig_size)

    ffmpeg_bin = find_ffmpeg_executable()
    if ffmpeg_bin is None:
        return CompactionOutcome(src_path, False, orig_size, orig_size)

    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src_path),
        "-vn",
        "-c:a",
        "libopus",
        "-b:a",
        bitrate,
        "-vbr",
        "on",
        "-compression_level",
        "10",
        str(dst_path),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=300, shell=False, check=False)
    except (subprocess.TimeoutExpired, OSError):
        dst_path.unlink(missing_ok=True)
        return CompactionOutcome(src_path, False, orig_size, orig_size, encoder="libopus")
    if res.returncode != 0 or not dst_path.is_file():
        dst_path.unlink(missing_ok=True)
        return CompactionOutcome(src_path, False, orig_size, orig_size, encoder="libopus")

    new_size = dst_path.stat().st_size
    threshold = int(orig_size * (1.0 - min_savings_ratio))
    if new_size <= 0 or new_size > threshold:
        dst_path.unlink(missing_ok=True)
        return CompactionOutcome(src_path, False, orig_size, orig_size, encoder="libopus")

    return CompactionOutcome(dst_path, True, orig_size, new_size, encoder="libopus")


def compact_archive_videos(
    archive_path: Path,
    *,
    min_bytes: int = 5 * 1024 * 1024,
    crf: int = 25,
    min_savings_ratio: float = 0.15,
    compact_images: bool = False,
    image_min_bytes: int = 150 * 1024,
    compact_audio: bool = False,
    audio_min_bytes: int = 512 * 1024,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> ArchiveCompactionSummary:
    """Compact eligible uncompacted video, photo, and non-Opus audio blobs in a .waarchive."""
    encoder = detect_video_encoder()
    if encoder is None:
        raise CompactionError(
            "ffmpeg is required for media compaction. Run 'wa-vault setup-ffmpeg'."
        )

    conn = open_rw(archive_path)
    compacted_count = 0
    images_compacted = 0
    audio_compacted = 0
    skipped_count = 0
    total_saved = 0

    try:
        video_rows = conn.execute(
            """
            SELECT rowid, sha256, mime_type, original_name, original_path,
                   byte_size, width, height, duration_ms
            FROM media
            WHERE mime_type LIKE 'video/%'
              AND is_compacted = 0
              AND byte_size >= ?
            ORDER BY byte_size DESC
            """,
            (min_bytes,),
        ).fetchall()

        image_rows = (
            conn.execute(
                """
                SELECT rowid, sha256, mime_type, original_name, original_path,
                       byte_size, width, height, duration_ms
                FROM media
                WHERE mime_type IN ('image/jpeg', 'image/png')
                  AND is_compacted = 0
                  AND byte_size >= ?
                ORDER BY byte_size DESC
                """,
                (image_min_bytes,),
            ).fetchall()
            if compact_images
            else []
        )

        audio_rows = (
            conn.execute(
                """
                SELECT rowid, sha256, mime_type, original_name, original_path,
                       byte_size, width, height, duration_ms
                FROM media
                WHERE mime_type IN (
                    'audio/mpeg', 'audio/mp4', 'audio/x-m4a',
                    'audio/aac', 'audio/wav', 'audio/x-wav'
                )
                  AND is_compacted = 0
                  AND byte_size >= ?
                ORDER BY byte_size DESC
                """,
                (audio_min_bytes,),
            ).fetchall()
            if compact_audio
            else []
        )

        total = len(video_rows) + len(image_rows) + len(audio_rows)
        if total == 0:
            return ArchiveCompactionSummary(0, 0, 0, 0, encoder, 0, 0)

        conn.execute("PRAGMA journal_mode = WAL;")

        def _replace_blob(row, dst_file: Path, new_mime: str, new_ext: str | None = None) -> None:
            old_sha = row["sha256"]
            new_sha, new_size = hash_file_sha256(dst_file)
            orig_name = row["original_name"]
            if orig_name and new_ext:
                orig_name = str(Path(orig_name).with_suffix(new_ext))
            existing_new = conn.execute(
                "SELECT 1 FROM media WHERE sha256 = ?", (new_sha,)
            ).fetchone()
            if existing_new is None:
                cur = conn.execute(
                    """
                    INSERT INTO media (
                        sha256, mime_type, original_name, original_path,
                        byte_size, width, height, duration_ms, is_compacted, data
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, zeroblob(?))
                    """,
                    (
                        new_sha,
                        new_mime,
                        orig_name,
                        row["original_path"],
                        new_size,
                        row["width"],
                        row["height"],
                        row["duration_ms"],
                        new_size,
                    ),
                )
                new_rowid = cur.lastrowid
                if new_rowid is not None and new_size > 0:
                    with (
                        conn.blobopen("media", "data", new_rowid, readonly=False) as blob,
                        dst_file.open("rb") as in_fp,
                    ):
                        while chunk := in_fp.read(BLOB_CHUNK_SIZE):
                            blob.write(chunk)
            conn.execute(
                "UPDATE messages SET media_sha256 = ? WHERE media_sha256 = ?",
                (new_sha, old_sha),
            )
            if new_sha != old_sha:
                conn.execute("DELETE FROM media WHERE sha256 = ?", (old_sha,))

        step = 0
        cpu_count = os.cpu_count() or 4
        video_workers = 2 if not encoder.startswith("lib") else min(3, max(1, cpu_count // 2))
        image_workers = min(8, cpu_count)

        with tempfile.TemporaryDirectory(prefix="wa-vault-compact-") as tmp:
            tmp_dir = Path(tmp)

            # Process videos in parallel chunks (extract -> parallel encode -> single-thread DB write).
            for offset in range(0, len(video_rows), video_workers * 4):
                chunk_rows = video_rows[offset : offset + video_workers * 4]
                extracted: list[tuple[Any, Path, Path, str]] = []
                for idx, row in enumerate(chunk_rows, start=offset + 1):
                    label = row["original_name"] or row["sha256"][:12]
                    src_file = tmp_dir / f"in_v_{idx}.mp4"
                    dst_file = tmp_dir / f"out_v_{idx}.mp4"
                    with (
                        conn.blobopen("media", "data", int(row["rowid"]), readonly=True) as blob,
                        src_file.open("wb") as out_fp,
                    ):
                        while chunk := blob.read(BLOB_CHUNK_SIZE):
                            out_fp.write(chunk)
                    extracted.append((row, src_file, dst_file, label))

                def _encode_video(
                    item: tuple[Any, Path, Path, str],
                ) -> tuple[Any, Path, str, CompactionOutcome]:
                    row_i, src_i, dst_i, lbl_i = item
                    out_i = compact_video_file(
                        src_i,
                        dst_i,
                        min_bytes=min_bytes,
                        crf=crf,
                        min_savings_ratio=min_savings_ratio,
                        encoder=encoder,
                    )
                    src_i.unlink(missing_ok=True)
                    return row_i, dst_i, lbl_i, out_i

                with ThreadPoolExecutor(max_workers=video_workers) as pool:
                    for fut in as_completed([pool.submit(_encode_video, it) for it in extracted]):
                        row_i, dst_i, lbl_i, outcome = fut.result()
                        step += 1
                        if not outcome.compacted:
                            skipped_count += 1
                            if on_progress is not None:
                                on_progress(
                                    step, total, f"Skipped {lbl_i} (savings below threshold)"
                                )
                            continue
                        _replace_blob(row_i, dst_i, "video/mp4")
                        dst_i.unlink(missing_ok=True)
                        compacted_count += 1
                        total_saved += outcome.bytes_saved
                        if on_progress is not None:
                            on_progress(
                                step,
                                total,
                                f"Compacted {lbl_i}: {outcome.original_bytes:,} -> {outcome.final_bytes:,} B",
                            )
                conn.commit()

            # Process photos in parallel across CPU cores.
            for offset in range(0, len(image_rows), image_workers * 8):
                chunk_rows = image_rows[offset : offset + image_workers * 8]
                extracted_imgs: list[tuple[Any, Path, Path, str]] = []
                for idx, row in enumerate(chunk_rows, start=offset + 1):
                    label = row["original_name"] or row["sha256"][:12]
                    ext = ".png" if row["mime_type"] == "image/png" else ".jpg"
                    src_file = tmp_dir / f"in_i_{idx}{ext}"
                    dst_file = tmp_dir / f"out_i_{idx}.webp"
                    with (
                        conn.blobopen("media", "data", int(row["rowid"]), readonly=True) as blob,
                        src_file.open("wb") as out_fp,
                    ):
                        while chunk := blob.read(BLOB_CHUNK_SIZE):
                            out_fp.write(chunk)
                    extracted_imgs.append((row, src_file, dst_file, label))

                def _encode_image(
                    item: tuple[Any, Path, Path, str],
                ) -> tuple[Any, Path, str, CompactionOutcome]:
                    row_i, src_i, dst_i, lbl_i = item
                    out_i = compact_image_file(src_i, dst_i, min_bytes=image_min_bytes)
                    src_i.unlink(missing_ok=True)
                    return row_i, dst_i, lbl_i, out_i

                with ThreadPoolExecutor(max_workers=image_workers) as pool:
                    for fut in as_completed(
                        [pool.submit(_encode_image, it) for it in extracted_imgs]
                    ):
                        row_i, dst_i, lbl_i, outcome = fut.result()
                        step += 1
                        if not outcome.compacted:
                            skipped_count += 1
                            if on_progress is not None:
                                on_progress(step, total, f"Skipped photo {lbl_i}")
                            continue
                        _replace_blob(row_i, dst_i, "image/webp", ".webp")
                        dst_i.unlink(missing_ok=True)
                        images_compacted += 1
                        total_saved += outcome.bytes_saved
                        if on_progress is not None:
                            on_progress(
                                step,
                                total,
                                f"Optimized photo {lbl_i}: {outcome.original_bytes:,} -> {outcome.final_bytes:,} B",
                            )
                conn.commit()

            # Process large non-Opus audio files (MP3/M4A/WAV) -> 64k Opus in parallel.
            for offset in range(0, len(audio_rows), image_workers * 4):
                chunk_rows = audio_rows[offset : offset + image_workers * 4]
                extracted_aud: list[tuple[Any, Path, Path, str]] = []
                for idx, row in enumerate(chunk_rows, start=offset + 1):
                    label = row["original_name"] or row["sha256"][:12]
                    ext = Path(label).suffix.lower() if "." in label else ".mp3"
                    if len(ext) > 6 or not ext.startswith("."):
                        ext = ".mp3"
                    src_file = tmp_dir / f"in_a_{idx}{ext}"
                    dst_file = tmp_dir / f"out_a_{idx}.ogg"
                    with (
                        conn.blobopen("media", "data", int(row["rowid"]), readonly=True) as blob,
                        src_file.open("wb") as out_fp,
                    ):
                        while chunk := blob.read(BLOB_CHUNK_SIZE):
                            out_fp.write(chunk)
                    extracted_aud.append((row, src_file, dst_file, label))

                def _encode_audio(
                    item: tuple[Any, Path, Path, str],
                ) -> tuple[Any, Path, str, CompactionOutcome]:
                    row_i, src_i, dst_i, lbl_i = item
                    out_i = compact_audio_file(src_i, dst_i, min_bytes=audio_min_bytes)
                    src_i.unlink(missing_ok=True)
                    return row_i, dst_i, lbl_i, out_i

                with ThreadPoolExecutor(max_workers=image_workers) as pool:
                    for fut in as_completed(
                        [pool.submit(_encode_audio, it) for it in extracted_aud]
                    ):
                        row_i, dst_i, lbl_i, outcome = fut.result()
                        step += 1
                        if not outcome.compacted:
                            skipped_count += 1
                            if on_progress is not None:
                                on_progress(step, total, f"Skipped audio {lbl_i}")
                            continue
                        _replace_blob(row_i, dst_i, "audio/ogg; codecs=opus", ".opus")
                        dst_i.unlink(missing_ok=True)
                        audio_compacted += 1
                        total_saved += outcome.bytes_saved
                        if on_progress is not None:
                            on_progress(
                                step,
                                total,
                                f"Optimized audio {lbl_i}: {outcome.original_bytes:,} -> {outcome.final_bytes:,} B",
                            )
                conn.commit()

        if compacted_count > 0 or images_compacted > 0 or audio_compacted > 0:
            if on_progress is not None:
                on_progress(total, total, "Running SQLite VACUUM to shrink file on disk...")
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('compacted', '1')")
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            conn.execute("PRAGMA journal_mode = DELETE;")
            conn.execute("VACUUM;")
        else:
            finalize_single_file(conn)

        return ArchiveCompactionSummary(
            candidates=total,
            compacted=compacted_count,
            skipped=skipped_count,
            bytes_saved=total_saved,
            encoder=encoder,
            images_compacted=images_compacted,
            audio_compacted=audio_compacted,
        )
    finally:
        conn.close()
