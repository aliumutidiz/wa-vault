"""ADB device discovery, database lookup, and selective media pulls."""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path


class AdbError(RuntimeError):
    """Raised when an ADB operation fails or no authorized device is connected."""


@dataclass(frozen=True)
class AdbDevice:
    serial: str
    state: str
    model: str | None = None


@dataclass(frozen=True)
class RemoteDatabase:
    db_path: str
    media_root: str
    flavor: str


@dataclass(frozen=True)
class EnvironmentStatus:
    adb_available: bool
    adb_path: str | None
    ffmpeg_available: bool
    ffprobe_available: bool
    devices: list[AdbDevice]


CANDIDATE_DATABASES: tuple[RemoteDatabase, ...] = (
    RemoteDatabase(
        db_path="/sdcard/Android/media/com.whatsapp/WhatsApp/Databases/msgstore.db.crypt15",
        media_root="/sdcard/Android/media/com.whatsapp/WhatsApp",
        flavor="whatsapp",
    ),
    RemoteDatabase(
        db_path="/sdcard/Android/media/com.whatsapp.w4b/WhatsApp Business/Databases/msgstore.db.crypt15",
        media_root="/sdcard/Android/media/com.whatsapp.w4b/WhatsApp Business",
        flavor="whatsapp_business",
    ),
    RemoteDatabase(
        db_path="/sdcard/WhatsApp/Databases/msgstore.db.crypt15",
        media_root="/sdcard/WhatsApp",
        flavor="legacy",
    ),
)


PLATFORM_TOOLS_URLS: dict[str, str] = {
    "win32": "https://dl.google.com/android/repository/platform-tools-latest-windows.zip",
    "darwin": "https://dl.google.com/android/repository/platform-tools-latest-darwin.zip",
    "linux": "https://dl.google.com/android/repository/platform-tools-latest-linux.zip",
}


def managed_platform_tools_dir() -> Path:
    """Return the user-scoped directory where wa-vault caches downloaded Platform Tools."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "wa-vault" / "platform-tools"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "wa-vault" / "platform-tools"
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
    return base / "wa-vault" / "platform-tools"


def platform_tools_download_url(platform: str | None = None) -> str:
    plat = platform or sys.platform
    if plat.startswith("linux"):
        plat = "linux"
    url = PLATFORM_TOOLS_URLS.get(plat)
    if url is None:
        raise AdbError(f"Automatic Platform Tools download is not supported on platform '{plat}'.")
    return url


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            target = (dest_resolved / member.filename).resolve()
            if dest_resolved not in target.parents and target != dest_resolved:
                raise AdbError(f"Refusing to extract unsafe zip entry: {member.filename}")
        zf.extractall(dest_resolved)


def install_platform_tools(
    dest_dir: Path | None = None,
    *,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> Path:
    """Download and extract official Google Android Platform Tools (adb)."""
    url = platform_tools_download_url()
    target_dir = (dest_dir or managed_platform_tools_dir()).resolve()
    exe_name = "adb.exe" if os.name == "nt" else "adb"
    target_dir.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="wa-vault-adb-") as tmp_raw:
        tmp = Path(tmp_raw)
        zip_path = tmp / "platform-tools.zip"

        req = urllib.request.Request(url, headers={"User-Agent": "wa-vault"})
        try:
            with urllib.request.urlopen(req, timeout=120) as resp, zip_path.open("wb") as out:
                total = int(resp.headers.get("Content-Length") or 0)
                downloaded = 0
                while chunk := resp.read(131_072):
                    out.write(chunk)
                    downloaded += len(chunk)
                    if on_progress is not None:
                        on_progress(downloaded, total, "Downloading Android Platform Tools")
        except (urllib.error.URLError, OSError) as exc:
            raise AdbError(f"Failed to download Android Platform Tools: {exc}") from exc

        extract_root = tmp / "extracted"
        extract_root.mkdir(parents=True, exist_ok=True)
        if on_progress is not None:
            on_progress(1, 1, "Extracting platform-tools")
        try:
            _safe_extract_zip(zip_path, extract_root)
        except zipfile.BadZipFile as exc:
            raise AdbError("Downloaded Platform Tools archive is corrupted.") from exc

        extracted_tools = extract_root / "platform-tools"
        if not extracted_tools.is_dir():
            raise AdbError("Unexpected Platform Tools archive layout (missing platform-tools/).")

        if target_dir.exists():
            shutil.rmtree(target_dir)
        shutil.move(str(extracted_tools), str(target_dir))

    adb_bin = target_dir / exe_name
    if not adb_bin.is_file():
        raise AdbError(f"Extraction finished but '{exe_name}' was not found in {target_dir}.")

    if os.name != "nt":
        for binary in target_dir.iterdir():
            if binary.is_file() and not binary.suffix:
                mode = binary.stat().st_mode
                binary.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    return adb_bin


def find_adb_executable() -> str | None:
    """Locate adb from WA_VAULT_ADB, PATH, wa-vault's managed cache, or standard Android SDK paths."""
    override = os.environ.get("WA_VAULT_ADB")
    if override and Path(override).is_file():
        return override

    on_path = shutil.which("adb")
    if on_path:
        return on_path

    exe_name = "adb.exe" if os.name == "nt" else "adb"
    candidates: list[Path] = [managed_platform_tools_dir() / exe_name]
    for env_var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        root = os.environ.get(env_var)
        if root:
            candidates.append(Path(root) / "platform-tools" / exe_name)

    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "Android" / "Sdk" / "platform-tools" / exe_name)
    else:
        home = Path.home()
        candidates.append(home / "Library" / "Android" / "sdk" / "platform-tools" / exe_name)
        candidates.append(home / "Android" / "Sdk" / "platform-tools" / exe_name)

    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def _adb_cmd(args: list[str], serial: str | None = None) -> list[str]:
    adb_bin = find_adb_executable()
    if adb_bin is None:
        raise AdbError("adb executable not found in PATH or standard Android SDK directories.")
    cmd = [adb_bin]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    return cmd


