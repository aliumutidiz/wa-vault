"""Build and cache the standalone Windows Open-Chat.exe portable archive launcher."""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import os
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

LAUNCHER_SCRIPT = Path(__file__).resolve().parent / "portable_launcher.py"
STATIC_STYLES_PATH = Path(__file__).resolve().parent / "static" / "styles.css"


class ExeBuildError(RuntimeError):
    """Raised when building Open-Chat.exe fails or PyInstaller is unavailable."""


def pyinstaller_available() -> bool:
    return importlib.util.find_spec("PyInstaller") is not None


def managed_exe_cache_dir() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "wa-vault" / "bin"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "wa-vault" / "bin"
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
    return base / "wa-vault" / "bin"


def portable_exe_filename() -> str:
    return "Open-Chat.exe" if os.name == "nt" else "Open-Chat"


def build_or_get_portable_exe(
    index_html: str,
    viewer_js: str,
    *,
    on_log: Callable[[str], None] | None = None,
) -> Path:
    """Return a cached standalone Open-Chat.exe matching current launcher + UI sources."""
    styles_css = STATIC_STYLES_PATH.read_text(encoding="utf-8")
    launcher_src = LAUNCHER_SCRIPT.read_text(encoding="utf-8")

    pyinstaller_ver = "unknown"
    with suppress(importlib.metadata.PackageNotFoundError):
        pyinstaller_ver = importlib.metadata.version("pyinstaller")

    digest = hashlib.sha256()
    for part in (
        launcher_src,
        styles_css,
        index_html,
        viewer_js,
        sys.version.split()[0],
        platform.machine(),
        str(struct.calcsize("P")),
        pyinstaller_ver,
    ):
        digest.update(part.encode("utf-8"))
        digest.update(b"\x00")
    fingerprint = digest.hexdigest()[:20]

    cache_dir = managed_exe_cache_dir()
    exe_name = portable_exe_filename()
    cached_exe = cache_dir / exe_name
    stamp_file = cache_dir / f"{exe_name}.sha256"

    if (
        cached_exe.is_file()
        and stamp_file.is_file()
        and stamp_file.read_text(encoding="utf-8").strip() == fingerprint
    ):
        return cached_exe

    if not pyinstaller_available():
        raise ExeBuildError(
            "PyInstaller is not installed in this Python environment. "
            "Run 'pip install pyinstaller' to enable Open-Chat.exe generation."
        )

    if on_log is not None:
        on_log(f"Building standalone {exe_name} launcher (cached for future exports)...")

    cache_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="wa-vault-exebuild-") as tmp_raw:
        tmp = Path(tmp_raw)
        ui_dir = tmp / "ui"
        assets_dir = ui_dir / "assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        (ui_dir / "index.html").write_text(index_html, encoding="utf-8")
        (assets_dir / "styles.css").write_text(styles_css, encoding="utf-8")
        (assets_dir / "viewer.js").write_text(viewer_js, encoding="utf-8")

        dist_dir = tmp / "dist"
        work_dir = tmp / "build"
        spec_dir = tmp / "spec"
        sep = ";" if os.name == "nt" else ":"

        cmd = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--onefile",
            "--clean",
            "--noconfirm",
            "--name",
            "Open-Chat",
            "--distpath",
            str(dist_dir),
            "--workpath",
            str(work_dir),
            "--specpath",
            str(spec_dir),
            "--add-data",
            f"{ui_dir}{sep}ui",
            # Exclude heavy unused modules to keep Open-Chat.exe compact and fast to launch.
            "--exclude-module",
            "tkinter",
            "--exclude-module",
            "unittest",
            "--exclude-module",
            "pydoc",
            "--exclude-module",
            "fastapi",
            "--exclude-module",
            "uvicorn",
            "--exclude-module",
            "pydantic",
            "--exclude-module",
            "cryptography",
            "--exclude-module",
            "Crypto",
            "--exclude-module",
            "imageio_ffmpeg",
            str(LAUNCHER_SCRIPT),
        ]
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=240,
            shell=False,
            check=False,
        )
        built = dist_dir / exe_name
        if res.returncode != 0 or not built.is_file():
            tail = (res.stderr or res.stdout or "").strip()[-800:]
            raise ExeBuildError(f"Failed to build {exe_name}: {tail}")

        tmp_dest = cache_dir / f"{exe_name}.{os.getpid()}.tmp"
        shutil.copy2(built, tmp_dest)
        os.replace(tmp_dest, cached_exe)
        stamp_tmp = cache_dir / f"{exe_name}.{os.getpid()}.sha256.tmp"
        stamp_tmp.write_text(fingerprint, encoding="utf-8")
        os.replace(stamp_tmp, stamp_file)

    return cached_exe
