from __future__ import annotations

"""One-shot PostgreSQL backup worker intended for an external scheduler.

Run with: python -m integration.postgres_backup_worker
The operating system/container scheduler, not the analyst web process, owns cadence.
"""
import json
import os
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from core.postgres_native_backup import PostgresNativeBackup
from integration.aws_offsite_backup import build_aws_postgres_offsite_backup_service_from_environment


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"required backup setting is missing: {name}")
    return value


def run_backup_once() -> dict[str, object]:
    runtime_dir = Path(_required("CONTROLADOR_BACKUP_WORKER_STATE_DIR")).expanduser().resolve()
    runtime_dir.mkdir(parents=True, exist_ok=True)
    lock_path = runtime_dir / "postgres-backup-worker.lock"
    try:
        descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise RuntimeError("another PostgreSQL backup worker holds the lock") from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as lock:
            lock.write(json.dumps({"pid": os.getpid(), "started_at": datetime.now(timezone.utc).isoformat()}))
            lock.flush()
            os.fsync(lock.fileno())

        service = _required("CONTROLADOR_POSTGRES_BACKUP_SERVICE")
        service_file = _required("CONTROLADOR_POSTGRES_SERVICE_FILE")
        passfile = _required("CONTROLADOR_POSTGRES_PASSFILE")
        database_id = _required("CONTROLADOR_POSTGRES_BACKUP_DATABASE_ID")
        workdir = Path(_required("CONTROLADOR_BACKUP_WORK_DIR")).expanduser().resolve()
        pg_dump = os.getenv("CONTROLADOR_PG_DUMP_BIN", "pg_dump")
        pg_restore = os.getenv("CONTROLADOR_PG_RESTORE_BIN", "pg_restore")
        psql = os.getenv("CONTROLADOR_PSQL_BIN", "psql")
        timeout = int(os.getenv("CONTROLADOR_POSTGRES_BACKUP_TIMEOUT_SECONDS", "1800"))
        backup_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]

        native = PostgresNativeBackup(
            service_name=service, service_file=service_file, passfile=passfile,
            output_directory=workdir, pg_dump=pg_dump, pg_restore=pg_restore,
            psql=psql, timeout_seconds=timeout,
        )
        artifact = None
        try:
            artifact = native.create_dump(database_id=database_id, backup_id=backup_id)
            # Constructing the AWS provider can fail (missing IAM/config); keep
            # plaintext cleanup in this finally so that failure cannot strand a dump.
            offsite = build_aws_postgres_offsite_backup_service_from_environment()
            receipt = offsite.backup_file(
                artifact.path, database_id=artifact.database_id, backup_id=artifact.backup_id,
                manifest_path=artifact.manifest_path
            )
            return {
                "status": "OFFSITE_BACKUP_CREATED",
                "database_id": receipt.database_id,
                "backup_id": receipt.backup_id,
                "object_key": receipt.object_key,
                "plaintext_size": receipt.plaintext_size,
                "plaintext_sha256": receipt.plaintext_sha256,
                "encryption": receipt.encryption,
                "created_at": receipt.created_at,
                "restore_drill": "NOT_RUN",
            }
        finally:
            if artifact is not None:
                artifact.path.unlink(missing_ok=True)
                artifact.manifest_path.unlink(missing_ok=True)
    finally:
        lock_path.unlink(missing_ok=True)


def main() -> int:
    try:
        result = run_backup_once()
    except Exception as exc:
        print(json.dumps({
            "status": "FAILED",
            "error_class": type(exc).__name__,
            "message": str(exc)[:300],
        }, sort_keys=True), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
