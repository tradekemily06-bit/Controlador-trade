"""Deterministic, read-only export of legacy SQLite fiscal databases.

Export is intentionally separate from PostgreSQL import/cutover. It refuses
ambiguous owners, incomplete schemas, integrity failures and FK violations.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from decimal import Decimal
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


def _normalize_for_hash(value: Any) -> Any:
    if isinstance(value, Decimal):
        return "0" if value == 0 else format(value.normalize(), "f")
    if isinstance(value, float):
        decimal_value = Decimal(str(value))
        return "0" if decimal_value == 0 else format(decimal_value.normalize(), "f")
    if isinstance(value, dict):
        return {key: _normalize_for_hash(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_for_hash(item) for item in value]
    return value


def _canonical_json(value: Any) -> bytes:
    try:
        encoded = json.dumps(
            _normalize_for_hash(value), ensure_ascii=False, sort_keys=True,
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


_EXPECTED_COLUMNS = {
    "fiscal_reserve_settings": {
        "owner_id", "category", "rate", "rate_source",
    },
    "fiscal_reserve_entries": {
        "entry_id", "owner_id", "category", "entry_type", "realized_result_brl",
        "reserve_rate", "reserve_amount_brl", "reference", "occurred_on",
        "created_at", "notes",
    },
    "fiscal_reserve_pending_foreign": {
        "pending_id", "owner_id", "reference", "original_amount", "original_currency",
        "instrument", "jurisdiction", "occurred_on", "fx_rate", "fx_date", "fx_source",
        "notes", "status", "original_result", "record_kind", "tax_residency_at_event",
        "income_nature", "event_type", "fx_conversion_method", "institution",
        "custody_location", "contract_type", "acquisition_cost", "transaction_fees",
        "foreign_tax_paid", "created_at",
    },
    "fiscal_pending_reviews": {
        "review_id", "owner_id", "pending_id", "candidate_classification",
        "confirmed_jurisdiction", "reviewer_name", "reviewer_role",
        "professional_registration", "evidence_reference", "reviewed_on",
        "review_notes", "created_at",
    },
    "fiscal_reserve_pending_domestic": {
        "pending_id", "owner_id", "reference", "category_candidate", "instrument",
        "market_scope", "occurred_on", "realized_result_brl", "notes", "status",
        "created_at",
    },
    "fiscal_domestic_pending_reviews": {
        "review_id", "owner_id", "pending_id", "candidate_classification",
        "confirmed_jurisdiction", "reviewer_name", "reviewer_role",
        "professional_registration", "evidence_reference", "reviewed_on",
        "review_notes", "created_at",
    },
}


def import_fiscal_snapshot(
    snapshot: dict[str, Any],
    *,
    connection_factory: Any,
) -> dict[str, Any]:
    """Import one verified owner snapshot atomically and idempotently into PostgreSQL.

    The destination connection must use a non-owner runtime role with forced RLS.
    Existing rows are accepted only when the complete owner snapshot reconciles.
    Any mismatch rolls the entire import back.
    """
    if not callable(connection_factory):
        raise FiscalSnapshotError("connection_factory PostgreSQL obrigatório")
    if getattr(connection_factory, "shared_database", False) is not True:
        raise FiscalSnapshotError("banco PostgreSQL compartilhado não atestado")
    if getattr(connection_factory, "production_durable", False) is not True:
        raise FiscalSnapshotError("persistência PostgreSQL durável não atestada")
    if not isinstance(snapshot, dict) or snapshot.get("format_version") != FORMAT_VERSION:
        raise FiscalSnapshotError("formato de snapshot fiscal inválido")
    owner_id = snapshot.get("owner_id")
    if not isinstance(owner_id, str) or not _OWNER_PATTERN.fullmatch(owner_id):
        raise FiscalSnapshotError("proprietário do snapshot inválido")
    tables = snapshot.get("tables")
    if not isinstance(tables, dict) or set(tables) != set(FISCAL_TABLES):
        raise FiscalSnapshotError("snapshot fiscal incompleto")

    manifest_tables: dict[str, Any] = {}
    for table in FISCAL_TABLES:
        item = tables[table]
        if not isinstance(item, dict):
            raise FiscalSnapshotError(f"conteúdo inválido em {table}")
        columns = item.get("columns")
        rows = item.get("rows")
        if (
            not isinstance(columns, list)
            or len(columns) != len(set(columns))
            or set(columns) != _EXPECTED_COLUMNS[table]
            or not isinstance(rows, list)
        ):
            raise FiscalSnapshotError(f"colunas ou linhas incompatíveis em {table}")
        if item.get("row_count") != len(rows):
            raise FiscalSnapshotError(f"contagem declarada inválida em {table}")
        if item.get("rows_sha256") != _sha256(rows):
            raise FiscalSnapshotError(f"hash de conteúdo inválido em {table}")
        for row in rows:
            if not isinstance(row, dict) or set(row) != set(columns):
                raise FiscalSnapshotError(f"linha incompatível em {table}")
            if row.get("owner_id") != owner_id:
                raise FiscalSnapshotError(f"linha de outro proprietário em {table}")
        manifest_tables[table] = {
            "columns": columns,
            "row_count": len(rows),
            "rows_sha256": item["rows_sha256"],
        }

    source_kind = snapshot.get("source_kind")
    if source_kind not in {"shared", "tenant_shard"}:
        raise FiscalSnapshotError("source_kind do snapshot inválido")
    manifest = {
        "format_version": FORMAT_VERSION,
        "source_kind": source_kind,
        "owner_id": owner_id,
        "tables": manifest_tables,
    }
    if snapshot.get("snapshot_sha256") != _sha256(manifest):
        raise FiscalSnapshotError("hash global do snapshot fiscal inválido")

    # Verify pre-applied RLS schema and a non-owner runtime role before import.
    from finance.postgres_fiscal_repositories import PostgresFiscalReserve
    PostgresFiscalReserve(connection_factory).initialize_schema()

    try:
        from psycopg import sql as pg_sql
    except ImportError as exc:
        raise FiscalSnapshotError(
            "backend PostgreSQL selecionado, mas psycopg não está instalado"
        ) from exc

    connection = connection_factory()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('app.fiscal_owner_id', %s, true)",
                (owner_id,),
            )
            for table in FISCAL_TABLES:
                item = tables[table]
                columns = item["columns"]
                insert = pg_sql.SQL(
                    "INSERT INTO {} ({}) VALUES ({}) ON CONFLICT DO NOTHING"
                ).format(
                    pg_sql.Identifier(table),
                    pg_sql.SQL(", ").join(pg_sql.Identifier(column) for column in columns),
                    pg_sql.SQL(", ").join(pg_sql.Placeholder() for _ in columns),
                )
                for row in item["rows"]:
                    cursor.execute(insert, tuple(row[column] for column in columns))

            # Compare the complete owner partition, not just inserted counts.
            for table in FISCAL_TABLES:
                item = tables[table]
                columns = item["columns"]
                order_columns = _PRIMARY_KEYS[table]
                query = pg_sql.SQL(
                    "SELECT {} FROM {} WHERE owner_id = %s ORDER BY {}"
                ).format(
                    pg_sql.SQL(", ").join(pg_sql.Identifier(column) for column in columns),
                    pg_sql.Identifier(table),
                    pg_sql.SQL(", ").join(pg_sql.Identifier(column) for column in order_columns),
                )
                cursor.execute(query, (owner_id,))
                target_rows = [
                    dict(zip(columns, row, strict=True))
                    for row in cursor.fetchall()
                ]
                if len(target_rows) != item["row_count"]:
                    raise FiscalSnapshotError(
                        f"reconciliação de quantidade falhou em {table}"
                    )
                if _sha256(target_rows) != item["rows_sha256"]:
                    raise FiscalSnapshotError(
                        f"reconciliação de conteúdo falhou em {table}"
                    )

            manifest_json = _canonical_json(manifest).decode("utf-8")
            cursor.execute(
                """
                INSERT INTO fiscal_migration_import_receipts
                    (owner_id, source_snapshot_sha256, source_kind, manifest_json)
                VALUES (%s, %s, %s, %s::jsonb)
                ON CONFLICT (owner_id, source_snapshot_sha256) DO NOTHING
                """,
                (owner_id, snapshot["snapshot_sha256"], source_kind, manifest_json),
            )
            cursor.execute(
                """
                SELECT source_kind, manifest_json
                FROM fiscal_migration_import_receipts
                WHERE owner_id = %s AND source_snapshot_sha256 = %s
                """,
                (owner_id, snapshot["snapshot_sha256"]),
            )
            receipt = cursor.fetchone()
            if receipt is None or receipt[0] != source_kind:
                raise FiscalSnapshotError("recibo persistido de importação fiscal incompatível")
            persisted_manifest = receipt[1]
            if isinstance(persisted_manifest, str):
                persisted_manifest = json.loads(persisted_manifest)
            if _canonical_json(persisted_manifest) != _canonical_json(manifest):
                raise FiscalSnapshotError("manifesto do recibo fiscal diverge do snapshot")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    return {
        "status": "IMPORTED_AND_RECONCILED",
        "owner_id": owner_id,
        "snapshot_sha256": snapshot["snapshot_sha256"],
        "tables": {
            table: {"row_count": tables[table]["row_count"],
                    "rows_sha256": tables[table]["rows_sha256"]}
            for table in FISCAL_TABLES
        },
        "idempotent": True,
    }

def export_fiscal_sources(
    shared_database_path: str | Path,
    tenant_root: str | Path,
) -> dict[str, Any]:
    """Create one owner manifest spanning the shared fiscal DB and all tenant shards."""
    shared = export_fiscal_database(shared_database_path, source_kind="shared")
    shards = export_tenant_fiscal_shards(tenant_root)
    snapshots = [shared, *shards]
    owners = [snapshot["owner_id"] for snapshot in snapshots]
    if len(owners) != len(set(owners)):
        raise FiscalSnapshotError(
            "o mesmo proprietário fiscal aparece no banco compartilhado e em partição tenant"
        )
    manifest = {
        "format_version": FORMAT_VERSION,
        "source_count": len(snapshots),
        "owners": [
            {
                "owner_id": snapshot["owner_id"],
                "source_kind": snapshot["source_kind"],
                "snapshot_sha256": snapshot["snapshot_sha256"],
            }
            for snapshot in sorted(snapshots, key=lambda item: item["owner_id"])
        ],
    }
    return {
        **manifest,
        "snapshots": snapshots,
        "manifest_sha256": _sha256(manifest),
    }

def import_fiscal_sources(
    source_manifest: dict[str, Any],
    *,
    connection_factory: Any,
) -> dict[str, Any]:
    """Import a complete cross-database manifest owner by owner.

    Each owner snapshot is atomic and has a durable idempotency receipt. If a
    later owner fails, earlier receipts remain committed; rerunning the same
    manifest safely resumes because completed owners reconcile idempotently.
    """
    if not isinstance(source_manifest, dict):
        raise FiscalSnapshotError("manifesto fiscal global inválido")
    snapshots = source_manifest.get("snapshots")
    owners = source_manifest.get("owners")
    if (
        source_manifest.get("format_version") != FORMAT_VERSION
        or not isinstance(snapshots, list)
        or not snapshots
        or source_manifest.get("source_count") != len(snapshots)
        or not isinstance(owners, list)
    ):
        raise FiscalSnapshotError("manifesto fiscal global incompleto")
    if any(not isinstance(snapshot, dict) for snapshot in snapshots):
        raise FiscalSnapshotError("snapshot inválido no manifesto fiscal global")
    expected_owners = [
        {
            "owner_id": snapshot.get("owner_id"),
            "source_kind": snapshot.get("source_kind"),
            "snapshot_sha256": snapshot.get("snapshot_sha256"),
        }
        for snapshot in sorted(snapshots, key=lambda item: item.get("owner_id", ""))
    ]
    if owners != expected_owners:
        raise FiscalSnapshotError("lista de proprietários diverge dos snapshots")
    owner_ids = [item["owner_id"] for item in owners]
    if len(owner_ids) != len(set(owner_ids)):
        raise FiscalSnapshotError("proprietário duplicado no manifesto fiscal global")
    manifest = {
        "format_version": FORMAT_VERSION,
        "source_count": len(snapshots),
        "owners": owners,
    }
    if source_manifest.get("manifest_sha256") != _sha256(manifest):
        raise FiscalSnapshotError("hash do manifesto fiscal global inválido")

    receipts = [
        import_fiscal_snapshot(snapshot, connection_factory=connection_factory)
        for snapshot in sorted(snapshots, key=lambda item: item["owner_id"])
    ]
    return {
        "status": "ALL_OWNERS_IMPORTED_AND_RECONCILED",
        "manifest_sha256": source_manifest["manifest_sha256"],
        "owner_count": len(receipts),
        "receipts": receipts,
        "resumable": True,
    }
