"""Command-line interface for wa-vault."""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import threading
import webbrowser
from pathlib import Path

import uvicorn

from wa_vault import __version__
from wa_vault.adb import AdbError, find_adb_executable, install_platform_tools
from wa_vault.app import create_app
from wa_vault.compactor import (
    CompactionError,
    compact_archive_videos,
    find_ffmpeg_executable,
    install_ffmpeg,
)
from wa_vault.container import get_missing_media
from wa_vault.exe_builder import ExeBuildError
from wa_vault.exporter import export_static
from wa_vault.pack import VALID_MEDIA_KINDS, unpack_media_from_pack


def _env_host() -> str:
    return os.environ.get("WA_VAULT_HOST", "127.0.0.1")


def _env_port() -> int:
    raw = os.environ.get("WA_VAULT_PORT", "8000")
    try:
        return int(raw)
    except ValueError:
        return 8000


def _env_workspace() -> Path:
    return Path(os.environ.get("WA_VAULT_WORKSPACE", "./workspace"))


def _add_server_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--host",
        default=_env_host(),
        help="Bind address (default: 127.0.0.1 or WA_VAULT_HOST).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_env_port(),
        help="Bind port (default: 8000 or WA_VAULT_PORT).",
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        default=_env_workspace(),
        help="Runtime workspace directory (default: ./workspace or WA_VAULT_WORKSPACE).",
    )
    parser.add_argument(
        "--keep-temp",
        action="store_true",
        help="Keep decrypted temporary msgstore.db after sync instead of deleting it.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not open the web interface automatically.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wa-vault",
        description="Lossless single-file WhatsApp Android chat archiver and offline reader.",
    )
    parser.add_argument("--version", action="version", version=f"wa-vault {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    serve_p = sub.add_parser("serve", help="Start the local wa-vault web server.")
    _add_server_args(serve_p)

    open_p = sub.add_parser("open", help="Open an existing .waarchive file in the offline reader.")
    open_p.add_argument("archive", type=Path, help="Path to a .waarchive file.")
    _add_server_args(open_p)

    export_p = sub.add_parser(
        "export",
        help="Export a .waarchive file to a standalone portable USB folder (classic or packed).",
    )
    export_p.add_argument("archive", type=Path, help="Path to a .waarchive file.")
    export_p.add_argument("-o", "--output", type=Path, required=True, help="Output folder path.")
    export_p.add_argument("--chat", default=None, help="Optional chat JID to export.")
    export_p.add_argument(
        "--packed",
        action="store_true",
        help="Pack all messages and media into a single media/archive.pack file (fast USB copy).",
    )
    export_p.add_argument(
        "--no-html",
        action="store_true",
        help="Do not generate index.html + assets/ (useful with --exe).",
    )
    export_p.add_argument(
        "--exe",
        action="store_true",
        help="Include standalone Windows Open-Chat.exe launcher (auto-saves media/favorites.json).",
    )

    unpack_p = sub.add_parser(
        "unpack",
        help="Extract all or selected media categories from a media/archive.pack file.",
    )
    unpack_p.add_argument("pack", type=Path, help="Path to a WAVPACK1 archive.pack file.")
    unpack_p.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Destination directory (defaults to the directory containing archive.pack).",
    )
    unpack_p.add_argument(
        "--only",
        default=None,
        help=f"Comma-separated categories to extract ({','.join(VALID_MEDIA_KINDS)}).",
    )
    unpack_p.add_argument(
        "--organize",
        action="store_true",
        help="Organize extracted files into category subfolders (photos/, videos/, ...).",
    )

    audit_p = sub.add_parser(
        "audit", help="List missing media paths recorded in a .waarchive file."
    )
    audit_p.add_argument("archive", type=Path, help="Path to a .waarchive file.")
    audit_p.add_argument("--chat", default=None, help="Optional chat JID filter.")

    compact_p = sub.add_parser(
        "compact",
        help="Opt-in video compaction on an existing .waarchive (requires ffmpeg).",
    )
    compact_p.add_argument("archive", type=Path, help="Path to a .waarchive file.")
    compact_p.add_argument(
        "--min-mb",
        type=float,
        default=5.0,
        help="Only compact videos at or above this size in MB (default: 5.0).",
    )
    compact_p.add_argument(
        "--crf",
        type=int,
        default=25,
        help="Video quality CRF value (default: 25).",
    )
    compact_p.add_argument(
        "--images",
        action="store_true",
        help="Also optimize large JPEG/PNG photos to visually transparent WebP (>= 20%% savings).",
    )
    compact_p.add_argument(
        "--audio",
        action="store_true",
        help="Also convert large MP3/M4A/WAV audio files to 64 kbps Opus (skips WhatsApp voice notes).",
    )

    adb_p = sub.add_parser(
        "setup-adb",
        help="Download official Google Android Platform Tools (adb) into wa-vault's managed cache.",
    )
    adb_p.add_argument(
        "--force",
        action="store_true",
        help="Download even if adb is already available on this system.",
    )

    ff_p = sub.add_parser(
        "setup-ffmpeg",
        help="Download static ffmpeg into wa-vault's managed cache for GPU/CPU compaction.",
    )
    ff_p.add_argument(
        "--force",
        action="store_true",
        help="Download even if ffmpeg is already available on this system.",
    )
    return parser


