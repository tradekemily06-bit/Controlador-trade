"""Deterministic, read-only export of legacy SQLite fiscal databases.

Export is intentionally separate from PostgreSQL import/cutover. It refuses
ambiguous owners, incomplete schemas, integrity failures and FK violations.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any


FORMAT_VERSION = "controlador-fiscal-snapshot-v1"
FISCAL_TABLES = (
    "fiscal_reserve_settings",
    "fiscal_reserve_entries",
    "fiscal_reserve_pending_foreign",
    "fiscal_pending_reviews",
    "fiscal_reserve_pending_domestic",
    "fiscal_domestic_pending_reviews",
)
_PRIMARY_KEYS = {
    "fiscal_reserve_settings": ("owner_id", "category"),
    "fiscal_reserve_entries": ("entry_id",),
    "fiscal_reserve_pending_foreign": ("pending_id",),
    "fiscal_pending_reviews": ("review_id",),
    "fiscal_reserve_pending_domestic": ("pending_id",),
    "fiscal_domestic_pending_reviews": ("review_id",),
}
_OWNER_PATTERN = re.compile(r"^(?:single|tenant):[0-9a-f]{64}$")
_SHARD_FILENAME = re.compile(r"^([0-9a-f]{64})\.sqlite3$")


class FiscalSnapshotError(RuntimeError):
    """Raised when a fiscal SQLite source cannot be exported safely."""


def _canonical_json(value: Any) -> bytes:
    try:
        encoded = json.dumps(
            value, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise FiscalSnapshotError("snapshot contém valor não serializável ou não finito") from exc
    return encoded.encode("utf-8")


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value)).hexdigest()


def export_fiscal_database(
    database_path: str | Path,
    *,
    expected_owner_id: str | None = None,
    source_kind: str = "shared",
) -> dict[str, Any]:
    """Export one complete fiscal database from a consistent read-only snapshot."""
    path = Path(database_path).expanduser()
    if path.is_symlink() or not path.is_file():
        raise FiscalSnapshotError("banco fiscal de origem ausente ou link simbólico")
    resolved = path.resolve(strict=True)
    uri = f"file:{resolved.as_posix()}?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=20)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN")
        integrity = [row[0] for row in db.execute("PRAGMA integrity_check").fetchall()]
        if integrity != ["ok"]:
            raise FiscalSnapshotError("integrity_check do banco fiscal falhou")
        violations = db.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise FiscalSnapshotError("foreign_key_check encontrou vínculos fiscais inválidos")

        existing = {
            row["name"]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        missing = set(FISCAL_TABLES) - existing
        if missing:
            raise FiscalSnapshotError(
                "schema fiscal incompleto; tabelas ausentes: " + ", ".join(sorted(missing))
            )

        owner_ids: set[str] = set()
        tables: dict[str, Any] = {}
        for table in FISCAL_TABLES:
            columns = [row["name"] for row in db.execute(
                f'PRAGMA table_info("{table}")'
            ).fetchall()]
            if "owner_id" not in columns:
                raise FiscalSnapshotError(f"{table} não possui owner_id; exportação bloqueada")
            primary_key = _PRIMARY_KEYS[table]
            if any(column not in columns for column in primary_key):
                raise FiscalSnapshotError(f"chave primária inesperada em {table}")
            order_by = ", ".join(f'"{column}"' for column in primary_key)
            rows = [
                dict(row) for row in db.execute(
                    f'SELECT * FROM "{table}" ORDER BY {order_by}'
                ).fetchall()
            ]
            for row in rows:
                owner = row.get("owner_id")
                if not isinstance(owner, str) or not _OWNER_PATTERN.fullmatch(owner):
                    raise FiscalSnapshotError(f"{table} contém proprietário ausente ou inválido")
                owner_ids.add(owner)
            tables[table] = {
                "columns": columns,
                "row_count": len(rows),
                "rows_sha256": _sha256(rows),
                "rows": rows,
            }

        if len(owner_ids) > 1:
            raise FiscalSnapshotError(
                "o banco fiscal contém múltiplos proprietários; exportação unitária bloqueada"
            )
        if expected_owner_id is not None:
            if not isinstance(expected_owner_id, str) or not _OWNER_PATTERN.fullmatch(expected_owner_id):
                raise FiscalSnapshotError("expected_owner_id inválido")
            if owner_ids and owner_ids != {expected_owner_id}:
                raise FiscalSnapshotError("proprietário persistido diverge do proprietário esperado")
            owner_id = expected_owner_id
        elif owner_ids:
            owner_id = next(iter(owner_ids))
        else:
            raise FiscalSnapshotError(
                "banco fiscal vazio exige expected_owner_id explícito"
            )

        manifest = {
            "format_version": FORMAT_VERSION,
            "source_kind": source_kind,
            "owner_id": owner_id,
            "tables": {
                name: {
                    "columns": value["columns"],
                    "row_count": value["row_count"],
                    "rows_sha256": value["rows_sha256"],
                }
                for name, value in tables.items()
            },
        }
        return {
            **manifest,
            "tables": tables,
            "snapshot_sha256": _sha256(manifest),
        }
    finally:
        db.rollback()
        db.close()


def export_tenant_fiscal_shards(tenant_root: str | Path) -> list[dict[str, Any]]:
    """Export all discovered tenant shards; never infer ownership from filenames."""
    root = Path(tenant_root).expanduser()
    if root.is_symlink() or not root.exists():
        if not root.exists():
            return []
        raise FiscalSnapshotError("raiz fiscal tenant não pode ser link simbólico")
    resolved_root = root.resolve(strict=True)
    if not resolved_root.is_dir():
        raise FiscalSnapshotError("raiz fiscal tenant não é diretório")
    snapshots: list[dict[str, Any]] = []
    seen_owners: set[str] = set()
    for shard in sorted(resolved_root.iterdir()):
        if shard.is_symlink():
            raise FiscalSnapshotError("partição fiscal tenant contém link simbólico")
        if not shard.is_dir() or not re.fullmatch(r"[0-9a-f]{2}", shard.name):
            continue
        for database in sorted(shard.iterdir()):
            if database.is_symlink():
                raise FiscalSnapshotError("partição fiscal tenant contém arquivo simbólico")
            match = _SHARD_FILENAME.fullmatch(database.name)
            if not match:
                continue
            if match.group(1)[:2] != shard.name:
                raise FiscalSnapshotError("arquivo fiscal não corresponde à partição")
            resolved = database.resolve(strict=True)
            if not resolved.is_relative_to(resolved_root):
                raise FiscalSnapshotError("arquivo fiscal tenant fora da raiz autorizada")
            snapshot = export_fiscal_database(database, source_kind="tenant_shard")
            owner_id = snapshot["owner_id"]
            if owner_id in seen_owners:
                raise FiscalSnapshotError("proprietário fiscal duplicado em mais de uma partição")
            seen_owners.add(owner_id)
            snapshots.append(snapshot)
    return snapshots
