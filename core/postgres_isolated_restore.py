from __future__ import annotations

"""Explicit restore of a verified PostgreSQL dump into a pre-provisioned empty target."""
import configparser
import hashlib
import os
import re
import subprocess
from pathlib import Path


class PostgresIsolatedRestoreError(RuntimeError):
    pass


def restore_dump_to_isolated_database(
    dump_path: str | Path,
    *,
    source_database_name: str,
    target_service_name: str,
    expected_target_database_name: str,
    service_file: str | Path,
    passfile: str | Path,
    pg_restore: str = "pg_restore",
    psql: str = "psql",
    timeout_seconds: int = 1800,
) -> dict[str, object]:
    """Restore only into a named, pre-created, empty isolated database.

    This function never creates, drops, truncates or cleans a database. The
    target service must be separately provisioned and use TLS verify-full.
    """
    safe_name = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}$")
    for value, label in (
        (source_database_name, "source database"),
        (expected_target_database_name, "target database"),
        (target_service_name, "target service"),
    ):
        if not isinstance(value, str) or not safe_name.fullmatch(value):
            raise ValueError(f"{label} identifier is invalid")
    if source_database_name == expected_target_database_name:
        raise PostgresIsolatedRestoreError("source and target database names must differ")
    if not 10 <= timeout_seconds <= 86400:
        raise ValueError("timeout_seconds is outside the supported range")
    dump = Path(dump_path)
    if dump.is_symlink() or not dump.is_file() or dump.stat().st_size <= 0:
        raise ValueError("restore dump must be a non-empty regular file")
    digest = hashlib.sha256()
    with dump.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(Path(service_file), encoding="utf-8")
    try:
        target = parser[target_service_name]
    except KeyError as exc:
        raise PostgresIsolatedRestoreError("target service is not configured") from exc
    if target.get("sslmode", "").strip() != "verify-full":
        raise PostgresIsolatedRestoreError("target service must enforce sslmode=verify-full")
    if not all(target.get(k, "").strip() for k in ("host", "dbname", "user")):
        raise PostgresIsolatedRestoreError("target service must define host, dbname and user")
    if target.get("dbname", "").strip() != expected_target_database_name:
        raise PostgresIsolatedRestoreError("configured target database does not match explicit target")
    for secret in (Path(service_file), Path(passfile)):
        if secret.is_symlink() or not secret.is_file():
            raise PostgresIsolatedRestoreError("libpq service and pass files must be regular files")
        if os.name != "nt" and secret.stat().st_mode & 0o077:
            raise PostgresIsolatedRestoreError("libpq service and pass files must be private")

    env = os.environ.copy()
    env["PGSERVICEFILE"] = str(Path(service_file).resolve())
    env["PGPASSFILE"] = str(Path(passfile).resolve())

    def run(args: list[str]) -> str:
        try:
            result = subprocess.run(args, capture_output=True, text=True, timeout=timeout_seconds,
                                    env=env, shell=False, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PostgresIsolatedRestoreError(f"PostgreSQL utility failed: {type(exc).__name__}") from exc
        if result.returncode:
            raise PostgresIsolatedRestoreError(f"PostgreSQL utility exited with status {result.returncode}")
        return (result.stdout or "").strip()

    # Re-validate the archive at the restore boundary. The artifact may have
    # been moved or replaced after backup creation; never query or modify the
    # target until pg_restore confirms that this exact file is a readable dump.
    run([pg_restore, "--list", str(dump)])

    identity = run([
        psql, "--no-psqlrc", "--tuples-only", "--no-align",
        "--set", "ON_ERROR_STOP=1", "--command",
        "SELECT current_database(), (SELECT count(*) FROM pg_class c "
        "JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname NOT IN ('pg_catalog','information_schema') "
        "AND n.nspname NOT LIKE 'pg_toast%') + "
        "(SELECT count(*) FROM pg_namespace WHERE nspname NOT IN "
        "('pg_catalog','information_schema','public') AND nspname NOT LIKE 'pg_toast%');",
        f"service={target_service_name}",
    ])
    fields = identity.split("|")
    if len(fields) != 2 or fields[0] != expected_target_database_name:
        raise PostgresIsolatedRestoreError("target database identity could not be verified")
    try:
        object_count = int(fields[1])
    except ValueError as exc:
        raise PostgresIsolatedRestoreError("target emptiness could not be verified") from exc
    if object_count != 0:
        raise PostgresIsolatedRestoreError("target database is not empty; refusing restore")
    run([
        pg_restore, "--exit-on-error", "--no-owner", "--no-acl",
        f"--dbname=service={target_service_name}", str(dump),
    ])
    post_identity = run([
        psql, "--no-psqlrc", "--tuples-only", "--no-align",
        "--set", "ON_ERROR_STOP=1", "--command",
        "SELECT current_database();", f"service={target_service_name}",
    ])
    if post_identity != expected_target_database_name:
        raise PostgresIsolatedRestoreError("target identity changed during restore")
    return {
        "status": "RESTORE_COMPLETED_TO_ISOLATED_TARGET",
        "source_database_name": source_database_name,
        "target_database_name": expected_target_database_name,
        "target_service_name": target_service_name,
        "dump_sha256": digest.hexdigest(),
        "target_was_empty_before_restore": True,
        "live_database_modified": False,
    }
