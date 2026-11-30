from __future__ import annotations

"""Provider-neutral encrypted off-site backup envelope for database snapshots.

Cloud object storage and KMS implementations are injected. This module never
stores plaintext data keys and never overwrites a remote backup object.
"""

import base64
import hashlib
import json
import os
import re
import sqlite3
import struct
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


_MAGIC = b"CTBKUP01"
_FORMAT_VERSION = 1
_CHUNK_SIZE = 8 * 1024 * 1024
_MAX_HEADER_BYTES = 64 * 1024
_MAX_BACKUP_BYTES = 8 * 1024 * 1024 * 1024
_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class BackupObjectStore(Protocol):
    """Off-host immutable object store; implementations must honor if_absent."""
    def put_file(self, object_key: str, file_path: Path, *,
                 metadata: dict[str, str], if_absent: bool) -> None: ...
    def download_file(self, object_key: str, file_path: Path) -> None: ...


class BackupKeyManager(Protocol):
    """KMS/HSM envelope-key interface; implementations must authenticate wrapping."""
    def wrap_data_key(self, data_key: bytes) -> tuple[str, bytes]: ...
    def unwrap_data_key(self, key_id: str, wrapped_key: bytes) -> bytes: ...


@dataclass(frozen=True)
class OffsiteBackupReceipt:
    object_key: str
    database_id: str
    backup_id: str
    plaintext_size: int
    plaintext_sha256: str
    encryption: str
    key_id: str
    created_at: str
    backup_format: str = "sqlite"


@dataclass(frozen=True)
class RestoreStagingArtifact:
    path: Path
    database_id: str
    backup_id: str
    plaintext_size: int
    plaintext_sha256: str
    integrity_check: str
    live_database_modified: bool = False