def _run(
    cmd: list[str],
    *,
    input_text: str | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    # Send raw UTF-8 bytes over stdin so Windows never translates LF into CRLF for Android sh.
    stdin_bytes = input_text.encode("utf-8") if input_text is not None else None
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_bytes,
            capture_output=True,
            timeout=timeout,
            shell=False,
            check=False,
        )
    except FileNotFoundError as exc:
        raise AdbError("adb executable not found in PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise AdbError(f"ADB command timed out after {timeout}s.") from exc
    return subprocess.CompletedProcess(
        args=proc.args,
        returncode=proc.returncode,
        stdout=proc.stdout.decode("utf-8", errors="replace"),
        stderr=proc.stderr.decode("utf-8", errors="replace"),
    )


def parse_adb_devices(output: str) -> list[AdbDevice]:
    devices: list[AdbDevice] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        model = None
        for token in parts[2:]:
            if token.startswith("model:"):
                model = token.split(":", 1)[1].replace("_", " ")
                break
        devices.append(AdbDevice(serial=serial, state=state, model=model))
    return devices


def list_devices() -> list[AdbDevice]:
    adb_bin = find_adb_executable()
    if adb_bin is None:
        return []
    result = _run([adb_bin, "devices", "-l"], timeout=15)
    if result.returncode != 0:
        return []
    return parse_adb_devices(result.stdout)


def check_environment() -> EnvironmentStatus:
    adb_path = find_adb_executable()
    ffmpeg_path = shutil.which("ffmpeg")
    ffprobe_path = shutil.which("ffprobe")
    devices = list_devices() if adb_path else []
    return EnvironmentStatus(
        adb_available=adb_path is not None,
        adb_path=adb_path,
        ffmpeg_available=ffmpeg_path is not None,
        ffprobe_available=ffprobe_path is not None,
        devices=devices,
    )


def resolve_authorized_serial(serial: str | None = None) -> str:
    devices = list_devices()
    if not devices:
        raise AdbError("No Android device detected via ADB.")
    if serial:
        for dev in devices:
            if dev.serial == serial:
                if dev.state != "device":
                    raise AdbError(
                        f"Device {serial} is '{dev.state}'. Accept the USB debugging prompt on the phone."
                    )
                return serial
        raise AdbError(f"Device '{serial}' is not connected.")

    authorized = [d for d in devices if d.state == "device"]
    if not authorized:
        states = ", ".join(f"{d.serial} ({d.state})" for d in devices)
        raise AdbError(f"No authorized ADB device available: {states}")
    return authorized[0].serial


def check_remote_files(
    remote_paths: list[str],
    serial: str | None = None,
    batch_size: int = 200,
) -> set[str]:
    """Return the subset of remote_paths that exist as regular files on the device.

    Paths are fed over stdin so spaces, quotes, and long path lists never hit
    shell parsing quirks or Android argv length limits.
    """
    if not remote_paths:
        return set()

    existing: set[str] = set()
    # Explicit exit 0 avoids inheriting a non-zero exit status when the final path does not exist.
    script = 'while IFS= read -r p; do if [ -f "$p" ]; then printf "%s\\n" "$p"; fi; done; exit 0'

    for offset in range(0, len(remote_paths), batch_size):
        chunk = remote_paths[offset : offset + batch_size]
        payload = "\n".join(chunk) + "\n"
        res = _run(_adb_cmd(["shell", script], serial), input_text=payload, timeout=60)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            raise AdbError(f"Failed to check remote files on device: {detail}")
        for line in res.stdout.splitlines():
            cleaned = line.rstrip("\r")
            if cleaned:
                existing.add(cleaned)
    return existing


def find_msgstore(serial: str | None = None) -> RemoteDatabase:
    resolved = resolve_authorized_serial(serial)
    candidates = [c.db_path for c in CANDIDATE_DATABASES]
    found = check_remote_files(candidates, serial=resolved)
    for candidate in CANDIDATE_DATABASES:
        if candidate.db_path in found:
            return candidate
    searched = ", ".join(candidates)
    raise AdbError(f"Could not find msgstore.db.crypt15 on device. Checked: {searched}")


def pull_file(remote_path: str, local_path: Path, serial: str | None = None) -> Path:
    local_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = local_path.with_name(local_path.name + ".part")
    tmp_path.unlink(missing_ok=True)
    try:
        res = _run(_adb_cmd(["pull", remote_path, str(tmp_path)], serial), timeout=600)
        if res.returncode != 0 or not tmp_path.exists():
            detail = (res.stderr or res.stdout).strip()
            raise AdbError(f"Failed to pull '{remote_path}': {detail}")
        os.replace(tmp_path, local_path)
        return local_path
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def normalize_relative_media_path(raw_path: str) -> str:
    """Normalize a WhatsApp DB file_path to a POSIX relative path under the WhatsApp root."""
    cleaned = raw_path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")

    markers = (
        "Android/media/com.whatsapp/WhatsApp/",
        "Android/media/com.whatsapp.w4b/WhatsApp Business/",
        "WhatsApp/",
    )
    for marker in markers:
        idx = cleaned.find(marker)
        if idx != -1:
            cleaned = cleaned[idx + len(marker) :]
            break
    return cleaned


def list_remote_files_under(
    remote_dir: str,
    serial: str | None = None,
) -> set[str] | None:
    """List all regular files under remote_dir in a single ADB shell call.

    Returns None if `find` fails or times out so callers fall back to batched existence checks.
    """
    quoted = shlex.quote(remote_dir.rstrip("/"))
    script = f"if [ -d {quoted} ]; then find {quoted} -type f 2>/dev/null; else exit 2; fi"
    try:
        res = _run(_adb_cmd(["shell", script], serial), timeout=180)
    except AdbError:
        return None
    if res.returncode != 0:
        return None
    found: set[str] = set()
    for line in res.stdout.splitlines():
        cleaned = line.rstrip("\r")
        if cleaned.startswith("/"):
            found.add(cleaned)
    return found if found else None


def _stream_tar_batch(
    media_root: str,
    relative_paths: list[str],
    dest_dir: Path,
    *,
    serial: str | None = None,
    on_file: Callable[[str], None] | None = None,
) -> dict[str, Path]:
    """Stream multiple files in a single `adb exec-out tar` binary stream.

    Avoids spawning one `adb.exe` process per file, giving 10x-30x faster transfers
    when pulling thousands of WhatsApp images, stickers, and voice notes.
    """
    if not relative_paths:
        return {}

    dest_resolved = dest_dir.resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)
    pulled: dict[str, Path] = {}

    # Split into ~24 KB command-line chunks so we stay safely below Android's adb buffer limit.
    chunks: list[list[str]] = []
    cur_chunk: list[str] = []
    cur_bytes = 0
    for rel in relative_paths:
        quoted_len = len(shlex.quote(rel)) + 1
        if cur_chunk and (cur_bytes + quoted_len > 24_000 or len(cur_chunk) >= 250):
            chunks.append(cur_chunk)
            cur_chunk = []
            cur_bytes = 0
        cur_chunk.append(rel)
        cur_bytes += quoted_len
    if cur_chunk:
        chunks.append(cur_chunk)

    root_quoted = shlex.quote(media_root.rstrip("/"))
    for chunk in chunks:
        # Prefix with ./ so relative paths starting with '-' cannot be parsed as tar flags.
        args_str = " ".join(shlex.quote(f"./{p.lstrip('/')}") for p in chunk)
        remote_cmd = f"tar -cf - -C {root_quoted} {args_str}"
        cmd = _adb_cmd(["exec-out", remote_cmd], serial)
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            shell=False,
        )
        try:
            assert proc.stdout is not None
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                for member in tf:
                    if not member.isfile():
                        continue
                    rel_norm = normalize_relative_media_path(member.name)
                    safe_parts = [
                        part for part in rel_norm.split("/") if part and part not in (".", "..")
                    ]
                    if not safe_parts:
                        continue
                    target = dest_resolved.joinpath(*safe_parts).resolve()
                    if dest_resolved not in target.parents and target != dest_resolved:
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src_fp = tf.extractfile(member)
                    if src_fp is None:
                        continue
                    with src_fp, target.open("wb") as out_fp:
                        shutil.copyfileobj(src_fp, out_fp, length=262_144)
                    pulled[rel_norm] = target
                    if on_file is not None:
                        on_file(rel_norm)
        except (tarfile.TarError, OSError):
            pass
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    return pulled


