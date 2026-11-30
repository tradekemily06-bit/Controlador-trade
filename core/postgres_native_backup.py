"""PostgreSQL-native backup primitives.

This module deliberately stops at a verified local pg_dump artifact. Encryption,
off-site publication and isolated restore are separate stages and must not be
reported as complete merely because a dump was produced.
"""
from __future__ import annotations

import configparser
import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping


_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_MAX_DUMP_BYTES = 8 * 1024 * 1024 * 1024


class PostgresBackupError(RuntimeError):
    """A PostgreSQL backup could not be safely created or verified."""


@dataclass(frozen=True)
class PostgresDumpArtifact:
    path: Path
    database_id: str
    backup_id: str
    database_name: str
    postgres_version: str
    pg_dump_version: str
    size_bytes: int
    sha256: str
    created_at: str
    manifest_path: Path


class PostgresNativeBackup:
    """Create custom-format PostgreSQL dumps using a protected libpq service file.

    Passwords never appear in process arguments. The service file and passfile
    are supplied by deployment secret management and must be private to the
    executing account. This class does not upload, encrypt, restore or mutate a
    database.
    """

    def __init__(
        self,
        *,
        service_name: str,
        service_file: str | Path,
        passfile: str | Path,
        output_directory: str | Path,
        pg_dump: str = "pg_dump",
        pg_restore: str = "pg_restore",
        psql: str = "psql",
        timeout_seconds: int = 1800,
        max_dump_bytes: int = _MAX_DUMP_BYTES,
        extra_env: Mapping[str, str] | None = None,
    ) -> None:
        if not isinstance(service_name, str) or not _SAFE_ID.fullmatch(service_name):
            raise ValueError("PostgreSQL service name is invalid")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or not 10 <= timeout_seconds <= 86400:
            raise ValueError("timeout_seconds must be between 10 and 86400")
        if isinstance(max_dump_bytes, bool) or not isinstance(max_dump_bytes, int) or not 1 <= max_dump_bytes <= _MAX_DUMP_BYTES:
            raise ValueError("max_dump_bytes is outside the supported range")
        self.service_name = service_name
        self.service_file = Path(service_file).expanduser().resolve()
        self.passfile = Path(passfile).expanduser().resolve()
        self.output_directory = Path(output_directory).expanduser().resolve()
        self.pg_dump = pg_dump
        self.pg_restore = pg_restore
        self.psql = psql
        self.timeout_seconds = timeout_seconds
        self.max_dump_bytes = max_dump_bytes
        self.extra_env = dict(extra_env or {})
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in self.extra_env.items()):
            raise ValueError("extra_env must contain string keys and values")

    @staticmethod
    def _private_regular_file(path: Path, label: str) -> None:
        if path.is_symlink() or not path.is_file():
            raise PostgresBackupError(f"{label} must be a regular non-symlink file")
        if os.name != "nt":
            mode = path.stat().st_mode & 0o777
            if mode & 0o077:
                raise PostgresBackupError(f"{label} permissions must not grant group or other access")

    def _environment(self) -> dict[str, str]:
        self._private_regular_file(self.service_file, "PGSERVICEFILE")
        self._private_regular_file(self.passfile, "PGPASSFILE")
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(self.service_file, encoding="utf-8")
            service = parser[self.service_name]
        except (OSError, KeyError, configparser.Error) as exc:
            raise PostgresBackupError("PGSERVICEFILE does not contain the requested service") from exc
        if service.get("sslmode", "").strip() != "verify-full":
            raise PostgresBackupError("PostgreSQL service must enforce sslmode=verify-full")
        if not all(service.get(key, "").strip() for key in ("host", "dbname", "user")):
            raise PostgresBackupError("PostgreSQL service must define host, dbname and user")
        env = os.environ.copy()
        env.update(self.extra_env)
        env["PGSERVICEFILE"] = str(self.service_file)
        env["PGPASSFILE"] = str(self.passfile)
        return env

    def _run(self, args: list[str], *, env: dict[str, str], capture: bool = True) -> str:
        try:
            result = subprocess.run(
                args,
                check=False,
                capture_output=capture,
                text=True,
                timeout=self.timeout_seconds,
                env=env,
                shell=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PostgresBackupError(f"PostgreSQL utility failed: {type(exc).__name__}") from exc
        if result.returncode != 0:
            # Never include stdout/stderr: libpq and extensions can echo sensitive values.
            raise PostgresBackupError(f"PostgreSQL utility exited with status {result.returncode}")
        return (result.stdout or "").strip()

    def _database_identity(self, env: dict[str, str]) -> tuple[str, str]:
        output = self._run(
            [self.psql, "--no-psqlrc", "--tuples-only", "--no-align",
             "--set", "ON_ERROR_STOP=1", "--command",
             "SELECT current_database(), current_setting('server_version');",
             f"service={self.service_name}"],
            env=env,
        )
        fields = output.split("|")
        if len(fields) != 2 or not all(fields):
            raise PostgresBackupError("Could not establish PostgreSQL source identity")
        return fields[0], fields[1]

    def create_dump(self, *, database_id: str, backup_id: str) -> PostgresDumpArtifact:
        if not isinstance(database_id, str) or not _SAFE_ID.fullmatch(database_id):
            raise ValueError("database_id is invalid")
        if not isinstance(backup_id, str) or not _SAFE_ID.fullmatch(backup_id):
            raise ValueError("backup_id is invalid")
        env = self._environment()
        database_name, postgres_version = self._database_identity(env)
        self.output_directory.mkdir(parents=True, exist_ok=True)
        if self.output_directory.is_symlink():
            raise PostgresBackupError("output directory must not be a symlink")
        destination = self.output_directory / f"{database_id}-{backup_id}.dump"
        manifest_path = self.output_directory / f"{database_id}-{backup_id}.manifest.json"
        if destination.exists() or destination.is_symlink() or manifest_path.exists() or manifest_path.is_symlink():
            raise FileExistsError("backup artifact already exists; refusing to overwrite")

        version = self._run([self.pg_dump, "--version"], env=env)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".controlador-pg-", suffix=".dump", dir=self.output_directory
        )
        temporary = Path(temporary_name)
        published_dump = False
        published_manifest = False
        try:
            os.chmod(temporary, 0o600)
            with os.fdopen(descriptor, "wb") as output:
                try:
                    result = subprocess.run(
                        [self.pg_dump, "--format=custom", "--no-owner", "--no-acl",
                         "--no-password", f"service={self.service_name}"],
                        check=False, stdout=output, stderr=subprocess.PIPE,
                        timeout=self.timeout_seconds, env=env, shell=False,
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise PostgresBackupError(f"pg_dump failed: {type(exc).__name__}") from exc
                output.flush()
                os.fsync(output.fileno())
                if result.returncode != 0:
                    raise PostgresBackupError(f"pg_dump exited with status {result.returncode}")
            size = temporary.stat().st_size
            if not 0 < size <= self.max_dump_bytes:
                raise PostgresBackupError("pg_dump output is empty or exceeds configured size limit")
            listing = self._run(
                [self.pg_restore, "--list", str(temporary)], env=env
            )
            if not listing:
                raise PostgresBackupError("pg_restore did not recognize a non-empty archive")
            digest = hashlib.sha256()
            with temporary.open("rb") as source:
                for chunk in iter(lambda: source.read(8 * 1024 * 1024), b""):
                    digest.update(chunk)
            checksum = digest.hexdigest()
            created_at = datetime.now(timezone.utc).isoformat()
            manifest = {
                "format": "postgresql-custom-dump",
                "format_version": 1,
                "database_id": database_id,
                "backup_id": backup_id,
                "database_name": database_name,
                "postgres_version": postgres_version,
                "pg_dump_version": version,
                "created_at": created_at,
                "size_bytes": size,
                "sha256": checksum,
                "archive_list_verified": True,
                "encrypted": False,
                "offsite": False,
                "restore_drill": "NOT_RUN",
            }
            # Publish both files without replacing any existing artifact.
            os.link(temporary, destination)
            published_dump = True
            manifest_tmp = manifest_path.with_name(f".{manifest_path.name}.tmp")
            fd = os.open(manifest_tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(manifest, stream, sort_keys=True, separators=(",", ":"))
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.link(manifest_tmp, manifest_path)
                published_manifest = True
            finally:
                manifest_tmp.unlink(missing_ok=True)
            return PostgresDumpArtifact(
                path=destination, database_id=database_id, backup_id=backup_id,
                database_name=database_name, postgres_version=postgres_version,
                pg_dump_version=version, size_bytes=size, sha256=checksum,
                created_at=created_at, manifest_path=manifest_path,
            )
        except Exception:
            if published_manifest:
                manifest_path.unlink(missing_ok=True)
            if published_dump:
                destination.unlink(missing_ok=True)
            raise
        finally:
            temporary.unlink(missing_ok=True)
