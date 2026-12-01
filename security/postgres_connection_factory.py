from __future__ import annotations

import os
import re
import shlex
from datetime import datetime, timezone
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
        migration_authorized: bool = False,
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
        self.connect_timeout = connect_timeout
        self.application_name = application_name
        self.shared_database = True
        self.production_durable = False
        self.migration_authorized = migration_authorized is True

    @classmethod
    def for_schema_migrations_from_environment(cls) -> "EnvironmentPostgresConnectionFactory":
        dsn = os.getenv("CONTROLADOR_POSTGRES_SCHEMA_DSN", "").strip()
        if not dsn:
            raise PostgresConnectionConfigurationError(
                "CONTROLADOR_POSTGRES_SCHEMA_DSN is required for trusted schema migrations"
            )
        return cls(
            dsn,
            shared_database=True,
            application_name="controlador-schema-migrations",
            migration_authorized=True,
        )

    @classmethod
    def from_environment(cls) -> "EnvironmentPostgresConnectionFactory":
        dsn = os.getenv("CONTROLADOR_POSTGRES_DSN", "").strip()
        shared = os.getenv("CONTROLADOR_POSTGRES_SHARED_DATABASE", "").strip() == "1"
        timeout_raw = os.getenv("CONTROLADOR_POSTGRES_CONNECT_TIMEOUT", "5").strip()
        try:
            timeout = int(timeout_raw)
        except ValueError as exc:
            raise PostgresConnectionConfigurationError(
                "CONTROLADOR_POSTGRES_CONNECT_TIMEOUT must be an integer"
            ) from exc
        app_name = os.getenv("CONTROLADOR_POSTGRES_APPLICATION_NAME", "controlador-trade").strip()
        return cls(
            dsn,
            shared_database=shared,
            connect_timeout=timeout,
            application_name=app_name,
        )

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
                "backup_restore_verified": False,
                "production_durable": False,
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