def pull_known_media_files(
    media_root: str,
    relative_paths: list[str],
    dest_dir: Path,
    *,
    serial: str | None = None,
    max_workers: int = 10,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> tuple[dict[str, Path], list[str]]:
    """Pull a list of relative media paths known to exist on the device.

    Uses single-stream `adb exec-out tar` first and falls back to parallel `adb pull`
    only for any files not delivered by the tar stream.
    """
    if not relative_paths:
        return {}, []
    resolved_serial = resolve_authorized_serial(serial)
    root = media_root.rstrip("/")
    total = len(relative_paths)
    completed = 0

    def _tick(rel: str) -> None:
        nonlocal completed
        completed += 1
        if on_progress is not None:
            on_progress(completed, total, rel)

    pulled = _stream_tar_batch(
        root,
        relative_paths,
        dest_dir,
        serial=resolved_serial,
        on_file=_tick,
    )

    remaining = [rel for rel in relative_paths if rel not in pulled]
    failed: list[str] = []

    if remaining:

        def _pull_one(rel: str) -> tuple[str, Path | None]:
            safe_parts = [part for part in rel.split("/") if part and part not in (".", "..")]
            target = dest_dir.joinpath(*safe_parts)
            try:
                pull_file(f"{root}/{rel}", target, serial=resolved_serial)
                return rel, target
            except AdbError:
                return rel, None

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(_pull_one, rel): rel for rel in remaining}
            for future in as_completed(futures):
                rel, local_path = future.result()
                if local_path is not None and local_path.is_file():
                    pulled[rel] = local_path
                else:
                    failed.append(rel)
                _tick(rel)

    return pulled, failed


