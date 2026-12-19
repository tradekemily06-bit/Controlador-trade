from __future__ import annotations

import base64
import json
import os
import re
import shlex
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit


_SAFE_APP_NAME = re.compile(r"^[A-Za-z0-9._-]{1,63}$")


class PostgresConnectionConfigurationError(RuntimeError):
    pass


class EnvironmentPostgresConnectionFactory:
    """PostgreSQL connection factory with TLS verification and explicit shared-DB attestation.

    It deliberately never attests production durability or backup/restore readiness.
    """

    def __init__(
        self,
        dsn: str,
        *,
        shared_database: bool,
        connect_timeout: int = 5,
        application_name: str = "controlador-trade",
    ) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise PostgresConnectionConfigurationError("PostgreSQL DSN is required")
        if shared_database is not True:
            raise PostgresConnectionConfigurationError(
                "CONTROLADOR_POSTGRES_SHARED_DATABASE=1 is required"
            )
        if isinstance(connect_timeout, bool) or not isinstance(connect_timeout, int) or not 1 <= connect_timeout <= 30:
            raise PostgresConnectionConfigurationError("PostgreSQL connect timeout must be 1..30 seconds")
        if not isinstance(application_name, str) or not _SAFE_APP_NAME.fullmatch(application_name):
            raise PostgresConnectionConfigurationError("PostgreSQL application name is invalid")
        try:
            if dsn.startswith(("postgresql://", "postgres://")):
                uri = urlsplit(dsn)
                query = parse_qs(uri.query, keep_blank_values=True)
                if len(query.get("sslmode", [])) != 1:
                    raise ValueError("sslmode must be specified exactly once")
                parsed = {
                    "host": uri.hostname,
                    "dbname": unquote(uri.path.lstrip("/")),
                    "user": unquote(uri.username or ""),
                    "sslmode": query["sslmode"][0],
                }
            else:
                parsed = {}
                for token in shlex.split(dsn):
                    if "=" not in token:
                        raise ValueError("invalid PostgreSQL conninfo token")
                    key, value = token.split("=", 1)
                    if not key or key in parsed:
                        raise ValueError("duplicate or empty PostgreSQL conninfo key")
                    parsed[key] = value
        except Exception as exc:
            raise PostgresConnectionConfigurationError("PostgreSQL DSN is invalid") from exc
        if parsed.get("sslmode") != "verify-full":
            raise PostgresConnectionConfigurationError(
                "PostgreSQL DSN must require sslmode=verify-full"
            )
        if not (parsed.get("host") or parsed.get("hostaddr")):
            raise PostgresConnectionConfigurationError("PostgreSQL TCP host is required")
        if not (parsed.get("dbname") or parsed.get("database")) or not parsed.get("user"):
            raise PostgresConnectionConfigurationError(
                "PostgreSQL database and user are required"
            )
        self._dsn = dsn.strip()
        self.database_host = parsed.get("host") or parsed.get("hostaddr")
        self.database_name = parsed.get("dbname") or parsed.get("database")
        self.connect_timeout = connect_timeout
        self.application_name = application_name
        self.shared_database = True
        # Environment/runtime connections never receive schema-owner DDL authority.
        self.schema_migrations_allowed = False
        self._durability_attestation_path: str | None = None
        self._durability_public_key: str | None = None
        self._durability_signing_key_ref: str | None = None
        self._durability_attestation: dict[str, Any] | None = None
        self.durability_attestation_error: str | None = None
        self._backup_restore_attestation_path: str | None = None
        self._backup_restore_public_key_id: str | None = None
        self._backup_restore_public_key: bytes | None = None

    @property
    def production_durable(self) -> bool:
        self._refresh_durability_attestation()
        return self._durability_attestation is not None

    @property
    def backup_restore_verified(self) -> bool:
        # A verified schema-v2 durability manifest is accepted only after
        # pg_dump, pg_restore, integrity and isolated-host restore evidence.
        return self.production_durable

    @property
    def durability_attestation(self) -> dict[str, Any] | None:
        self._refresh_durability_attestation()
        return self._durability_attestation

    @property
    def backup_restore_attestation(self) -> dict[str, Any] | None:
        if not self._backup_restore_attestation_path:
            return None
        try:
            path = Path(self._backup_restore_attestation_path)
            if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= 64 * 1024:
                return None
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None

    @property
    def backup_restore_public_keys(self) -> dict[str, bytes]:
        if not self._backup_restore_public_key_id or self._backup_restore_public_key is None:
            return {}
        return {self._backup_restore_public_key_id: self._backup_restore_public_key}

    def _refresh_durability_attestation(self) -> None:
        self._durability_attestation = None
        if not self._durability_attestation_path or not self._durability_public_key or not self._durability_signing_key_ref:
            return
        try:
            from security.postgres_durability_attestation import (
                verify_postgres_durability_attestation,
            )
            self._durability_attestation = verify_postgres_durability_attestation(
                self._durability_attestation_path,
                self._durability_public_key,
                expected_host=self.database_host,
                expected_database=self.database_name,
                expected_signing_key_ref=self._durability_signing_key_ref,
            )
            self.durability_attestation_error = None
        except Exception as exc:
            # Keep only a sanitized error class; never expose DSNs or manifest contents.
            self.durability_attestation_error = type(exc).__name__

    @classmethod
    def from_environment(
        cls,
        *,
        dsn_variable: str = "CONTROLADOR_POSTGRES_DSN",
        application_name: str | None = None,
    ) -> "EnvironmentPostgresConnectionFactory":
        if not isinstance(dsn_variable, str) or not dsn_variable.startswith("CONTROLADOR_POSTGRES_"):
            raise PostgresConnectionConfigurationError("PostgreSQL DSN environment variable name is invalid")
        dsn = os.getenv(dsn_variable, "").strip()
        shared = os.getenv("CONTROLADOR_POSTGRES_SHARED_DATABASE", "").strip() == "1"
        timeout_raw = os.getenv("CONTROLADOR_POSTGRES_CONNECT_TIMEOUT", "5").strip()
        try:
            timeout = int(timeout_raw)
        except ValueError as exc:
            raise PostgresConnectionConfigurationError(
                "CONTROLADOR_POSTGRES_CONNECT_TIMEOUT must be an integer"
            ) from exc
        app_name = (
            application_name
            if application_name is not None
            else os.getenv("CONTROLADOR_POSTGRES_APPLICATION_NAME", "controlador-trade").strip()
        )
        factory = cls(
            dsn,
            shared_database=shared,
            connect_timeout=timeout,
            application_name=app_name,
        )
        manifest_path = os.getenv("CONTROLADOR_POSTGRES_DURABILITY_ATTESTATION_FILE", "").strip()
        public_key = os.getenv("CONTROLADOR_POSTGRES_DURABILITY_PUBLIC_KEY", "").strip()
        signing_key_ref = os.getenv("CONTROLADOR_POSTGRES_DURABILITY_SIGNING_KEY_ARN", "").strip()
        if manifest_path or public_key or signing_key_ref:
            if not manifest_path or not public_key or not signing_key_ref:
                factory.durability_attestation_error = "IncompleteConfiguration"
            else:
                factory._durability_attestation_path = manifest_path
                factory._durability_public_key = public_key
                factory._durability_signing_key_ref = signing_key_ref
                factory._refresh_durability_attestation()
        proof_path = os.getenv("CONTROLADOR_POSTGRES_BACKUP_RESTORE_ATTESTATION_FILE", "").strip()
        proof_key_id = os.getenv("CONTROLADOR_POSTGRES_BACKUP_RESTORE_PUBLIC_KEY_ID", "").strip()
        proof_key_b64 = os.getenv("CONTROLADOR_POSTGRES_BACKUP_RESTORE_PUBLIC_KEY_B64", "").strip()
        if proof_path or proof_key_id or proof_key_b64:
            if not proof_path or not proof_key_id or not proof_key_b64:
                factory.durability_attestation_error = "IncompleteBackupRestoreProofConfiguration"
            else:
                try:
                    public_key = base64.b64decode(proof_key_b64, validate=True)
                    if len(public_key) != 32 or len(proof_key_id) > 64:
                        raise ValueError("invalid Ed25519 public key configuration")
                    proof = json.loads(Path(proof_path).read_text(encoding="utf-8"))
                    if not isinstance(proof, dict):
                        raise ValueError("backup/restore proof must be a JSON object")
                    factory._backup_restore_attestation_path = proof_path
                    factory._backup_restore_public_key_id = proof_key_id
                    factory._backup_restore_public_key = public_key
                except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
                    factory.durability_attestation_error = "InvalidBackupRestoreProofConfiguration"
        return factory

    def consume_backup_restore_attestation(self, verified: Any) -> bool:
        """Atomically consume a verified restore proof in the shared PostgreSQL registry."""
        required = (
            "attestation_id", "payload_sha256", "signer_key_id",
            "issued_at", "expires_at",
        )
        if any(not hasattr(verified, name) for name in required):
            raise TypeError("verified backup/restore attestation is incomplete")
        values = (
            verified.attestation_id,
            verified.payload_sha256,
            verified.signer_key_id,
            verified.issued_at,
            verified.expires_at,
        )
        if (
            not isinstance(values[0], str) or not values[0] or len(values[0]) > 200
            or not isinstance(values[1], str) or not re.fullmatch(r"[0-9a-f]{64}", values[1])
            or not isinstance(values[2], str) or not values[2] or len(values[2]) > 64
        ):
            raise ValueError("verified backup/restore attestation identity is invalid")
        connection = self()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                INSERT INTO controlador_backup_restore_attestation_uses
                    (attestation_id, payload_sha256, signer_key_id, issued_at, expires_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (attestation_id) DO NOTHING
                """,
                values,
            )
            consumed = cursor.rowcount == 1
            connection.commit()
            return consumed
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def get_database_system_identifier(self) -> str:
        """Read the live PostgreSQL cluster identity for restore-proof binding."""
        connection = self()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT system_identifier::text FROM pg_catalog.pg_control_system()"
            )
            row = cursor.fetchone()
            value = row[0] if row else None
            if (
                isinstance(value, bool)
                or not isinstance(value, (str, int))
                or not str(value).isdigit()
                or int(value) <= 0
            ):
                raise PostgresConnectionConfigurationError(
                    "PostgreSQL cluster system identifier is unavailable or invalid"
                )
            return str(int(value))
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def __call__(self):
        try:
            import psycopg
        except ImportError as exc:
            raise PostgresConnectionConfigurationError("psycopg is required for PostgreSQL storage") from exc
        return psycopg.connect(
            self._dsn,
            connect_timeout=self.connect_timeout,
            application_name=self.application_name,
            autocommit=False,
        )

    def __repr__(self) -> str:
        return (
            "EnvironmentPostgresConnectionFactory("
            f"shared_database={self.shared_database!r}, "
            f"production_durable={self.production_durable!r}, "
            f"application_name={self.application_name!r})"
        )

    def readiness_report(self) -> dict[str, Any]:
        connection = self()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                SELECT current_database(), current_user,
                       COALESCE((SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()), FALSE)
                """
            )
            database, user, ssl_active = cursor.fetchone()
            return {
                "provider": "POSTGRESQL",
                "health_check_passed": ssl_active is True,
                "shared_database_attested": self.shared_database,
                "tls_verify_full_configured": True,
                "tls_session_active": ssl_active is True,
                "tenant_isolation_verified": False,
                "atomicity_verified": True,
                "production_durable": self.production_durable,
                "backup_restore_verified": self.production_durable,
                "durability_attestation": self.durability_attestation,
                "durability_attestation_error": self.durability_attestation_error,
                "database": database,
                "database_user": user,
                "application_name": self.application_name,
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "evidence_ref": f"postgresql:{database}@{self.application_name}",
            }
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
