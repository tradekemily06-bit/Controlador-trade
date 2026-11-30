from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from core.encrypted_offsite_backup import EncryptedOffsiteBackupService
from security.postgres_connection_factory import EnvironmentPostgresConnectionFactory


_VERSION = re.compile(r"PostgreSQL\)\s+(\d+)(?:\.\d+)?")
_DATABASE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class PostgresOffsiteBackupService:
    """pg_dump custom archives encrypted with the shared KMS/S3 envelope service."""

    def __init__(
        self,
        source_connection_factory: EnvironmentPostgresConnectionFactory,
        encrypted_backup_service: EncryptedOffsiteBackupService,
        *,
        restore_connection_factory: EnvironmentPostgresConnectionFactory | None = None,
        restore_drill_enabled: bool = False,
        restore_target_acknowledged: bool = False,
        pg_dump_executable: str = "pg_dump",
        pg_restore_executable: str = "pg_restore",
        timeout_seconds: int = 3600,
    ) -> None:
        if getattr(source_connection_factory, "shared_database", False) is not True:
            raise ValueError("source PostgreSQL connection must be attested as shared")
        if not callable(getattr(encrypted_backup_service, "backup_file", None)) or not callable(
            getattr(encrypted_backup_service, "restore_to_staging", None)
        ):
            raise ValueError("encrypted backup service is incomplete")
        if not isinstance(restore_drill_enabled, bool):
            raise ValueError("restore_drill_enabled must be boolean")
        if restore_drill_enabled:
            if restore_connection_factory is None:
                raise ValueError("restore drill requires a dedicated restore database")
            if restore_target_acknowledged is not True:
                raise ValueError("restore drill requires explicit disposable-database acknowledgement")
            target_name = getattr(restore_connection_factory, "database_name", None)
            source_name = getattr(source_connection_factory, "database_name", None)
            if (
                not isinstance(target_name, str)
                or not target_name.startswith("controlador_restore_")
                or target_name == source_name
            ):
                raise ValueError("restore target database must use controlador_restore_ prefix and differ from source")
        if not isinstance(pg_dump_executable, str) or not pg_dump_executable:
            raise ValueError("pg_dump executable is required")
        if not isinstance(pg_restore_executable, str) or not pg_restore_executable:
            raise ValueError("pg_restore executable is required")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or not 30 <= timeout_seconds <= 86400:
            raise ValueError("PostgreSQL backup timeout must be 30..86400 seconds")
        self.source = source_connection_factory
        self.restore_target = restore_connection_factory
        self.encrypted = encrypted_backup_service
        self.restore_drill_enabled = restore_drill_enabled
        self.pg_dump_executable = shutil.which(pg_dump_executable) or pg_dump_executable
        self.pg_restore_executable = shutil.which(pg_restore_executable) or pg_restore_executable
        self.timeout_seconds = timeout_seconds
        self._last_restore_drill_passed = False
        self._last_restore_drill_at: str | None = None

    @staticmethod
    def _run(command: list[str], *, environment: dict[str, str], timeout: int) -> subprocess.CompletedProcess:
        try:
            result = subprocess.run(
                command,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("PostgreSQL client executable is unavailable") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("PostgreSQL backup or restore command timed out") from exc
        if result.returncode != 0:
            # Do not expose stderr: client diagnostics can contain connection details.
            raise RuntimeError(f"PostgreSQL client command failed with exit code {result.returncode}")
        return result

    def _client_major(self, executable: str) -> int:
        result = self._run(
            [executable, "--version"],
            environment=dict(os.environ),
            timeout=30,
        )
        match = _VERSION.search(result.stdout.decode("utf-8", errors="replace"))
        if match is None:
            raise RuntimeError("PostgreSQL client version could not be determined")
        return int(match.group(1))

    @staticmethod
    def _server_major(factory: EnvironmentPostgresConnectionFactory) -> int:
        connection = factory()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("SHOW server_version_num")
            row = cursor.fetchone()
            value = int(row[0])
            return value // 10000
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    @staticmethod
    def _validate_archive(path: Path, *, pg_restore_executable: str) -> str:
        result = subprocess.run(
            [pg_restore_executable, "--list", str(path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
            check=False,
        )
        if result.returncode != 0 or b"TOC Entries" not in result.stdout:
            raise ValueError("PostgreSQL custom archive failed pg_restore listing validation")
        return "ok"

    def _restore_drill(self, object_key: str, staging_directory: str) -> None:
        assert self.restore_target is not None
        target_name = self.restore_target.database_name
        if not isinstance(target_name, str) or not target_name.startswith("controlador_restore_"):
            raise ValueError("restore target is not a dedicated disposable database")
        staging = self.encrypted.restore_to_staging(
            object_key,
            staging_directory=staging_directory,
            backup_format="postgresql",
            integrity_validator=lambda path: self._validate_archive(
                path, pg_restore_executable=self.pg_restore_executable
            ),
        )
        try:
            target_environment = dict(os.environ)
            target_environment.pop("PGPASSWORD", None)
            with tempfile.TemporaryDirectory(prefix="controlador-pg-restore-auth-") as auth_dir:
                target_environment.update(self.restore_target.pg_cli_environment(auth_dir))
                self._run(
                    [
                        self.pg_restore_executable,
                        "--exit-on-error",
                        "--single-transaction",
                        "--clean",
                        "--if-exists",
                        "--no-owner",
                        "--no-privileges",
                        str(staging.path),
                    ],
                    environment=target_environment,
                    timeout=self.timeout_seconds,
                )
            connection = self.restore_target()
            cursor = None
            try:
                cursor = connection.cursor()
                cursor.execute(
                    """
                    SELECT current_database(),
                           count(*) FILTER (WHERE relkind IN ('r','v','m'))
                    FROM pg_class
                    WHERE relnamespace='public'::regnamespace
                    GROUP BY current_database()
                    """
                )
                row = cursor.fetchone()
                if row is None or row[0] != target_name or int(row[1]) < 1:
                    raise RuntimeError("PostgreSQL restore drill did not produce public relations")
            finally:
                if cursor is not None:
                    cursor.close()
                connection.close()
        finally:
            staging.path.unlink(missing_ok=True)

    def backup(self) -> dict[str, Any]:
        database_id = self.source.database_name
        if not isinstance(database_id, str) or not _DATABASE.fullmatch(database_id):
            return {
                "status": "PARTIAL_OR_FAILED",
                "results": [{"status": "BACKUP_FAILED", "error_class": "InvalidDatabaseIdentity"}],
                "execution_authorized": False,
            }
        try:
            source_major = self._server_major(self.source)
            dump_major = self._client_major(self.pg_dump_executable)
            restore_major = self._client_major(self.pg_restore_executable)
            if dump_major < source_major or restore_major < source_major:
                raise RuntimeError("pg_dump/pg_restore client must be same major or newer than source server")
            if self.restore_drill_enabled:
                target_major = self._server_major(self.restore_target)
                if target_major < source_major:
                    raise RuntimeError("restore target PostgreSQL major must be same or newer than source")
            with tempfile.TemporaryDirectory(prefix="controlador-pg-backup-") as directory:
                dump_path = Path(directory) / f"{database_id}.dump"
                source_environment = dict(os.environ)
                source_environment.pop("PGPASSWORD", None)
                with tempfile.TemporaryDirectory(prefix="controlador-pg-auth-") as auth_dir:
                    source_environment.update(self.source.pg_cli_environment(auth_dir))
                    self._run(
                        [
                            self.pg_dump_executable,
                            "--format=custom",
                            "--no-owner",
                            "--no-privileges",
                            "--file",
                            str(dump_path),
                        ],
                        environment=source_environment,
                        timeout=self.timeout_seconds,
                    )
                if not dump_path.is_file() or dump_path.is_symlink() or dump_path.stat().st_size <= 0:
                    raise RuntimeError("pg_dump did not produce a regular non-empty archive")
                backup_id = (
                    datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                    + "-"
                    + uuid.uuid4().hex[:12]
                )
                receipt = self.encrypted.backup_file(
                    dump_path,
                    database_id=database_id,
                    backup_id=backup_id,
                    backup_format="postgresql",
                )
                restore_drill = "NOT_RUN"
                if self.restore_drill_enabled:
                    self._restore_drill(receipt.object_key, directory)
                    restore_drill = "PASSED"
                    self._last_restore_drill_passed = True
                    self._last_restore_drill_at = datetime.now(timezone.utc).isoformat()
                else:
                    self._last_restore_drill_passed = False
                    self._last_restore_drill_at = None
                return {
                    "status": "SUCCESS",
                    "provider": "POSTGRESQL_PG_DUMP_ENCRYPTED_OFFSITE",
                    "results": [{
                        "status": "BACKUP_CREATED",
                        "id": database_id,
                        "backup_id": backup_id,
                        "object_key": receipt.object_key,
                        "plaintext_size": receipt.plaintext_size,
                        "plaintext_sha256": receipt.plaintext_sha256,
                        "backup_format": "postgresql",
                        "restore_drill": restore_drill,
                    }],
                    "restore_drill": restore_drill,
                    "execution_authorized": False,
                }
        except Exception as exc:
            self._last_restore_drill_passed = False
            self._last_restore_drill_at = None
            return {
                "status": "PARTIAL_OR_FAILED",
                "provider": "POSTGRESQL_PG_DUMP_ENCRYPTED_OFFSITE",
                "results": [{
                    "status": "BACKUP_FAILED",
                    "error_class": type(exc).__name__,
                }],
                "restore_drill": "FAILED" if self.restore_drill_enabled else "NOT_CONFIGURED",
                "execution_authorized": False,
            }

    def readiness_report(self) -> dict[str, Any]:
        object_report_fn = getattr(self.encrypted.object_store, "readiness_report", None)
        key_report_fn = getattr(self.encrypted.key_manager, "readiness_report", None)
        object_report = object_report_fn() if callable(object_report_fn) else {}
        key_report = key_report_fn() if callable(key_report_fn) else {}
        return {
            "provider": "POSTGRESQL_PG_DUMP_ENCRYPTED_OFFSITE",
            "health_check_passed": (
                object_report.get("health_check_passed") is True
                and key_report.get("health_check_passed") is True
                and key_report.get("key_rotation_verified") is True
            ),
            "tenant_isolation_verified": False,
            "atomicity_verified": object_report.get("atomicity_verified") is True,
            "backup_restore_verified": self._last_restore_drill_passed,
            "restore_drill_checked_at": self._last_restore_drill_at,
            "source_database": self.source.database_name,
            "restore_target_database": (
                self.restore_target.database_name if self.restore_target is not None else None
            ),
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "evidence_ref": object_report.get("evidence_ref"),
            "production_durable_claim_trusted": False,
        }
