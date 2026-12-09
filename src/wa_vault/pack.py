"""Single-file WAVPACK1 portable archive format, selective media unpacker, and favorites I/O."""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PACK_MAGIC = b"WAVPACK1"
PACK_HEADER_STRUCT = struct.Struct("<8sQQ")
PACK_HEADER_SIZE = PACK_HEADER_STRUCT.size  # 24 bytes
STREAM_CHUNK_SIZE = 262_144  # 256 KiB

VALID_MEDIA_KINDS: tuple[str, ...] = ("photos", "videos", "audio", "stickers", "documents")

_UNSAFE_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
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


@dataclass(frozen=True)
class UnpackSummary:
    output_dir: Path
    extracted: int
    skipped: int
    total_bytes: int


def classify_media_kind(mime_type: str | None, msg_types: set[str] | None = None) -> str:
    """Classify a media blob into one of the five user-facing extraction categories."""
    mtypes = msg_types or set()
    mime = (mime_type or "").lower()
    if "sticker" in mtypes and "image" not in mtypes:
        return "stickers"
    if "video" in mtypes or "gif" in mtypes or mime.startswith("video/"):
        return "videos"
    if "audio" in mtypes or mime.startswith("audio/"):
        return "audio"
    if "image" in mtypes or mime.startswith("image/"):
        if mime == "image/webp" and "sticker" in mtypes:
            return "stickers"
        return "photos"
    return "documents"


def sanitize_export_filename(name: str, fallback: str) -> str:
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


def _file_matches_sha256(path: Path, expected_sha: str) -> bool:
    if len(expected_sha) != 64:
        return True
    h = hashlib.sha256()
    try:
        with path.open("rb") as fp:
            while True:
                chunk = fp.read(STREAM_CHUNK_SIZE)
                if not chunk:
                    break
                h.update(chunk)
    except OSError:
        return False
    return h.hexdigest().lower() == expected_sha.lower()


def read_pack_header(pack_path: Path) -> tuple[int, int]:
    """Read and validate the 24-byte WAVPACK1 header, returning (index_offset, index_length)."""
    with pack_path.open("rb") as fp:
        raw = fp.read(PACK_HEADER_SIZE)
    if len(raw) != PACK_HEADER_SIZE:
        raise ValueError("Invalid WAVPACK1 archive: truncated header.")
    magic, index_offset, index_length = PACK_HEADER_STRUCT.unpack(raw)
    if magic != PACK_MAGIC:
        raise ValueError("Invalid WAVPACK1 archive: unrecognized magic header.")
    file_size = pack_path.stat().st_size
    if index_offset < PACK_HEADER_SIZE or index_offset + index_length > file_size:
        raise ValueError("Invalid WAVPACK1 archive: index bounds exceed file size.")
    return index_offset, index_length


def read_pack_index(pack_path: Path) -> dict[str, Any]:
    """Read and parse the JSON metadata/message/media index from a WAVPACK1 file."""
    index_offset, index_length = read_pack_header(pack_path)
    with pack_path.open("rb") as fp:
        fp.seek(index_offset)
        raw = fp.read(index_length)
    return json.loads(raw.decode("utf-8"))


