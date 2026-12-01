from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.runtime_portability import (
    create_backup,
    recover_runtime_restore,
    restore_backup,
    verify_backup,
)

SQLITE_FILES = {"ecosystem-state.sqlite", "decision-memory.sqlite", "security-audit.sqlite"}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_hashes(runtime: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for path in sorted(runtime.iterdir()):
        if path.name not in {
            "operation-memory.json",
            "operational-safety.json",
            "execution-ledger.json",
            "execution-lifecycle.json",
            "automation-lifecycle.json",
            "runtime-checkpoint.json",
            *SQLITE_FILES,
        }:
            continue
        if path.is_symlink():
            raise ValueError(f"runtime state must not be a symlink: {path.name}")
        if path.is_file():
            hashes[path.name] = _sha256(path)
    return hashes


def validate_runtime_backup(runtime_dir: str | Path, output_dir: str | Path) -> dict[str, Any]:
    """Create and verify a backup, then restore it only into a fresh isolated directory.

    The application must remain stopped for the whole procedure. This function
    deliberately does not stop or start Windows services or modify the source
    runtime. A live process is rejected by create_backup's exclusive lock.
    """
    requested_runtime = Path(runtime_dir).expanduser()
    if requested_runtime.is_symlink() or not requested_runtime.is_dir():
        raise ValueError("runtime directory must exist and must not be a symlink")
    runtime = requested_runtime.resolve()

    requested_output = Path(output_dir).expanduser()
    requested_output.mkdir(parents=True, exist_ok=True)
    output = requested_output.resolve()
    if output == runtime or runtime in output.parents or output in runtime.parents:
        raise ValueError("output directory and runtime directory must be separate")

    before = _source_hashes(runtime)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = output / f"controlador-runtime-validation-{timestamp}.zip"
    if backup.exists():
        raise FileExistsError(backup)

    backup_result = create_backup(runtime, backup)
    manifest = verify_backup(backup)
    if manifest != {key: value for key, value in backup_result.items() if key != "backup"}:
        raise RuntimeError("backup manifest differs from the created backup result")

    with tempfile.TemporaryDirectory(prefix="controlador-restore-validation-", dir=output) as temp:
        isolated_runtime = Path(temp) / "restored-runtime"
        restore_result = restore_backup(backup, isolated_runtime)
        recovered = recover_runtime_restore(isolated_runtime)
        if recovered:
            raise RuntimeError(f"unexpected pending restore recovery: {recovered}")

        restored_files: list[dict[str, Any]] = []
        for item in manifest["files"]:
            name = item["path"]
            restored = isolated_runtime / name
            if not restored.is_file() or restored.is_symlink():
                raise RuntimeError(f"restored file missing or unsafe: {name}")
            digest = _sha256(restored)
            if digest != item["sha256"] or restored.stat().st_size != item["size"]:
                raise RuntimeError(f"restored file does not match manifest: {name}")

            entry: dict[str, Any] = {
                "path": name,
                "sha256": digest,
                "size": restored.stat().st_size,
                "verified": True,
            }
            if name in SQLITE_FILES:
                connection = sqlite3.connect(f"file:{restored.as_posix()}?mode=ro", uri=True)
                try:
                    integrity = connection.execute("PRAGMA integrity_check").fetchone()
                finally:
                    connection.close()
                if integrity != ("ok",):
                    raise RuntimeError(f"SQLite integrity_check failed for {name}: {integrity}")
                entry["sqlite_integrity_check"] = "ok"
            restored_files.append(entry)

    after = _source_hashes(runtime)
    if before != after:
        raise RuntimeError("source runtime files changed during validation; investigate before proceeding")

    return {
        "result": "PASS",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_runtime": str(runtime),
        "backup": str(backup),
        "manifest_verified": True,
        "source_unchanged": True,
        "isolated_restore_verified": True,
        "restored_files": restored_files,
        "restore_result": restore_result,
        "application_startup": "NOT_TESTED",
        "host_service_restart": "NOT_TESTED",
        "real_execution": "DISABLED",
        "crash_atomicity": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Validate a runtime backup by restoring it only into a new isolated directory."
    )
    parser.add_argument("--runtime-dir", required=True, help="Existing source runtime directory")
    parser.add_argument("--output-dir", required=True, help="Separate directory for backup and report")
    args = parser.parse_args()

    report = validate_runtime_backup(args.runtime_dir, args.output_dir)
    output = Path(args.output_dir).expanduser().resolve()
    report_path = output / f"runtime-validation-report-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"REPORT: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
