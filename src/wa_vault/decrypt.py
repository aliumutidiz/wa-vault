"""Streaming local decryption of WhatsApp msgstore.db.crypt15 backups."""

from __future__ import annotations

import logging
import os
import zlib
from pathlib import Path

from Cryptodome.Cipher import AES
from wa_crypt_tools.lib.db.db15 import Database15
from wa_crypt_tools.lib.db.dbfactory import DatabaseFactory
from wa_crypt_tools.lib.key.key15 import Key15

SQLITE_HEADER = b"SQLite format 3\x00"
DECRYPT_CHUNK_SIZE = 1024 * 1024  # 1 MB streaming blocks keep peak RAM under ~8 MB.


class DecryptionError(ValueError):
    """Raised when the backup key or encrypted database cannot be decrypted."""


def validate_hex_key(raw_key: str) -> bytes:
    """Validate and decode a 64-character WhatsApp E2EE hex backup key.

    Never echoes the key value in error messages.
    """
    cleaned = "".join(ch for ch in raw_key if not ch.isspace() and ch != "-")
    if len(cleaned) != 64:
        raise DecryptionError(
            f"Expected a 64-character hex backup key (got {len(cleaned)} characters)."
        )
    try:
        key_bytes = bytes.fromhex(cleaned)
    except ValueError as exc:
        raise DecryptionError(
            "Backup key must contain only hexadecimal characters (0-9, a-f)."
        ) from exc
    if len(key_bytes) != 32:
        raise DecryptionError("Decoded backup key must be exactly 32 bytes.")
    return key_bytes


def decrypt_crypt15(encrypted_path: Path, hex_key: str, output_path: Path) -> Path:
    """Decrypt a .crypt15 backup in 1 MB streaming chunks to a verified SQLite database."""
    key_bytes = validate_hex_key(hex_key)

    # wa-crypt-tools logs the raw root key at DEBUG level inside Key15.__init__.
    logging.getLogger("wa_crypt_tools").setLevel(logging.WARNING)

    if not encrypted_path.is_file():
        raise DecryptionError(f"Encrypted backup file not found: {encrypted_path.name}")

    key = Key15(keyarray=key_bytes)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_output = output_path.with_name(output_path.name + ".part")
    secure_delete(tmp_output)

    try:
        with encrypted_path.open("rb") as src, tmp_output.open("wb") as dst:
            try:
                db = DatabaseFactory.from_file(src)
            except Exception as exc:
                raise DecryptionError(
                    f"Could not parse encrypted backup header ({type(exc).__name__}): {exc}"
                ) from exc
            if not isinstance(db, Database15):
                raise DecryptionError(
                    f"Unsupported backup format ({type(db).__name__}); expected a crypt15 backup."
                )

            cipher = AES.new(key.get(), AES.MODE_GCM, db.get_iv())
            decomp = zlib.decompressobj()
            is_raw_sqlite: bool | None = None
            zlib_failed = False
            header_check = bytearray()

            def _write_plain(plain: bytes) -> None:
                nonlocal is_raw_sqlite, zlib_failed
                if not plain or zlib_failed:
                    return
                if is_raw_sqlite is None:
                    is_raw_sqlite = plain.startswith(SQLITE_HEADER)
                if is_raw_sqlite:
                    out_bytes = plain
                else:
                    try:
                        out_bytes = decomp.decompress(plain)
                    except zlib.error:
                        # Defer raising until after GCM auth tag verification at EOF so wrong keys
                        # report an authentication failure rather than a misleading zlib error.
                        zlib_failed = True
                        return
                if out_bytes:
                    if len(header_check) < len(SQLITE_HEADER):
                        need = len(SQLITE_HEADER) - len(header_check)
                        header_check.extend(out_bytes[:need])
                    dst.write(out_bytes)

            # Maintain a 32-byte trailing window for the auth tag + optional MD5 checksum.
            tail = src.read(DECRYPT_CHUNK_SIZE)
            if len(tail) < 32:
                raise DecryptionError("Encrypted database payload is truncated.")

            while True:
                nxt = src.read(DECRYPT_CHUNK_SIZE)
                if not nxt:
                    break
                buf = tail + nxt
                to_process = buf[:-32]
                tail = buf[-32:]
                db.file_hash.update(to_process)
                _write_plain(cipher.decrypt(to_process))

            if len(tail) > 32:
                to_process = tail[:-32]
                tail = tail[-32:]
                db.file_hash.update(to_process)
                _write_plain(cipher.decrypt(to_process))

            auth_tag = tail[:16]
            checksum = tail[16:]
            db.file_hash.update(auth_tag)
            is_multifile = db.file_hash.digest() != checksum

            if is_multifile:
                _write_plain(cipher.decrypt(auth_tag))
                expected_tag = checksum
            else:
                expected_tag = auth_tag

            try:
                cipher.verify(expected_tag)
            except ValueError as exc:
                raise DecryptionError(
                    "Authentication tag verification failed. Check that the 64-digit backup key matches this backup."
                ) from exc

            if zlib_failed:
                raise DecryptionError("Failed to decompress decrypted database payload.")

            if is_raw_sqlite is False:
                try:
                    flushed = decomp.flush()
                except zlib.error as exc:
                    raise DecryptionError("Failed to finish decompressing database.") from exc
                if flushed:
                    if len(header_check) < len(SQLITE_HEADER):
                        need = len(SQLITE_HEADER) - len(header_check)
                        header_check.extend(flushed[:need])
                    dst.write(flushed)

        if bytes(header_check) != SQLITE_HEADER:
            raise DecryptionError("Decrypted output is not a valid SQLite 3 database.")

        os.replace(tmp_output, output_path)
        return output_path
    except DecryptionError:
        secure_delete(tmp_output)
        raise
    except OSError as exc:
        secure_delete(tmp_output)
        raise DecryptionError(f"I/O error during decryption: {exc}") from exc
    except BaseException:
        secure_delete(tmp_output)
        raise


def secure_delete(path: Path) -> None:
    """Remove a temporary database file and any SQLite sidecars if present."""
    for candidate in (
        path,
        path.with_name(path.name + "-wal"),
        path.with_name(path.name + "-shm"),
        path.with_name(path.name + "-journal"),
    ):
        try:
            if candidate.is_file():
                candidate.unlink()
        except OSError:
            pass