class EncryptedOffsiteBackupService:
    """Stream AES-256-GCM encrypted SQLite snapshots or PostgreSQL archives.

    A random data-encryption key is wrapped by the injected KMS provider.
    Restore writes only to a new staging file, verifies the GCM tag, checksum,
    size and a format-specific integrity validator, and never replaces a live
    database.
    """

    def __init__(self, object_store: BackupObjectStore, key_manager: BackupKeyManager,
                 *, temporary_directory: str | Path | None = None) -> None:
        if not callable(getattr(object_store, "put_file", None)) or not callable(
            getattr(object_store, "download_file", None)
        ):
            raise ValueError("object_store must implement put_file and download_file")
        if not callable(getattr(key_manager, "wrap_data_key", None)) or not callable(
            getattr(key_manager, "unwrap_data_key", None)
        ):
            raise ValueError("key_manager must implement authenticated wrap and unwrap")
        self.object_store = object_store
        self.key_manager = key_manager
        self.temporary_directory = (
            Path(temporary_directory).resolve() if temporary_directory is not None else None
        )
        if self.temporary_directory is not None:
            self.temporary_directory.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _component(value: str, field: str) -> str:
        if not isinstance(value, str) or not _COMPONENT.fullmatch(value):
            raise ValueError(f"{field} must be a safe 1-128 character identifier")
        return value

    @staticmethod
    def _hash_file(path: Path) -> tuple[str, int]:
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as source:
            while chunk := source.read(_CHUNK_SIZE):
                size += len(chunk)
                if size > _MAX_BACKUP_BYTES:
                    raise ValueError("backup exceeds the 8 GiB safety limit")
                digest.update(chunk)
        return digest.hexdigest(), size

    def _temporary_file(self, *, suffix: str, directory: Path | None = None) -> Path:
        selected_directory = directory or self.temporary_directory
        if selected_directory is not None:
            selected_directory.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(
            prefix="controlador-offsite-", suffix=suffix,
            dir=selected_directory, delete=False,
        )
        path = Path(handle.name)
        handle.close()
        os.chmod(path, 0o600)
        return path

    def backup_file(
        self,
        source_path: str | Path,
        *,
        database_id: str,
        backup_id: str,
        backup_format: str = "sqlite",
    ) -> OffsiteBackupReceipt:
        if backup_format not in {"sqlite", "postgresql"}:
            raise ValueError("backup_format must be sqlite or postgresql")
        database = self._component(database_id, "database_id")
        backup = self._component(backup_id, "backup_id")
        source = Path(source_path)
        if source.is_symlink() or not source.is_file():
            raise ValueError("source backup must be a regular non-symlink file")
        source = source.resolve()
        plaintext_sha256, plaintext_size = self._hash_file(source)
        if plaintext_size <= 0:
            raise ValueError("source backup is empty")

        data_key = os.urandom(32)
        nonce = os.urandom(12)
        key_id, wrapped_key = self.key_manager.wrap_data_key(data_key)
        if not isinstance(key_id, str) or not key_id.strip() or not isinstance(wrapped_key, bytes) or not wrapped_key:
            raise ValueError("KMS returned an invalid wrapped data key")
        created_at = datetime.now(timezone.utc).isoformat()
        header = {
            "format": f"controlador-encrypted-{backup_format}-backup",
            "version": _FORMAT_VERSION,
            "database_id": database,
            "backup_id": backup,
            "created_at": created_at,
            "plaintext_size": plaintext_size,
            "plaintext_sha256": plaintext_sha256,
            "algorithm": "AES-256-GCM",
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "key_id": key_id,
            "wrapped_key": base64.b64encode(wrapped_key).decode("ascii"),
        }
        header_bytes = json.dumps(
            header, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")
        if len(header_bytes) > _MAX_HEADER_BYTES:
            raise ValueError("backup header exceeds safety limit")

        encrypted_path = self._temporary_file(suffix=".ctbackup")
        object_key = f"controlador/backups/{database}/{backup}.ctbackup"
        try:
            encryptor = Cipher(algorithms.AES(data_key), modes.GCM(nonce)).encryptor()
            encryptor.authenticate_additional_data(header_bytes)
            with source.open("rb") as input_file, encrypted_path.open("wb") as output_file:
                output_file.write(_MAGIC)
                output_file.write(struct.pack(">I", len(header_bytes)))
                output_file.write(header_bytes)
                encrypted_hash = hashlib.sha256()
                encrypted_size = 0
                while chunk := input_file.read(_CHUNK_SIZE):
                    encrypted_hash.update(chunk)
                    encrypted_size += len(chunk)
                    output_file.write(encryptor.update(chunk))
                if encrypted_size != plaintext_size or encrypted_hash.hexdigest() != plaintext_sha256:
                    raise RuntimeError("source backup changed while it was being encrypted")
                output_file.write(encryptor.finalize())
                output_file.write(encryptor.tag)
                output_file.flush()
                os.fsync(output_file.fileno())
            self.object_store.put_file(
                object_key, encrypted_path,
                metadata={
                    "format": f"controlador-encrypted-{backup_format}-backup",
                    "database_id": database,
                    "backup_id": backup,
                    "sha256": plaintext_sha256,
                },
                if_absent=True,
            )
        finally:
            encrypted_path.unlink(missing_ok=True)
            # Drop the local reference; the key is never written to disk.
            data_key = b"\x00" * len(data_key)
        return OffsiteBackupReceipt(
            object_key=object_key,
            database_id=database,
            backup_id=backup,
            plaintext_size=plaintext_size,
            plaintext_sha256=plaintext_sha256,
            encryption="AES-256-GCM",
            key_id=key_id,
            created_at=created_at,
            backup_format=backup_format,
        )

    def restore_to_staging(
        self,
        object_key: str,
        *,
        staging_directory: str | Path,
        backup_format: str = "sqlite",
        integrity_validator: Callable[[Path], str] | None = None,
    ) -> RestoreStagingArtifact:
        if backup_format not in {"sqlite", "postgresql"}:
            raise ValueError("backup_format must be sqlite or postgresql")
        if integrity_validator is not None and not callable(integrity_validator):
            raise ValueError("integrity_validator must be callable")
        if not isinstance(object_key, str):
            raise ValueError("object_key is outside the authorized backup namespace")
        parts = object_key.split("/")
        if (
            len(parts) != 4 or parts[0:2] != ["controlador", "backups"]
            or not _COMPONENT.fullmatch(parts[2])
            or not parts[3].endswith(".ctbackup")
            or not _COMPONENT.fullmatch(parts[3][:-9])
        ):
            raise ValueError("object_key is outside the authorized backup namespace")
        staging = Path(staging_directory).resolve()
        staging.mkdir(parents=True, exist_ok=True)
        encrypted_path = self._temporary_file(suffix=".download")
        plaintext_suffix = ".restore.sqlite3" if backup_format == "sqlite" else ".restore.dump"
        plaintext_path = self._temporary_file(suffix=plaintext_suffix, directory=staging)
        try:
            self.object_store.download_file(object_key, encrypted_path)
            if encrypted_path.is_symlink() or not encrypted_path.is_file():
                raise ValueError("downloaded backup is not a regular file")
            total_size = encrypted_path.stat().st_size
            maximum_envelope_size = _MAX_BACKUP_BYTES + _MAX_HEADER_BYTES + len(_MAGIC) + 4 + 16
            if total_size <= 0 or total_size > maximum_envelope_size:
                raise ValueError("downloaded backup envelope exceeds the 8 GiB safety limit")
            with encrypted_path.open("rb") as encrypted:
                if encrypted.read(len(_MAGIC)) != _MAGIC:
                    raise ValueError("backup envelope magic is invalid")
                length_bytes = encrypted.read(4)
                if len(length_bytes) != 4:
                    raise ValueError("backup envelope header is truncated")
                header_length = struct.unpack(">I", length_bytes)[0]
                if not 1 <= header_length <= _MAX_HEADER_BYTES:
                    raise ValueError("backup envelope header length is invalid")
                header_bytes = encrypted.read(header_length)
                if len(header_bytes) != header_length:
                    raise ValueError("backup envelope header is truncated")
                header = json.loads(header_bytes.decode("utf-8"))
                if (
                    header.get("format") != f"controlador-encrypted-{backup_format}-backup"
                    or header.get("version") != _FORMAT_VERSION
                    or header.get("algorithm") != "AES-256-GCM"
                ):
                    raise ValueError("backup envelope format is unsupported")
                database = self._component(header.get("database_id"), "database_id")
                backup = self._component(header.get("backup_id"), "backup_id")
                if database != parts[2] or f"{backup}.ctbackup" != parts[3]:
                    raise ValueError("backup object path does not match authenticated backup identity")
                expected_size = header.get("plaintext_size")
                expected_hash = header.get("plaintext_sha256")
                if (
                    isinstance(expected_size, bool) or not isinstance(expected_size, int)
                    or not 0 < expected_size <= _MAX_BACKUP_BYTES
                    or not isinstance(expected_hash, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", expected_hash)
                ):
                    raise ValueError("backup integrity metadata is invalid")
                nonce = base64.b64decode(header["nonce"], validate=True)
                wrapped_key = base64.b64decode(header["wrapped_key"], validate=True)
                if len(nonce) != 12 or not wrapped_key:
                    raise ValueError("backup key metadata is invalid")
                key_id = header.get("key_id")
                if not isinstance(key_id, str) or not key_id.strip():
                    raise ValueError("backup KMS key identifier is invalid")
                ciphertext_size = total_size - len(_MAGIC) - 4 - header_length - 16
                if ciphertext_size < 0:
                    raise ValueError("backup ciphertext is truncated")
                data_key = self.key_manager.unwrap_data_key(key_id, wrapped_key)
                if not isinstance(data_key, bytes) or len(data_key) != 32:
                    raise ValueError("KMS returned an invalid data-encryption key")
                encrypted.seek(total_size - 16)
                authentication_tag = encrypted.read(16)
                if len(authentication_tag) != 16:
                    raise ValueError("backup authentication tag is truncated")
                decryptor = Cipher(
                    algorithms.AES(data_key),
                    modes.GCM(nonce, authentication_tag),
                ).decryptor()
                decryptor.authenticate_additional_data(header_bytes)
                encrypted.seek(len(_MAGIC) + 4 + header_length)
                digest = hashlib.sha256()
                written = 0
                with plaintext_path.open("wb") as output:
                    remaining = ciphertext_size
                    while remaining:
                        chunk = encrypted.read(min(_CHUNK_SIZE, remaining))
                        if not chunk:
                            raise ValueError("backup ciphertext is truncated")
                        remaining -= len(chunk)
                        plain = decryptor.update(chunk)
                        output.write(plain)
                        digest.update(plain)
                        written += len(plain)
                    output.write(decryptor.finalize())
                    output.flush()
                    os.fsync(output.fileno())
                data_key = b"\x00" * len(data_key)
            if written != expected_size or digest.hexdigest() != expected_hash:
                raise ValueError("restored backup checksum or size does not match its authenticated header")
            if plaintext_path.stat().st_size != expected_size:
                raise ValueError("restored backup size is inconsistent")
            if integrity_validator is not None:
                integrity_check = integrity_validator(plaintext_path)
            elif backup_format == "sqlite":
                with sqlite3.connect(f"file:{plaintext_path}?mode=ro", uri=True) as database_connection:
                    row = database_connection.execute("PRAGMA integrity_check").fetchone()
                integrity_check = row[0] if row is not None else None
            else:
                raise ValueError("PostgreSQL restore requires an archive integrity validator")
            if integrity_check != "ok":
                raise ValueError("restored backup failed its format-specific integrity check")
            final_suffix = ".staged.sqlite3" if backup_format == "sqlite" else ".staged.dump"
            final_path = staging / f"{database}-{backup}{final_suffix}"
            if final_path.exists() or final_path.is_symlink():
                raise FileExistsError("staging artifact already exists; refusing to overwrite")
            # Hard-link creation is atomic and fails if another restore created
            # the destination after the existence check; unlike replace it
            # cannot overwrite an existing staged artifact.
            os.link(plaintext_path, final_path)
            plaintext_path.unlink()
            os.chmod(final_path, 0o600)
            return RestoreStagingArtifact(
                path=final_path, database_id=database, backup_id=backup,
                plaintext_size=expected_size, plaintext_sha256=expected_hash,
                integrity_check=integrity_check,
            )
        except Exception:
            plaintext_path.unlink(missing_ok=True)
            raise
        finally:
            encrypted_path.unlink(missing_ok=True)
            plaintext_path.unlink(missing_ok=True)
