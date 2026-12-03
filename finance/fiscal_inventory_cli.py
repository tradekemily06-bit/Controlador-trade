"""Local, read-only fiscal inventory runner.

Run only against a closed, protected copy of the legacy SQLite database.
The report contains aggregate metadata and file hashes, never row contents.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from finance.fiscal_schema import inspect_fiscal_database_readonly


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_manifest(database: Path) -> dict[str, dict[str, Any]]:
    manifest: dict[str, dict[str, Any]] = {}
    for candidate in (database, Path(str(database) + "-wal"), Path(str(database) + "-shm")):
        if candidate.exists():
            if not candidate.is_file():
                raise ValueError("database and SQLite sidecars must be regular files")
            stat = candidate.stat()
            manifest[candidate.name] = {
                "size_bytes": stat.st_size,
                "sha256": _sha256(candidate),
            }
    return manifest


def build_offline_inventory(database_path: str, *, closed_copy_confirmed: bool) -> dict[str, Any]:
    if not closed_copy_confirmed:
        raise ValueError("confirm that the input is a closed, protected copy; the original must remain immutable")
    supplied = Path(database_path).expanduser()
    if supplied.is_symlink():
        raise ValueError("symbolic links are not accepted; provide the explicit protected-copy path")
    database = supplied.resolve(strict=True)
    if not database.is_file():
        raise ValueError("input must be an existing regular SQLite database file")

    before = _file_manifest(database)
    # The existing inspector opens SQLite with mode=ro and query_only=ON.
    inventory = inspect_fiscal_database_readonly(str(database))
    after = _file_manifest(database)
    if before != after:
        raise RuntimeError("database or SQLite sidecars changed during inventory; discard report and create a stable copy")

    return {
        "report_type": "OFFLINE_FISCAL_MIGRATION_ASSESSMENT",
        "status": "INVENTORY_ONLY_NO_MIGRATION",
        "input_policy": {
            "closed_protected_copy_confirmed": True,
            "original_must_remain_immutable": True,
            "database_path_exposed": False,
            "database_and_sidecars_unchanged": True,
        },
        "file_manifest": before,
        "inventory": inventory,
        "migration_gate": {
            "ready": False,
            "owner_mapping": "NOT_PROVIDED",
            "automatic_owner_assignment": False,
            "explicit_evidence_required_per_owner": True,
            "review_history_reconciliation_required": True,
            "dry_run_required_before_any_migration": True,
            "independent_backup_and_rollback_verification_required": True,
        },
        "offline_migration_sequence": [
            "Preserve the original database and its SQLite sidecars as immutable evidence.",
            "Resolve every historical owner using explicit, independently verifiable evidence; never infer from the current login.",
            "Reconcile ownerless rows, multiple owners, null owners, orphan reviews, missing parents, and incomplete composite owner relationships.",
            "Prepare an owner mapping manifest with approver, evidence reference, timestamp, and SHA-256 signature.",
            "Run a dry-run against a separate disposable copy and compare per-table counts, owner cardinalities, review counts, and deterministic review-history digests.",
            "Require independent approval of the before/after manifest and all reconciliation exceptions.",
            "Only then plan a separately authorized migration with a verified pre-migration backup and tested rollback copy.",
        ],
        "rollback_plan": [
            "Stop all writers and isolate the migration target.",
            "Discard the migrated target; never reverse-edit the immutable source.",
            "Restore the pre-migration snapshot to a fresh database and verify its SHA-256 and table/review counts.",
            "Keep the failed target and sanitized logs quarantined for investigation; do not resume remote access.",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, help="Path to the closed protected SQLite copy")
    parser.add_argument("--output", required=True, help="Path for sanitized JSON report, outside the database directory")
    parser.add_argument("--closed-copy-confirmed", action="store_true", help="Confirm the input is a closed copy and original remains immutable")
    args = parser.parse_args(argv)

    try:
        report = build_offline_inventory(args.database, closed_copy_confirmed=args.closed_copy_confirmed)
        output = Path(args.output).expanduser()
        if output.exists() and output.is_dir():
            raise ValueError("report output must be a file path")
        database = Path(args.database).expanduser().resolve(strict=True)
        output_resolved = output.resolve()
        protected_paths = {database, Path(str(database) + "-wal"), Path(str(database) + "-shm")}
        if output_resolved in protected_paths:
            raise ValueError("report output must not overwrite the database or its sidecars")
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_name(output.name + ".tmp")
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + os.linesep, encoding="utf-8")
        temporary.replace(output)
        print(json.dumps({
            "status": report["status"],
            "report_written": True,
            "migration_ready": False,
            "tables_inventoried": len(report["inventory"]["tables"]),
            "findings": len(report["inventory"]["findings"]),
            "database_unchanged": report["input_policy"]["database_and_sidecars_unchanged"],
        }, ensure_ascii=False))
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"fiscal inventory failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
