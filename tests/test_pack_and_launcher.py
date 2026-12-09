"""Tests for WAVPACK1 single-file portable export, selective unpacker, and portable launcher."""

from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from wa_vault.cli import main as cli_main
from wa_vault.container import set_message_starred, sync_chat_into_archive
from wa_vault.exporter import export_static
from wa_vault.pack import (
    PACK_HEADER_SIZE,
    PACK_HEADER_STRUCT,
    PACK_MAGIC,
    read_favorites_file,
    read_pack_index,
    sanitize_export_filename,
    unpack_media_from_pack,
)
from wa_vault.portable_launcher import start_portable_server
from wa_vault.wa_schema import extract_chat


def _build_test_archive(synthetic_env: dict[str, Path], name: str) -> Path:
    archive = synthetic_env["tmp"] / name
    summary, messages, reactions, contacts = extract_chat(
        synthetic_env["db"], "15550101001@s.whatsapp.net"
    )
    media_root = synthetic_env["media_root"]

    def resolver(rels: list[str]) -> tuple[dict[str, Path], list[str]]:
        found: dict[str, Path] = {}
        missing: list[str] = []
        for rel in rels:
            cand = media_root / rel
            if cand.is_file():
                found[rel] = cand
            else:
                missing.append(rel)
        return found, missing

    sync_chat_into_archive(archive, summary, messages, reactions, contacts, media_resolver=resolver)
    set_message_starred(archive, 1, True)
    return archive


