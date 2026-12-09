"""End-to-end tests for FastAPI routes, SSE jobs, HTTP 206 Range streaming, static export, and CLI."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import TEST_HEX_KEY
from wa_vault.app import create_app
from wa_vault.cli import main as cli_main
from wa_vault.exporter import export_static


def _parse_sse(text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    event_name = "message"
    for block in text.strip().split("\n\n"):
        if not block.strip():
            continue
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def test_lazy_workspace_and_full_web_workflow(synthetic_env: dict[str, Path]) -> None:
    workspace = synthetic_env["tmp"] / "lazy_workspace"
    app = create_app(workspace_dir=workspace)
    # Creating the app must not eagerly create the workspace directory.
    assert not workspace.exists()

    with TestClient(app) as client:
        # Preflight and UI shell
        r_index = client.get("/")
        assert r_index.status_code == 200
        assert "wa-vault" in r_index.text

        r_pre = client.get("/api/preflight")
        assert r_pre.status_code == 200
        assert r_pre.json()["decrypted_ready"] is False

        # Inspect encrypted .crypt15 using 64-digit hex key via POST body
        r_insp = client.post(
            "/api/sync/inspect",
            json={
                "source_path": str(synthetic_env["crypt15"]),
                "hex_key": TEST_HEX_KEY,
            },
        )
        assert r_insp.status_code == 200
        chats = r_insp.json()["chats"]
        assert len(chats) == 2

        tmp_dbs = list((workspace / "tmp").glob("msgstore_*.db"))
        assert len(tmp_dbs) == 1

        # Sync selected chat into .waarchive using local media root
        r_sync = client.post(
            "/api/sync/run",
            json={
                "chat_jids": ["15550101001@s.whatsapp.net"],
                "archive_name": "test_chat.waarchive",
                "local_media_dir": str(synthetic_env["media_root"]),
            },
        )
        assert r_sync.status_code == 200
        job_id = r_sync.json()["job_id"]

        r_sse = client.get(f"/api/jobs/{job_id}/events")
        assert r_sse.status_code == 200
        events = _parse_sse(r_sse.text)
        done_events = [payload for name, payload in events if name == "done"]
        assert len(done_events) == 1
        archive_path = done_events[0]["archive"]
        assert done_events[0]["missing_media_count"] == 1

        # Transient decrypted msgstore.db must have been deleted automatically after sync.
        assert list((workspace / "tmp").glob("msgstore_*.db")) == []

        # Inspect archive via Reader API
        r_info = client.get("/api/archive/info", params={"archive": archive_path})
        assert r_info.status_code == 200
        assert r_info.json()["unique_media_blobs"] == 5

        r_msgs = client.get(
            "/api/archive/messages",
            params={"archive": archive_path, "chat_jid": "15550101001@s.whatsapp.net", "limit": 50},
        )
        assert r_msgs.status_code == 200
        msgs = r_msgs.json()["messages"]
        assert len(msgs) == 12

        by_key = {m["wa_key_id"]: m for m in msgs}
        video_sha = by_key["KEY-007"]["media_sha256"]
        opus_sha = by_key["KEY-005"]["media_sha256"]
        webp_sha = by_key["KEY-006"]["media_sha256"]
        assert video_sha and opus_sha and webp_sha

        # Verify MIME types for .opus and .webp
        r_opus = client.get(f"/api/archive/blob/{opus_sha}", params={"archive": archive_path})
        assert r_opus.status_code == 200
        assert r_opus.headers["content-type"].startswith("audio/ogg")
        assert r_opus.headers["accept-ranges"] == "bytes"

        r_webp = client.get(f"/api/archive/blob/{webp_sha}", params={"archive": archive_path})
        assert r_webp.status_code == 200
        assert r_webp.headers["content-type"].startswith("image/webp")

        # Verify HTTP 206 Partial Content Range streaming on video blob
        expected_video = (
            synthetic_env["media_root"] / "Media/WhatsApp Video/VID-001.mp4"
        ).read_bytes()
        r_head = client.head(f"/api/archive/blob/{video_sha}", params={"archive": archive_path})
        assert r_head.status_code == 200
        assert int(r_head.headers["content-length"]) == len(expected_video)

        r_part1 = client.get(
            f"/api/archive/blob/{video_sha}",
            params={"archive": archive_path},
            headers={"Range": "bytes=0-31"},
        )
        assert r_part1.status_code == 206
        assert r_part1.headers["content-range"] == f"bytes 0-31/{len(expected_video)}"
        assert r_part1.content == expected_video[:32]

        r_suffix = client.get(
            f"/api/archive/blob/{video_sha}",
            params={"archive": archive_path},
            headers={"Range": "bytes=-64"},
        )
        assert r_suffix.status_code == 206
        assert r_suffix.content == expected_video[-64:]

        r_invalid = client.get(
            f"/api/archive/blob/{video_sha}",
            params={"archive": archive_path},
            headers={"Range": f"bytes={len(expected_video) + 10}-"},
        )
        assert r_invalid.status_code == 416

        # Search endpoint
        r_search = client.get(
            "/api/archive/search",
            params={"archive": archive_path, "q": "Sunset"},
        )
        assert r_search.status_code == 200
        assert r_search.json()["total"] == 1

        # Calendar days endpoint (bounded active days for a month)
        r_months = client.get(
            "/api/archive/months",
            params={"archive": archive_path, "chat_jid": "15550101001@s.whatsapp.net"},
        )
        assert r_months.status_code == 200
        first_ym = r_months.json()["months"][0]["ym"]
        r_days = client.get(
            "/api/archive/days",
            params={
                "archive": archive_path,
                "chat_jid": "15550101001@s.whatsapp.net",
                "ym": first_ym,
            },
        )
        assert r_days.status_code == 200
        assert len(r_days.json()["days"]) >= 1

        # Star / favorite messages persistence & search filter
        target_msg_id = by_key["KEY-001"]["id"]
        r_star = client.post(
            "/api/archive/star",
            json={"archive": archive_path, "message_id": target_msg_id, "starred": True},
        )
        assert r_star.status_code == 200
        assert r_star.json()["is_starred"] is True

        r_starred = client.get(
            "/api/archive/starred",
            params={"archive": archive_path, "chat_jid": "15550101001@s.whatsapp.net"},
        )
        assert r_starred.status_code == 200
        assert r_starred.json()["total"] == 1
        assert r_starred.json()["items"][0]["id"] == target_msg_id

        r_search_star = client.get(
            "/api/archive/search",
            params={
                "archive": archive_path,
                "chat_jid": "15550101001@s.whatsapp.net",
                "starred": "true",
            },
        )
        assert r_search_star.status_code == 200
        assert r_search_star.json()["total"] == 1

        # Rich chat statistics endpoint
        r_stats = client.get(
            "/api/archive/stats",
            params={"archive": archive_path, "chat_jid": "15550101001@s.whatsapp.net"},
        )
        assert r_stats.status_code == 200
        stats = r_stats.json()
        assert stats["active_days"] >= 1
        assert stats["span_days"] >= 1
        assert stats["starred_count"] == 1
        assert stats["busiest_day"] is not None
        assert stats["audio_count"] >= 1

        # Contact rename endpoint
        r_rename = client.patch(
            "/api/archive/contacts",
            json={
                "archive": archive_path,
                "jid": "15550101001@s.whatsapp.net",
                "display_name": "Alice Renamed",
            },
        )
        assert r_rename.status_code == 200
        assert r_rename.json()["display_name"] == "Alice Renamed"

        # Static export via API + SSE
        export_dir = synthetic_env["tmp"] / "static_export"
        r_exp = client.post(
            "/api/archive/export",
            json={"archive": archive_path, "output_dir": str(export_dir)},
        )
        assert r_exp.status_code == 200
        exp_events = _parse_sse(client.get(f"/api/jobs/{r_exp.json()['job_id']}/events").text)
        exp_done = [p for name, p in exp_events if name == "done"][0]
        assert exp_done["messages_exported"] == 12
        assert exp_done["media_files_written"] == 5

        assert (export_dir / "index.html").is_file()
        assert (export_dir / "messages.json").is_file()
        assert (export_dir / "messages.js").is_file()
        exported_html = (export_dir / "index.html").read_text(encoding="utf-8")
        assert "btnSwapPerspective" in exported_html
        assert "btnOpenStarred" in exported_html
        exported_json = json.loads((export_dir / "messages.json").read_text(encoding="utf-8"))
        assert len(exported_json["messages"]) == 12
        starred_exported = [m for m in exported_json["messages"] if m.get("is_starred")]
        assert len(starred_exported) == 1
        assert starred_exported[0]["id"] == target_msg_id
        media_files = [p for p in (export_dir / "media").iterdir() if p.name != "favorites.json"]
        assert len(media_files) == 5
        assert (export_dir / "media" / "favorites.json").is_file()

        # CLI audit and export smoke check
        cli_out = synthetic_env["tmp"] / "cli_export"
        assert cli_main(["export", archive_path, "-o", str(cli_out)]) == 0
        assert (cli_out / "index.html").is_file()
        assert cli_main(["audit", archive_path]) == 0


def test_export_static_direct(synthetic_env: dict[str, Path]) -> None:
    archive = synthetic_env["tmp"] / "direct.waarchive"
    from wa_vault.container import sync_chat_into_archive
    from wa_vault.wa_schema import extract_chat

    summary, messages, reactions, contacts = extract_chat(
        synthetic_env["db"], "15550999000-1700000000@g.us"
    )
    sync_chat_into_archive(
        archive,
        summary,
        messages,
        reactions,
        contacts,
        media_resolver=lambda _rels: ({}, []),
    )
    out = synthetic_env["tmp"] / "group_export"
    res = export_static(archive, out)
    assert res.chats_exported == 1
    assert res.messages_exported == 1
    assert res.media_files_written == 0
    data = json.loads((out / "messages.json").read_text(encoding="utf-8"))
    assert data["chats"][0]["title"] == "Project Alpha"


def test_iter_media_range_across_worker_threads(synthetic_env: dict[str, Path]) -> None:
    """Verify StreamingResponse-style cross-thread iteration never hits sqlite3 thread errors."""
    from concurrent.futures import ThreadPoolExecutor

    from wa_vault.container import get_media_blob_info, iter_media_range, sync_chat_into_archive
    from wa_vault.wa_schema import extract_chat

    archive = synthetic_env["tmp"] / "threaded.waarchive"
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
    expected = (media_root / "Media/WhatsApp Video/VID-001.mp4").read_bytes()

    from wa_vault.container import hash_file_sha256

    sha, _ = hash_file_sha256(media_root / "Media/WhatsApp Video/VID-001.mp4")
    info = get_media_blob_info(archive, sha)
    assert info is not None

    gen = iter_media_range(archive, info.rowid, 0, len(expected) - 1, chunk_size=64)
    chunks: list[bytes] = []
    # Advance each chunk on a fresh ThreadPoolExecutor thread so thread IDs change across calls.
    while True:
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                chunk = pool.submit(next, gen).result()
                chunks.append(chunk)
            except StopIteration:
                break
    assert b"".join(chunks) == expected


def test_app_security_headers_unicode_download_and_origin_guard(
    synthetic_env: dict[str, Path],
) -> None:
    """Verify FastAPI blocks cross-origin POSTs, sandboxes blobs, and supports Turkish download names."""
    import sqlite3

    from wa_vault.container import hash_file_sha256, sync_chat_into_archive
    from wa_vault.wa_schema import extract_chat

    workspace = synthetic_env["tmp"] / "sec_workspace"
    archive = workspace / "archives" / "sec.waarchive"
    archive.parent.mkdir(parents=True, exist_ok=True)
    summary, messages, reactions, contacts = extract_chat(
        synthetic_env["db"], "15550101001@s.whatsapp.net"
    )
    media_root = synthetic_env["media_root"]

    def resolver(rels: list[str]) -> tuple[dict[str, Path], list[str]]:
        found = {rel: media_root / rel for rel in rels if (media_root / rel).is_file()}
        missing = [rel for rel in rels if rel not in found]
        return found, missing

    sync_chat_into_archive(archive, summary, messages, reactions, contacts, media_resolver=resolver)
    vid_sha, _ = hash_file_sha256(media_root / "Media/WhatsApp Video/VID-001.mp4")

    # Give the blob a Turkish original_name to ensure RFC 5987 encoding never crashes uvicorn/Starlette.
    conn = sqlite3.connect(str(archive))
    try:
        conn.execute(
            "UPDATE media SET original_name = ? WHERE sha256 = ?",
            ("Doğum Günü Videosu Şöleni.mp4", vid_sha),
        )
        conn.commit()
    finally:
        conn.close()

    app = create_app(workspace_dir=workspace)
    with TestClient(app) as client:
        r_dl = client.get(
            f"/api/archive/blob/{vid_sha}",
            params={"archive": str(archive), "download": "true"},
        )
        assert r_dl.status_code == 200
        assert r_dl.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in r_dl.headers["content-security-policy"]
        assert "filename*=UTF-8''" in r_dl.headers["content-disposition"]

        # Cross-origin mutating request must be rejected with 403.
        r_csrf = client.post(
            "/api/archive/star",
            json={"archive": str(archive), "message_id": 1, "starred": True},
            headers={"Origin": "https://attacker.example"},
        )
        assert r_csrf.status_code == 403

        # DNS-rebinding Host header must be rejected with 403.
        r_rebind = client.get("/api/preflight", headers={"Host": "rebind.evil.example:8000"})
        assert r_rebind.status_code == 403