def _launch_server(
    *,
    host: str,
    port: int,
    workspace: Path,
    initial_archive: Path | None,
    keep_temp: bool,
    no_browser: bool,
) -> int:
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    app = create_app(
        workspace_dir=workspace,
        initial_archive=initial_archive,
        keep_temp=keep_temp,
        allow_remote=not is_loopback,
    )
    if not is_loopback:
        print(
            f"Warning: binding wa-vault to non-loopback address {host!r} exposes your archive on the network.",
            file=sys.stderr,
        )
    browser_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    display_host = f"[{browser_host}]" if ":" in browser_host else browser_host
    url = f"http://{display_host}:{port}"
    print(f"wa-vault {__version__} listening on {url}")
    if initial_archive is not None:
        print(f"Archive: {initial_archive}")
    if not no_browser:
        timer = threading.Timer(0.8, lambda: webbrowser.open(url))
        timer.daemon = True
        timer.start()
    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "serve":
        return _launch_server(
            host=args.host,
            port=args.port,
            workspace=args.workspace,
            initial_archive=None,
            keep_temp=args.keep_temp,
            no_browser=args.no_browser,
        )

    if args.command == "open":
        archive = args.archive.expanduser().resolve()
        if not archive.is_file():
            print(f"Error: archive not found: {archive}", file=sys.stderr)
            return 1
        return _launch_server(
            host=args.host,
            port=args.port,
            workspace=args.workspace,
            initial_archive=archive,
            keep_temp=args.keep_temp,
            no_browser=args.no_browser,
        )

    if args.command == "export":
        archive = args.archive.expanduser().resolve()
        if not archive.is_file():
            print(f"Error: archive not found: {archive}", file=sys.stderr)
            return 1
        try:
            summary = export_static(
                archive,
                args.output.expanduser().resolve(),
                chat_jid=args.chat,
                packed=args.packed,
                include_html=not args.no_html,
                include_exe=args.exe,
                on_log=print,
            )
        except (ValueError, OSError, sqlite3.Error, ExeBuildError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(
            f"Exported {summary.chats_exported} chat(s), {summary.messages_exported} message(s), "
            f"{summary.media_files_written} media item(s) ({summary.mode} mode) -> {summary.output_dir}"
        )
        return 0

    if args.command == "unpack":
        pack_file = args.pack.expanduser().resolve()
        if not pack_file.is_file():
            print(f"Error: pack file not found: {pack_file}", file=sys.stderr)
            return 1
        dest = args.output.expanduser().resolve() if args.output else pack_file.parent
        kinds = (
            {k.strip().lower() for k in args.only.split(",") if k.strip()} if args.only else None
        )
        try:
            res = unpack_media_from_pack(
                pack_file,
                dest,
                kinds=kinds,
                organize_by_kind=args.organize,
            )
        except (ValueError, OSError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(
            f"Unpacked {res.extracted} file(s) ({res.skipped} skipped, "
            f"{res.total_bytes:,} bytes) -> {res.output_dir}"
        )
        return 0

    if args.command == "audit":
        archive = args.archive.expanduser().resolve()
        if not archive.is_file():
            print(f"Error: archive not found: {archive}", file=sys.stderr)
            return 1
        try:
            items = get_missing_media(archive, chat_jid=args.chat)
        except (ValueError, OSError, sqlite3.Error) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        if not items:
            print("No missing media recorded.")
            return 0
        print(f"Missing media items: {len(items)}")
        for item in items:
            print(
                f"  [{item['message_type']}] {item['missing_media_path']} (ts={item['timestamp_ms']})"
            )
        return 0

    if args.command == "compact":
        archive = args.archive.expanduser().resolve()
        if not archive.is_file():
            print(f"Error: archive not found: {archive}", file=sys.stderr)
            return 1
        try:
            summary = compact_archive_videos(
                archive,
                min_bytes=int(max(0.1, args.min_mb) * 1024 * 1024),
                crf=args.crf,
                compact_images=args.images,
                compact_audio=args.audio,
            )
        except CompactionError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(
            f"Compacted {summary.compacted} videos, {summary.images_compacted} photos, "
            f"and {summary.audio_compacted} audio files ({summary.encoder}), "
            f"saved {summary.bytes_saved:,} bytes."
        )
        return 0

    if args.command == "setup-adb":
        existing = find_adb_executable()
        if existing and not args.force:
            print(f"ADB is already available: {existing}")
            return 0
        print("Downloading official Android Platform Tools...")
        try:
            adb_bin = install_platform_tools()
        except AdbError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(f"ADB installed: {adb_bin}")
        return 0

    if args.command == "setup-ffmpeg":
        existing = find_ffmpeg_executable()
        if existing and not args.force:
            print(f"ffmpeg is already available: {existing}")
            return 0
        print("Downloading static ffmpeg build...")
        try:
            ff_bin = install_ffmpeg()
        except CompactionError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(f"ffmpeg installed: {ff_bin}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
