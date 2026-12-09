"""Tests for .crypt15 decryption and ADB parsing helpers."""

from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path

import pytest

from tests.conftest import TEST_HEX_KEY, WRONG_HEX_KEY
from wa_vault import adb
from wa_vault.adb import (
    AdbError,
    find_adb_executable,
    install_platform_tools,
    normalize_relative_media_path,
    parse_adb_devices,
)
from wa_vault.decrypt import DecryptionError, decrypt_crypt15, validate_hex_key


def test_validate_hex_key_accepts_grouped_format() -> None:
    grouped = " ".join(TEST_HEX_KEY[i : i + 4] for i in range(0, 64, 4))
    assert validate_hex_key(grouped) == bytes.fromhex(TEST_HEX_KEY)
    hyphenated = "-".join(TEST_HEX_KEY[i : i + 8] for i in range(0, 64, 8))
    assert validate_hex_key(hyphenated) == bytes.fromhex(TEST_HEX_KEY)


def test_validate_hex_key_rejects_bad_input_without_echoing_secret() -> None:
    bad_secret = "zzzz" * 16
    with pytest.raises(DecryptionError) as exc_info:
        validate_hex_key(bad_secret)
    assert bad_secret not in str(exc_info.value)

    with pytest.raises(DecryptionError):
        validate_hex_key("abcd")


def test_decrypt_crypt15_roundtrip_and_wrong_key(synthetic_env: dict[str, Path]) -> None:
    out_ok = synthetic_env["tmp"] / "decrypted_ok.db"
    decrypt_crypt15(synthetic_env["crypt15"], TEST_HEX_KEY, out_ok)
    assert out_ok.is_file()
    assert out_ok.read_bytes() == synthetic_env["db"].read_bytes()

    out_bad = synthetic_env["tmp"] / "decrypted_bad.db"
    with pytest.raises(DecryptionError, match="Authentication tag verification failed"):
        decrypt_crypt15(synthetic_env["crypt15"], WRONG_HEX_KEY, out_bad)
    assert not out_bad.exists()


def test_parse_adb_devices() -> None:
    sample = """
List of devices attached
R58M123456A            device usb:1-1 product:dm1q model:SM_S911B device:dm1q transport_id:1
emulator-5554          unauthorized transport_id:2
192.168.1.50:5555      offline
"""
    devices = parse_adb_devices(sample)
    assert len(devices) == 3
    assert devices[0].serial == "R58M123456A"
    assert devices[0].state == "device"
    assert devices[0].model == "SM S911B"
    assert devices[1].state == "unauthorized"
    assert devices[2].state == "offline"


def test_normalize_relative_media_path() -> None:
    assert (
        normalize_relative_media_path(
            "/sdcard/Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Images/IMG-1.jpg"
        )
        == "Media/WhatsApp Images/IMG-1.jpg"
    )
    assert (
        normalize_relative_media_path(r"Media\WhatsApp Video\VID 01.mp4")
        == "Media/WhatsApp Video/VID 01.mp4"
    )
    assert (
        normalize_relative_media_path("./Media/WhatsApp Stickers/STK.webp")
        == "Media/WhatsApp Stickers/STK.webp"
    )


def test_find_adb_executable_override_and_managed_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe_name = "adb.exe" if os.name == "nt" else "adb"
    fake_adb = tmp_path / exe_name
    fake_adb.write_bytes(b"binary")

    monkeypatch.setenv("WA_VAULT_ADB", str(fake_adb))
    assert find_adb_executable() == str(fake_adb)

    monkeypatch.delenv("WA_VAULT_ADB", raising=False)
    monkeypatch.setattr(adb.shutil, "which", lambda _name: None)
    managed = tmp_path / "managed_pt"
    managed.mkdir()
    managed_adb = managed / exe_name
    managed_adb.write_bytes(b"binary")
    monkeypatch.setattr(adb, "managed_platform_tools_dir", lambda: managed)
    assert find_adb_executable() == str(managed_adb)


def test_install_platform_tools_and_zip_slip_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe_name = "adb.exe" if os.name == "nt" else "adb"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"platform-tools/{exe_name}", b"fake-adb-binary")
    good_zip = buf.getvalue()

    class _FakeResp:
        def __init__(self, payload: bytes) -> None:
            self._stream = io.BytesIO(payload)
            self.headers = {"Content-Length": str(len(payload))}

        def read(self, size: int = -1) -> bytes:
            return self._stream.read(size)

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

    monkeypatch.setattr(
        adb.urllib.request, "urlopen", lambda _req, timeout=120: _FakeResp(good_zip)
    )
    dest = tmp_path / "pt_out"
    installed = install_platform_tools(dest_dir=dest)
    assert installed == dest / exe_name
    assert installed.read_bytes() == b"fake-adb-binary"

    # Malicious zip-slip path must be rejected before extraction.
    bad_buf = io.BytesIO()
    with zipfile.ZipFile(bad_buf, "w") as zf:
        zf.writestr("../escape.txt", b"bad")
    bad_zip = bad_buf.getvalue()
    monkeypatch.setattr(adb.urllib.request, "urlopen", lambda _req, timeout=120: _FakeResp(bad_zip))
    with pytest.raises(AdbError, match="unsafe zip entry"):
        install_platform_tools(dest_dir=tmp_path / "pt_bad")
