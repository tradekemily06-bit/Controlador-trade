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
import contextlib
from datetime import datetime, timezone
from pathlib import Path

from core.postgres_native_backup import PostgresNativeBackup
from integration.aws_offsite_backup import build_aws_postgres_offsite_backup_service_from_environment


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"required backup setting is missing: {name}")
    return value


def _acquire_exclusive_lock(lock_path: Path):
    """Hold an OS advisory lock; a killed worker cannot leave a stale lock."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    stream = lock_path.open("a+", encoding="utf-8")
    try:
        os.chmod(lock_path, 0o600)
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            if lock_path.stat().st_size == 0:
                stream.write(" ")
                stream.flush()
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("another PostgreSQL backup worker holds the lock") from exc
        else:
            import fcntl
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("another PostgreSQL backup worker holds the lock") from exc
        stream.seek(0)
        stream.truncate()
        stream.write(json.dumps({"pid": os.getpid(), "started_at": datetime.now(timezone.utc).isoformat()}))
        stream.flush()
        os.fsync(stream.fileno())
        return stream
    except Exception:
        stream.close()
        raise


def _release_exclusive_lock(stream) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    finally:
        stream.close()


def run_backup_once() -> dict[str, object]:
    runtime_dir = Path(_required("CONTROLADOR_BACKUP_WORKER_STATE_DIR")).expanduser().resolve()
    lock_path = runtime_dir / "postgres-backup-worker.lock"
    lock = _acquire_exclusive_lock(lock_path)
    try:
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
        _release_exclusive_lock(lock)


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
