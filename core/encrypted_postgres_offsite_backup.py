from __future__ import annotations

"""Encrypted off-site transport for PostgreSQL custom-format dump artifacts.

Unlike the SQLite service, restore produces a verified opaque dump file. It
never opens a PostgreSQL connection and never executes pg_restore.
"""
import base64
import hashlib
import json
import json
import os
import re
import struct
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_MAGIC = b"CTPGSQL1"
_FORMAT = "controlador-encrypted-postgresql-backup"
_CHUNK = 8 * 1024 * 1024
_MAX = 8 * 1024 * 1024 * 1024
_MAX_HEADER = 64 * 1024
_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


@dataclass(frozen=True)
class PostgresOffsiteReceipt:
    object_key: str
    database_id: str
    backup_id: str
    plaintext_size: int
    plaintext_sha256: str
    encryption: str
    key_id: str
    created_at: str


@dataclass(frozen=True)
class PostgresRestoreStagingArtifact:
    path: Path
    database_id: str
    backup_id: str
    plaintext_size: int
    plaintext_sha256: str
    archive_list_verified: bool
    live_database_modified: bool = False


class EncryptedPostgresOffsiteBackupService:
    """AES-256-GCM envelope encryption backed by injected KMS and object store."""

    def __init__(self, object_store: Any, key_manager: Any, *,
                 pg_restore: str = "pg_restore",
                 temporary_directory: str | Path | None = None,
                 timeout_seconds: int = 1800) -> None:
        for obj, methods, label in (
            (object_store, ("put_file", "download_file"), "object_store"),
            (key_manager, ("wrap_data_key", "unwrap_data_key"), "key_manager"),
        ):
            if any(not callable(getattr(obj, method, None)) for method in methods):
                raise ValueError(f"{label} is incomplete")
        self.object_store = object_store
        self.key_manager = key_manager
        self.pg_restore = pg_restore
        self.temporary_directory = Path(temporary_directory).resolve() if temporary_directory else None
        self.timeout_seconds = timeout_seconds
        if self.temporary_directory:
            self.temporary_directory.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _id(value: str, name: str) -> str:
        if not isinstance(value, str) or not _SAFE.fullmatch(value):
            raise ValueError(f"{name} is invalid")
        return value

    def _temp(self, directory: Path | None = None, suffix: str = ".tmp") -> Path:
        selected = directory or self.temporary_directory
        if selected:
            selected.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="controlador-pg-offsite-", suffix=suffix, dir=selected)
        os.close(fd)
        os.chmod(name, 0o600)
        return Path(name)

    @staticmethod
    def _digest(path: Path) -> tuple[str, int]:
        h = hashlib.sha256()
        size = 0
        with path.open("rb") as f:
            while chunk := f.read(_CHUNK):
                size += len(chunk)
                if size > _MAX:
                    raise ValueError("PostgreSQL dump exceeds the 8 GiB limit")
                h.update(chunk)
        return h.hexdigest(), size

    def backup_file(self, source_path: str | Path, *, database_id: str,
                    backup_id: str, manifest_path: str | Path | None = None) -> PostgresOffsiteReceipt:
        database = self._id(database_id, "database_id")
        backup = self._id(backup_id, "backup_id")
        source = Path(source_path)
        if source.is_symlink() or not source.is_file():
            raise ValueError("PostgreSQL dump must be a regular non-symlink file")
        source = source.resolve()
        digest, size = self._digest(source)
        if not size:
            raise ValueError("PostgreSQL dump is empty")
        source_manifest = None
        if manifest_path is not None:
            manifest_file = Path(manifest_path)
            if manifest_file.is_symlink() or not manifest_file.is_file():
                raise ValueError("PostgreSQL dump manifest must be a regular file")
            source_manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
            if (not isinstance(source_manifest, dict)
                or source_manifest.get("format") != "postgresql-custom-dump"
                or source_manifest.get("database_id") != database
                or source_manifest.get("backup_id") != backup
                or source_manifest.get("sha256") != digest
                or source_manifest.get("size_bytes") != size):
                raise ValueError("PostgreSQL dump manifest does not match the dump artifact")
        data_key, nonce = os.urandom(32), os.urandom(12)
        key_id, wrapped = self.key_manager.wrap_data_key(data_key)
        if not isinstance(key_id, str) or not key_id.strip() or not isinstance(wrapped, bytes) or not wrapped:
            raise ValueError("KMS returned invalid wrapped key material")
        created = datetime.now(timezone.utc).isoformat()
        header = {
            "format": _FORMAT, "version": 1, "artifact_format": "postgresql-custom-dump",
            "database_id": database, "backup_id": backup, "created_at": created,
            "plaintext_size": size, "plaintext_sha256": digest, "algorithm": "AES-256-GCM",
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "key_id": key_id, "wrapped_key": base64.b64encode(wrapped).decode("ascii"),
            "source_manifest": source_manifest,
        }
        header_bytes = json.dumps(header, sort_keys=True, separators=(",", ":")).encode()
        if len(header_bytes) > _MAX_HEADER:
            raise ValueError("PostgreSQL backup header is too large")
        encrypted = self._temp(suffix=".ctbackup")
        object_key = f"controlador/backups/{database}/{backup}.ctbackup"
        try:
            encryptor = Cipher(algorithms.AES(data_key), modes.GCM(nonce)).encryptor()
            encryptor.authenticate_additional_data(header_bytes)
            current_hash, current_size = hashlib.sha256(), 0
            with source.open("rb") as src, encrypted.open("wb") as dst:
                dst.write(_MAGIC + struct.pack(">I", len(header_bytes)) + header_bytes)
                while chunk := src.read(_CHUNK):
                    current_hash.update(chunk)
                    current_size += len(chunk)
                    dst.write(encryptor.update(chunk))
                if current_size != size or current_hash.hexdigest() != digest:
                    raise RuntimeError("PostgreSQL dump changed during encryption")
                dst.write(encryptor.finalize())
                dst.write(encryptor.tag)
                dst.flush()
                os.fsync(dst.fileno())
            self.object_store.put_file(
                object_key, encrypted,
                metadata={"format": _FORMAT, "artifact-format": "postgresql-custom-dump",
                          "database-id": database, "backup-id": backup, "sha256": digest},
                if_absent=True,
            )
        finally:
            encrypted.unlink(missing_ok=True)
            data_key = b"\x00" * len(data_key)
        return PostgresOffsiteReceipt(object_key, database, backup, size, digest,
                                      "AES-256-GCM", key_id, created)

    def restore_to_staging(self, object_key: str, *, staging_directory: str | Path
                           ) -> PostgresRestoreStagingArtifact:
        if not isinstance(object_key, str):
            raise ValueError("invalid PostgreSQL backup object key")
        parts = object_key.split("/")
        if (len(parts) != 4 or parts[:2] != ["controlador", "backups"]
            or not _SAFE.fullmatch(parts[2]) or not parts[3].endswith(".ctbackup")
            or not _SAFE.fullmatch(parts[3][:-9])):
            raise ValueError("object key is outside the authorized backup namespace")
        staging = Path(staging_directory).resolve()
        staging.mkdir(parents=True, exist_ok=True)
        encrypted = self._temp(suffix=".download")
        plain = self._temp(directory=staging, suffix=".dump")
        try:
            # _temp creates a private placeholder; remove it because object stores
            # require an absent destination and create it with exclusive semantics.
            encrypted.unlink(missing_ok=True)
            try:
                self.object_store.download_file(object_key, encrypted)
            except (FileNotFoundError, KeyError) as exc:
                raise ValueError("PostgreSQL backup object is unavailable") from exc
            total = encrypted.stat().st_size
            if total < len(_MAGIC) + 4 + 16 or total > _MAX + _MAX_HEADER + 128:
                raise ValueError("encrypted PostgreSQL backup size is invalid")
            with encrypted.open("rb") as src:
                if src.read(len(_MAGIC)) != _MAGIC:
                    raise ValueError("PostgreSQL backup magic is invalid")
                raw_len = src.read(4)
                if len(raw_len) != 4:
                    raise ValueError("PostgreSQL backup header is truncated")
                header_len = struct.unpack(">I", raw_len)[0]
                if not 1 <= header_len <= _MAX_HEADER:
                    raise ValueError("PostgreSQL backup header length is invalid")
                header_bytes = src.read(header_len)
                if len(header_bytes) != header_len:
                    raise ValueError("PostgreSQL backup header is truncated")
                header = json.loads(header_bytes.decode("utf-8"))
                database = self._id(header.get("database_id"), "database_id")
                backup = self._id(header.get("backup_id"), "backup_id")
                if (header.get("format") != _FORMAT or header.get("version") != 1
                    or header.get("artifact_format") != "postgresql-custom-dump"
                    or database != parts[2] or backup + ".ctbackup" != parts[3]
                    or header.get("algorithm") != "AES-256-GCM"):
                    raise ValueError("PostgreSQL backup authenticated identity is invalid")
                expected_size, expected_hash = header.get("plaintext_size"), header.get("plaintext_sha256")
                if (isinstance(expected_size, bool) or not isinstance(expected_size, int)
                    or not 0 < expected_size <= _MAX or not isinstance(expected_hash, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", expected_hash)):
                    raise ValueError("PostgreSQL backup integrity metadata is invalid")
                nonce = base64.b64decode(header["nonce"], validate=True)
                wrapped = base64.b64decode(header["wrapped_key"], validate=True)
                if len(nonce) != 12 or not wrapped:
                    raise ValueError("PostgreSQL backup key metadata is invalid")
                key_id = header.get("key_id")
                if not isinstance(key_id, str) or not key_id:
                    raise ValueError("PostgreSQL backup KMS key is invalid")
                cipher_size = total - len(_MAGIC) - 4 - header_len - 16
                if cipher_size < 0:
                    raise ValueError("PostgreSQL backup ciphertext is truncated")
                src.seek(total - 16)
                tag = src.read(16)
                data_key = self.key_manager.unwrap_data_key(key_id, wrapped)
                if not isinstance(data_key, bytes) or len(data_key) != 32:
                    raise ValueError("KMS returned an invalid AES-256 key")
                decryptor = Cipher(algorithms.AES(data_key), modes.GCM(nonce, tag)).decryptor()
                decryptor.authenticate_additional_data(header_bytes)
                src.seek(len(_MAGIC) + 4 + header_len)
                digest, written, remaining = hashlib.sha256(), 0, cipher_size
                with plain.open("wb") as dst:
                    while remaining:
                        chunk = src.read(min(_CHUNK, remaining))
                        if not chunk:
                            raise ValueError("PostgreSQL backup ciphertext is truncated")
                        remaining -= len(chunk)
                        output = decryptor.update(chunk)
                        dst.write(output)
                        digest.update(output)
                        written += len(output)
                    dst.write(decryptor.finalize())
                    dst.flush()
                    os.fsync(dst.fileno())
                data_key = b"\x00" * len(data_key)
            if written != expected_size or digest.hexdigest() != expected_hash:
                raise ValueError("PostgreSQL backup checksum or size mismatch")
            # Validate archive structure without executing SQL or connecting to a DB.
            import subprocess
            result = subprocess.run([self.pg_restore, "--list", str(plain)],
                                    capture_output=True, text=True, timeout=self.timeout_seconds,
                                    shell=False, check=False)
            if result.returncode != 0 or not (result.stdout or "").strip():
                raise ValueError("pg_restore rejected the staged archive")
            final = staging / f"{database}-{backup}.staged.dump"
            os.link(plain, final)
            plain.unlink()
            os.chmod(final, 0o600)
            return PostgresRestoreStagingArtifact(final, database, backup, expected_size,
                                                   expected_hash, True, False)
        finally:
            encrypted.unlink(missing_ok=True)
            plain.unlink(missing_ok=True)