def iter_pack_slice(
    pack_path: Path,
    blob_offset: int,
    blob_size: int,
    *,
    start: int = 0,
    end: int | None = None,
    chunk_size: int = STREAM_CHUNK_SIZE,
) -> Iterator[bytes]:
    """Stream an inclusive byte range [start, end] inside a media blob stored in a WAVPACK1 file."""
    if blob_size <= 0:
        return
    last = blob_size - 1 if end is None else min(end, blob_size - 1)
    remaining = (last - start) + 1
    if start < 0 or remaining <= 0:
        return
    with pack_path.open("rb") as fp:
        fp.seek(blob_offset + start)
        while remaining > 0:
            chunk = fp.read(min(chunk_size, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def unpack_media_from_pack(
    pack_path: Path,
    dest_dir: Path,
    *,
    kinds: set[str] | None = None,
    organize_by_kind: bool = False,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> UnpackSummary:
    """Extract selected media categories from archive.pack into dest_dir."""
    index = read_pack_index(pack_path)
    media_index: dict[str, dict[str, Any]] = index.get("media_index") or {}

    allowed = {k.lower() for k in kinds} if kinds else set(VALID_MEDIA_KINDS)
    selected: list[tuple[str, dict[str, Any]]] = [
        (sha, entry)
        for sha, entry in media_index.items()
        if str(entry.get("kind") or "documents").lower() in allowed
    ]
    selected.sort(key=lambda item: int(item[1].get("offset", 0)))

    dest_dir.mkdir(parents=True, exist_ok=True)
    file_size = pack_path.stat().st_size
    total = len(selected)
    extracted = 0
    skipped = 0
    total_bytes = 0
    seen_names: dict[Path, set[str]] = {}

    with pack_path.open("rb") as src_fp:
        for idx, (sha, entry) in enumerate(selected, start=1):
            offset = int(entry["offset"])
            size = int(entry["size"])
            if offset < PACK_HEADER_SIZE or size < 0 or offset + size > file_size:
                raise ValueError(f"Corrupt WAVPACK1 entry bounds for {sha[:12]}.")
            kind = str(entry.get("kind") or "documents").lower()
            hash_filename = sanitize_export_filename(
                str(entry.get("filename") or f"{sha[:20]}.bin"),
                f"{sha[:20]}.bin",
            )

            if organize_by_kind:
                target_dir = dest_dir / kind
                target_dir.mkdir(parents=True, exist_ok=True)
                dir_seen = seen_names.setdefault(target_dir, set())
                orig_name = entry.get("name")
                if orig_name:
                    base = sanitize_export_filename(str(orig_name), hash_filename)
                    # Keep the file extension aligned with the packed MIME extension.
                    expected_ext = Path(hash_filename).suffix
                    if expected_ext and Path(base).suffix.lower() != expected_ext.lower():
                        base = f"{Path(base).stem}{expected_ext}"
                    out_path = target_dir / base
                    name_key = base.lower()
                    if name_key in dir_seen or (
                        out_path.is_file()
                        and (
                            out_path.stat().st_size != size
                            or not _file_matches_sha256(out_path, sha)
                        )
                    ):
                        alt = f"{Path(base).stem}_{sha[:8]}{Path(base).suffix}"
                        out_path = target_dir / alt
                        name_key = alt.lower()
                    dir_seen.add(name_key)
                else:
                    out_path = target_dir / hash_filename
                    dir_seen.add(hash_filename.lower())
            else:
                out_path = dest_dir / hash_filename

            if (
                out_path.is_file()
                and out_path.stat().st_size == size
                and _file_matches_sha256(out_path, sha)
            ):
                skipped += 1
            else:
                src_fp.seek(offset)
                remaining = size
                digest = hashlib.sha256()
                tmp_path = out_path.with_name(f".{out_path.name}.{os.getpid()}.tmp")
                try:
                    with tmp_path.open("wb") as out_fp:
                        while remaining > 0:
                            buf = src_fp.read(min(STREAM_CHUNK_SIZE, remaining))
                            if not buf:
                                raise ValueError(
                                    f"Unexpected EOF extracting {sha[:12]} from archive.pack."
                                )
                            digest.update(buf)
                            out_fp.write(buf)
                            remaining -= len(buf)
                        out_fp.flush()
                    if len(sha) == 64 and digest.hexdigest().lower() != sha.lower():
                        raise ValueError(
                            f"SHA-256 verification failed while extracting {out_path.name}."
                        )
                    os.replace(tmp_path, out_path)
                except BaseException:
                    with suppress(OSError):
                        tmp_path.unlink(missing_ok=True)
                    raise
                extracted += 1
                total_bytes += size

            if on_progress is not None and (idx % 10 == 0 or idx == total):
                on_progress(idx, total, out_path.name)

    return UnpackSummary(
        output_dir=dest_dir,
        extracted=extracted,
        skipped=skipped,
        total_bytes=total_bytes,
    )


def read_favorites_file(fav_path: Path) -> dict[str, bool]:
    """Load persisted starred message overrides from media/favorites.json."""
    if not fav_path.is_file():
        return {}
    try:
        data = json.loads(fav_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    stars = data.get("starred") if isinstance(data, dict) else None
    if isinstance(stars, dict):
        return {str(k): bool(v) for k, v in stars.items()}
    if isinstance(stars, list):
        return {str(k): True for k in stars}
    return {}


def write_favorites_file(fav_path: Path, starred_map: dict[str, bool]) -> None:
    """Atomically save starred message state to media/favorites.json."""
    fav_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "starred": {str(k): bool(v) for k, v in starred_map.items()},
    }
    tmp_path = fav_path.with_name(f".{fav_path.name}.{os.getpid()}.tmp")
    with tmp_path.open("w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(tmp_path, fav_path)