def test_packed_export_unpack_and_launcher_http(synthetic_env: dict[str, Path]) -> None:
    archive = _build_test_archive(synthetic_env, "packed_src.waarchive")
    out_dir = synthetic_env["tmp"] / "packed_bundle"

    res = export_static(archive, out_dir, packed=True, include_html=True, include_exe=False)
    assert res.mode == "packed"
    assert res.messages_exported == 12
    assert res.media_files_written == 5

    pack_path = out_dir / "media" / "archive.pack"
    fav_path = out_dir / "media" / "favorites.json"
    assert pack_path.is_file()
    assert fav_path.is_file()
    assert (out_dir / "index.html").is_file()
    assert not (out_dir / "messages.json").exists()

    # Verify WAVPACK1 index & favorites seeding
    idx = read_pack_index(pack_path)
    assert idx["format"] == "WAVPACK1"
    assert len(idx["messages"]) == 12
    assert len(idx["media_index"]) == 5
    assert read_favorites_file(fav_path) == {"1": True}

    # Verify selective media unpacking (organized by category)
    unpack_org = synthetic_env["tmp"] / "unpacked_org"
    u_res = unpack_media_from_pack(
        pack_path, unpack_org, kinds={"photos", "videos"}, organize_by_kind=True
    )
    assert u_res.extracted == 2
    assert (unpack_org / "photos").is_dir()
    assert (unpack_org / "videos").is_dir()
    assert not (unpack_org / "audio").exists()

    # Verify CLI unpack subcommand into flat folder
    unpack_flat = synthetic_env["tmp"] / "unpacked_flat"
    assert cli_main(["unpack", str(pack_path), "-o", str(unpack_flat), "--only", "audio"]) == 0
    assert len(list(unpack_flat.glob("*.opus"))) == 1

    # Verify portable launcher HTTP server in Packed mode (HTTP 206 + favorites + extract)
    server, port, _rt = start_portable_server(out_dir)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        mode = json.loads(urllib.request.urlopen(f"{base}/api/portable/mode", timeout=5).read())
        assert mode["mode"] == "packed"
        assert mode["can_write_favorites"] is True
        assert mode["can_extract"] is True

        # Stream partial byte range from packed video blob
        vid_sha = next(m["media_sha256"] for m in idx["messages"] if m["wa_key_id"] == "KEY-007")
        expected_vid = (
            synthetic_env["media_root"] / "Media/WhatsApp Video/VID-001.mp4"
        ).read_bytes()
        req = urllib.request.Request(
            f"{base}/api/portable/blob/{vid_sha}", headers={"Range": "bytes=0-31"}
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 206
            assert resp.read() == expected_vid[:32]

        # Persist a new favorite into media/favorites.json via HTTP POST
        fav_req = urllib.request.Request(
            f"{base}/api/portable/favorites",
            data=json.dumps({"message_id": 2, "starred": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        fav_resp = json.loads(urllib.request.urlopen(fav_req, timeout=5).read())
        assert fav_resp["starred"]["2"] is True
        assert read_favorites_file(fav_path)["2"] is True

        # Trigger 1-click selective extraction into media/
        ext_req = urllib.request.Request(
            f"{base}/api/portable/extract",
            data=json.dumps({"kinds": ["videos"], "organize": False}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(ext_req, timeout=5).read()
        for _ in range(40):
            st = json.loads(
                urllib.request.urlopen(f"{base}/api/portable/extract/status", timeout=5).read()
            )
            if not st["running"]:
                break
            time.sleep(0.05)
        assert st["error"] is None
        assert st["extracted"] == 1
        assert len(list((out_dir / "media").glob("*.mp4"))) == 1
    finally:
        server.shutdown()
        server.server_close()


def test_portable_launcher_folder_mode_compat(synthetic_env: dict[str, Path]) -> None:
    archive = _build_test_archive(synthetic_env, "folder_src.waarchive")
    out_dir = synthetic_env["tmp"] / "folder_bundle"

    res = export_static(archive, out_dir, packed=False, include_html=True, include_exe=False)
    assert res.mode == "folder"
    assert (out_dir / "messages.json").is_file()
    assert (out_dir / "media" / "favorites.json").is_file()

    server, port, _rt = start_portable_server(out_dir)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        mode = json.loads(urllib.request.urlopen(f"{base}/api/portable/mode", timeout=5).read())
        assert mode["mode"] == "folder"
        assert mode["can_write_favorites"] is True
        assert mode["can_extract"] is False

        data = json.loads(urllib.request.urlopen(f"{base}/api/portable/data", timeout=5).read())
        assert len(data["messages"]) == 12
    finally:
        server.shutdown()
        server.server_close()


def test_unpack_collision_safety_reserved_names_and_sha_check(tmp_path: Path) -> None:
    """Verify unpack never overwrites same-name same-size blobs, guards reserved names, and checks SHA-256."""
    assert sanitize_export_filename("CON.txt", "fallback.txt") == "_CON.txt"
    assert sanitize_export_filename("nul.jpg", "fallback.jpg") == "_nul.jpg"

    blob_a = b"AAAAAAAA12345678"
    blob_b = b"BBBBBBBB12345678"
    assert len(blob_a) == len(blob_b)
    sha_a = hashlib.sha256(blob_a).hexdigest()
    sha_b = hashlib.sha256(blob_b).hexdigest()

    pack_path = tmp_path / "archive.pack"
    idx_payload = {
        "format": "WAVPACK1",
        "chats": [],
        "messages": [],
        "media_index": {
            sha_a: {
                "offset": PACK_HEADER_SIZE,
                "size": len(blob_a),
                "mime": "image/jpeg",
                "name": "Fotoğraf.jpg",
                "filename": f"{sha_a[:20]}.jpg",
                "kind": "photos",
            },
            sha_b: {
                "offset": PACK_HEADER_SIZE + len(blob_a),
                "size": len(blob_b),
                "mime": "image/jpeg",
                "name": "Fotoğraf.jpg",
                "filename": f"{sha_b[:20]}.jpg",
                "kind": "photos",
            },
        },
    }
    idx_bytes = json.dumps(idx_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    idx_off = PACK_HEADER_SIZE + len(blob_a) + len(blob_b)
    with pack_path.open("wb") as fp:
        fp.write(PACK_HEADER_STRUCT.pack(PACK_MAGIC, idx_off, len(idx_bytes)))
        fp.write(blob_a)
        fp.write(blob_b)
        fp.write(idx_bytes)

    dest = tmp_path / "out"
    res = unpack_media_from_pack(pack_path, dest, organize_by_kind=True)
    assert res.extracted == 2
    assert res.skipped == 0
    photos = sorted((dest / "photos").iterdir())
    assert len(photos) == 2
    contents = {p.read_bytes() for p in photos}
    assert contents == {blob_a, blob_b}

    # Re-running must cleanly skip both SHA-verified files.
    res2 = unpack_media_from_pack(pack_path, dest, organize_by_kind=True)
    assert res2.extracted == 0
    assert res2.skipped == 2

    # Corrupting 1 byte in archive.pack must fail SHA-256 verification instead of silently writing bad data.
    bad_pack = tmp_path / "corrupt.pack"
    raw = bytearray(pack_path.read_bytes())
    raw[PACK_HEADER_SIZE] ^= 0xFF
    bad_pack.write_bytes(bytes(raw))
    with pytest.raises(ValueError, match="SHA-256 verification failed"):
        unpack_media_from_pack(bad_pack, tmp_path / "bad_out")


def test_portable_launcher_security_and_unicode_download(tmp_path: Path) -> None:
    """Verify RFC 5987 UTF-8 downloads, sandbox headers, and CSRF/Host protection in portable launcher."""
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    blob = b"<html><script>alert(1)</script></html>"
    sha = hashlib.sha256(blob).hexdigest()
    pack_path = media_dir / "archive.pack"
    idx_payload = {
        "format": "WAVPACK1",
        "chats": [],
        "messages": [],
        "media_index": {
            sha: {
                "offset": PACK_HEADER_SIZE,
                "size": len(blob),
                "mime": "text/html",
                "name": "Özel Rapor Şablonu.html",
                "filename": f"{sha[:20]}.html",
                "kind": "documents",
            }
        },
    }
    idx_bytes = json.dumps(idx_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    idx_off = PACK_HEADER_SIZE + len(blob)
    with pack_path.open("wb") as fp:
        fp.write(PACK_HEADER_STRUCT.pack(PACK_MAGIC, idx_off, len(idx_bytes)))
        fp.write(blob)
        fp.write(idx_bytes)

    server, port, rt = start_portable_server(tmp_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        # Fast tail-parse must have loaded media_index accurately.
        assert sha in rt.media_index

        # HTML blob with Turkish filename must be forced as RFC 5987 attachment + sandboxed CSP.
        with urllib.request.urlopen(
            f"{base}/api/portable/blob/{sha}?download=1", timeout=5
        ) as resp:
            assert resp.status == 200
            assert resp.read() == blob
            assert resp.headers.get("X-Content-Type-Options") == "nosniff"
            assert "sandbox" in (resp.headers.get("Content-Security-Policy") or "")
            disp = resp.headers.get("Content-Disposition") or ""
            assert "attachment;" in disp
            assert "filename*=UTF-8''" in disp

        # Cross-origin POST must be blocked with HTTP 403.
        evil_req = urllib.request.Request(
            f"{base}/api/portable/favorites",
            data=json.dumps({"message_id": 1, "starred": True}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Origin": "https://evil.example",
            },
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(evil_req, timeout=5)
        assert exc_info.value.code == 403
    finally:
        server.shutdown()
        server.server_close()
        rt.close()