def pull_media_batch(
    media_root: str,
    relative_paths: list[str],
    dest_dir: Path,
    *,
    serial: str | None = None,
    max_workers: int = 6,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> tuple[dict[str, Path], list[str]]:
    """Pull only existing media files for the given relative paths.

    Uses a single `find` scan over `<media_root>/Media` when possible so checking
    tens of thousands of paths takes seconds instead of hundreds of ADB calls.
    Returns (pulled_by_rel_path, missing_rel_paths).
    """
    unique_rels = list(dict.fromkeys(normalize_relative_media_path(p) for p in relative_paths if p))
    if not unique_rels:
        return {}, []

    resolved_serial = resolve_authorized_serial(serial)
    root = media_root.rstrip("/")
    rel_to_remote = {rel: f"{root}/{rel}" for rel in unique_rels}

    media_subdir = f"{root}/Media"
    indexed = list_remote_files_under(media_subdir, serial=resolved_serial)
    if indexed is not None:
        outside_media = [
            remote for remote in rel_to_remote.values() if not remote.startswith(media_subdir + "/")
        ]
        existing_remotes = indexed.intersection(rel_to_remote.values())
        if outside_media:
            existing_remotes |= check_remote_files(outside_media, serial=resolved_serial)
    else:
        existing_remotes = check_remote_files(list(rel_to_remote.values()), serial=resolved_serial)

    present_rels = [rel for rel, remote in rel_to_remote.items() if remote in existing_remotes]
    missing_rels = [rel for rel, remote in rel_to_remote.items() if remote not in existing_remotes]

    pulled, failed = pull_known_media_files(
        root,
        present_rels,
        dest_dir,
        serial=resolved_serial,
        max_workers=max_workers,
        on_progress=on_progress,
    )
    missing_rels.extend(failed)
    return pulled, missing_rels
