from __future__ import annotations

import json
from typing import Any, Callable

from security.tenant_context import TenantContext
from security.tenant_storage import TenantStorageBoundary, require_tenant_context


class PostgresTenantStorage(TenantStorageBoundary):
    """Tenant/subject-scoped PostgreSQL JSONB store with transactional list ops.

    The injected factory must explicitly attest that it targets the shared,
    durable production database. Authentication is deliberately external:
    callers must supply a TenantContext created by trusted identity middleware.
    """

    production_durable = True
    _MAX_KEY_LENGTH = 200

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        if not callable(connection_factory):
            raise ValueError("connection_factory must be callable")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        self._connection_factory = connection_factory
        self._schema_initialized = False

    @property
    def ready_for_production(self) -> bool:
        return self._schema_initialized and self.production_durable

    @classmethod
    def _scope(cls, context: TenantContext | None, key: str) -> tuple[str, str, str]:
        owner = require_tenant_context(context)
        if not isinstance(key, str):
            raise ValueError("key must be a string")
        normalized = key.strip()
        if not normalized or len(normalized) > cls._MAX_KEY_LENGTH:
            raise ValueError("key must contain 1 to 200 characters")
        return owner.tenant_id, owner.subject_id, normalized

    @staticmethod
    def _encode(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

    @staticmethod
    def _decode(value: Any) -> Any:
        if isinstance(value, str):
            return json.loads(value)
        return value

    def initialize_schema(self) -> None:
        # A failed re-check must never leave a previously-ready adapter marked ready.
        self._schema_initialized = False
        connection = self._connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("""
                SELECT
                    (
                        (SELECT COUNT(*) = 5
                        FROM information_schema.columns
                        WHERE table_schema = current_schema()
                          AND table_name = 'controlador_tenant_state'
                          AND (
                            (column_name = 'tenant_id' AND data_type = 'text' AND is_nullable = 'NO')
                            OR (column_name = 'subject_id' AND data_type = 'text' AND is_nullable = 'NO')
                            OR (column_name = 'key' AND data_type = 'text' AND is_nullable = 'NO')
                            OR (column_name = 'value_json' AND data_type = 'jsonb' AND is_nullable = 'NO')
                            OR (column_name = 'updated_at' AND data_type = 'timestamp with time zone' AND is_nullable = 'NO')
                          )
                    )
                    AND EXISTS (
                        SELECT 1
                        FROM pg_constraint
                        WHERE conrelid = 'controlador_tenant_state'::regclass
                          AND contype = 'p'
                          AND pg_get_constraintdef(oid) =
                              'PRIMARY KEY (tenant_id, subject_id, key)'
                    )
                    AND EXISTS (
                        SELECT 1
                        FROM pg_indexes
                        WHERE schemaname = current_schema()
                          AND tablename = 'controlador_tenant_state'
                          AND indexname = 'idx_controlador_tenant_state_updated'
                          AND indexdef LIKE '%(tenant_id, subject_id, updated_at)%'
                    )
                    AND EXISTS (
                        SELECT 1
                        FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = current_schema()
                          AND c.relname = ANY(ARRAY['controlador_tenant_state', 'controlador_tenant_state_import_receipts'])
                          AND c.relrowsecurity IS TRUE
                          AND c.relforcerowsecurity IS TRUE
                    )
                    AND EXISTS (
                        SELECT 1
                        FROM pg_policies
                        WHERE schemaname = current_schema()
                          AND tablename = 'controlador_tenant_state'
                          AND policyname = 'controlador_tenant_subject_isolation'
                          AND qual LIKE '%app.tenant_id%'
                          AND qual LIKE '%app.subject_id%'
                          AND with_check LIKE '%app.tenant_id%'
                          AND with_check LIKE '%app.subject_id%'
                    )
                    AND EXISTS (
                        SELECT 1
                        FROM information_schema.columns
                        WHERE table_schema = current_schema()
                          AND table_name = 'controlador_tenant_state_import_receipts'
                          AND (
                            (column_name = 'tenant_id' AND data_type = 'text' AND is_nullable = 'NO')
                            OR (column_name = 'subject_id' AND data_type = 'text' AND is_nullable = 'NO')
                            OR (column_name = 'snapshot_sha256' AND data_type = 'text' AND is_nullable = 'NO')
                            OR (column_name = 'manifest_json' AND data_type = 'jsonb' AND is_nullable = 'NO')
                            OR (column_name = 'imported_at' AND data_type = 'timestamp with time zone' AND is_nullable = 'NO')
                          )
                        GROUP BY table_name
                        HAVING COUNT(*) = 5
                    )
                    AND EXISTS (
                        SELECT 1
                        FROM pg_constraint
                        WHERE conrelid = 'controlador_tenant_state_import_receipts'::regclass
                          AND contype = 'p'
                          AND pg_get_constraintdef(oid) =
                              'PRIMARY KEY (tenant_id, subject_id, snapshot_sha256)'
                    )
                    AND EXISTS (
                        SELECT 1
                        FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = current_schema()
                          AND c.relname = 'controlador_tenant_state_import_receipts'
                          AND c.relrowsecurity IS TRUE
                          AND c.relforcerowsecurity IS TRUE
                    )
                    AND EXISTS (
                        SELECT 1
                        FROM pg_policies
                        WHERE schemaname = current_schema()
                          AND tablename = 'controlador_tenant_state_import_receipts'
                          AND policyname = 'controlador_tenant_subject_isolation'
                          AND qual LIKE '%app.tenant_id%'
                          AND qual LIKE '%app.subject_id%'
                          AND with_check LIKE '%app.tenant_id%'
                          AND with_check LIKE '%app.subject_id%'
                    )
                    AND EXISTS (
                        SELECT 1
                        FROM information_schema.triggers
                        WHERE trigger_schema = current_schema()
                          AND event_object_table = 'controlador_tenant_state_import_receipts'
                          AND trigger_name = 'controlador_tenant_state_receipts_immutable'
                    )
                    ) AS schema_valid,
                    EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname = current_user
                          AND rolsuper IS FALSE
                          AND rolbypassrls IS FALSE
                    )
                    AND NOT EXISTS (
                        SELECT 1
                        FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = current_schema()
                          AND c.relname = ANY(ARRAY['controlador_tenant_state', 'controlador_tenant_state_import_receipts'])
                          AND c.relowner = (SELECT oid FROM pg_roles WHERE rolname = current_user)
                    ) AS runtime_role_safe
            """)
            schema_row = cursor.fetchone()
            if not schema_row:
                raise RuntimeError("PostgreSQL tenant storage schema verification failed")
            if len(schema_row) > 1 and schema_row[1] is not True:
                raise RuntimeError(
                    "PostgreSQL tenant runtime role must not be superuser, BYPASSRLS, or table owner"
                )
            if schema_row[0] is not True:
                raise RuntimeError("PostgreSQL tenant storage schema verification failed")
            connection.commit()
            self._schema_initialized = True
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def _require_schema_initialized(self) -> None:
        if not self._schema_initialized:
            raise RuntimeError("PostgreSQL tenant storage schema is not initialized")

    @staticmethod
    def _set_context(cursor: Any, tenant_id: str, subject_id: str) -> None:
        if (
            not isinstance(tenant_id, str) or not tenant_id
            or not isinstance(subject_id, str) or not subject_id
        ):
            raise PermissionError("tenant and subject context are required")
        cursor.execute(
            "SELECT set_config('app.tenant_id', %s, true)", (tenant_id,)
        )
        cursor.execute(
            "SELECT set_config('app.subject_id', %s, true)", (subject_id,)
        )

    def get(self, context: TenantContext, key: str) -> Any | None:
        self._require_schema_initialized()
        tenant_id, subject_id, normalized = self._scope(context, key)
        connection = self._connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            self._set_context(cursor, tenant_id, subject_id)
            cursor.execute(
                "SELECT value_json FROM controlador_tenant_state "
                "WHERE tenant_id=%s AND subject_id=%s AND key=%s",
                (tenant_id, subject_id, normalized),
            )
            row = cursor.fetchone()
            return None if row is None else self._decode(row[0])
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def put(self, context: TenantContext, key: str, value: Any) -> None:
        tenant_id, subject_id, normalized = self._scope(context, key)
        encoded = self._encode(value)
        self._execute_write("""
            INSERT INTO controlador_tenant_state (tenant_id, subject_id, key, value_json)
            VALUES (%s, %s, %s, %s::jsonb)
            ON CONFLICT (tenant_id, subject_id, key) DO UPDATE SET
                value_json=EXCLUDED.value_json, updated_at=CURRENT_TIMESTAMP
        """, (tenant_id, subject_id, normalized, encoded))

    def delete(self, context: TenantContext, key: str) -> None:
        tenant_id, subject_id, normalized = self._scope(context, key)
        self._execute_write(
            "DELETE FROM controlador_tenant_state WHERE tenant_id=%s AND subject_id=%s AND key=%s",
            (tenant_id, subject_id, normalized),
        )

    def _execute_write(self, sql: str, params: tuple[Any, ...]) -> None:
        self._require_schema_initialized()
        connection = self._connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            self._set_context(cursor, params[0], params[1])
            cursor.execute(sql, params)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def _locked_list(self, connection: Any, cursor: Any, tenant_id: str,
                     subject_id: str, key: str) -> list[dict[str, Any]]:
        # Serializes even the first insert, when SELECT FOR UPDATE has no row.
        lock_name = f"{tenant_id}\x1f{subject_id}\x1f{key}"
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_name,))
        cursor.execute(
            "SELECT value_json FROM controlador_tenant_state "
            "WHERE tenant_id=%s AND subject_id=%s AND key=%s FOR UPDATE",
            (tenant_id, subject_id, key),
        )
        row = cursor.fetchone()
        current = [] if row is None else self._decode(row[0])
        if not isinstance(current, list) or any(not isinstance(item, dict) for item in current):
            raise ValueError("stored tenant list has an invalid shape")
        return current

    @staticmethod
    def _validate_limit(limit: int, maximum: int = 2000) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= maximum:
            raise ValueError(f"limit must be an integer between 1 and {maximum}")

    def _save_list(self, cursor: Any, tenant_id: str, subject_id: str,
                   key: str, items: list[dict[str, Any]]) -> None:
        cursor.execute("""
            INSERT INTO controlador_tenant_state (tenant_id, subject_id, key, value_json)
            VALUES (%s, %s, %s, %s::jsonb)
            ON CONFLICT (tenant_id, subject_id, key) DO UPDATE SET
                value_json=EXCLUDED.value_json, updated_at=CURRENT_TIMESTAMP
        """, (tenant_id, subject_id, key, self._encode(items)))

    def _atomic(
        self, operation: Callable[[Any, Any], Any], tenant_id: str, subject_id: str
    ) -> Any:
        self._require_schema_initialized()
        connection = self._connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
            self._set_context(cursor, tenant_id, subject_id)
            result = operation(connection, cursor)
            connection.commit()
            return result
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def append_unique_list_item(self, context: TenantContext, key: str,
                                item: dict[str, Any], *, unique_field: str,
                                limit: int) -> bool:
        tenant_id, subject_id, normalized = self._scope(context, key)
        if not isinstance(item, dict) or not isinstance(unique_field, str) or not unique_field.strip():
            raise ValueError("item and unique_field are required")
        self._validate_limit(limit)
        unique_value = item.get(unique_field)
        if not isinstance(unique_value, str) or not unique_value.strip():
            raise ValueError(f"{unique_field} must be a non-empty string")
        encoded = self._encode(item)
        def op(connection: Any, cursor: Any) -> bool:
            current = self._locked_list(connection, cursor, tenant_id, subject_id, normalized)
            if any(entry.get(unique_field) == unique_value for entry in current):
                return False
            current.append(json.loads(encoded))
            self._save_list(cursor, tenant_id, subject_id, normalized, current[-limit:])
            return True
        return self._atomic(op, tenant_id, subject_id)

    def put_if_absent_with_index(self, context: TenantContext, record_key: str,
                                 record_value: Any, index_key: str,
                                 index_item: dict[str, Any], *, unique_field: str,
                                 limit: int) -> bool:
        tenant_id, subject_id, record = self._scope(context, record_key)
        _, _, index = self._scope(context, index_key)
        if record == index:
            raise ValueError("record and index keys must be different")
        if not isinstance(index_item, dict) or not isinstance(unique_field, str) or not unique_field.strip():
            raise ValueError("index_item and unique_field are required")
        self._validate_limit(limit)
        unique_value = index_item.get(unique_field)
        if not isinstance(unique_value, str) or not unique_value.strip():
            raise ValueError(f"{unique_field} must be a non-empty string")
        encoded_record, encoded_item = self._encode(record_value), self._encode(index_item)
        def op(connection: Any, cursor: Any) -> bool:
            # Deterministic lock ordering prevents deadlocks between opposing operations.
            for key in sorted((record, index)):
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"{tenant_id}\x1f{subject_id}\x1f{key}",),
                )
            cursor.execute(
                "SELECT 1 FROM controlador_tenant_state WHERE tenant_id=%s AND subject_id=%s AND key=%s",
                (tenant_id, subject_id, record),
            )
            if cursor.fetchone() is not None:
                return False
            cursor.execute(
                "SELECT value_json FROM controlador_tenant_state "
                "WHERE tenant_id=%s AND subject_id=%s AND key=%s FOR UPDATE",
                (tenant_id, subject_id, index),
            )
            row = cursor.fetchone()
            current = [] if row is None else self._decode(row[0])
            if not isinstance(current, list) or any(not isinstance(entry, dict) for entry in current):
                raise ValueError("stored tenant list has an invalid shape")
            if any(entry.get(unique_field) == unique_value for entry in current):
                raise ValueError("decision index already contains an unbacked record")
            current.append(json.loads(encoded_item))
            cursor.execute("""
                INSERT INTO controlador_tenant_state (tenant_id, subject_id, key, value_json)
                VALUES (%s, %s, %s, %s::jsonb)
            """, (tenant_id, subject_id, record, encoded_record))
            self._save_list(cursor, tenant_id, subject_id, index, current[-limit:])
            return True
        return self._atomic(op, tenant_id, subject_id)

    def upsert_unique_list_item(self, context: TenantContext, key: str,
                                item: dict[str, Any], *, unique_fields: tuple[str, ...],
                                limit: int) -> dict[str, Any]:
        tenant_id, subject_id, normalized = self._scope(context, key)
        if not isinstance(item, dict) or not unique_fields:
            raise ValueError("item and unique_fields are required")
        self._validate_limit(limit)
        identity = tuple(item.get(field) for field in unique_fields)
        if any(not isinstance(value, str) or not value for value in identity):
            raise ValueError("unique fields must be non-empty strings")
        encoded = self._encode(item)
        def op(connection: Any, cursor: Any) -> dict[str, Any]:
            current = self._locked_list(connection, cursor, tenant_id, subject_id, normalized)
            match = next((entry for entry in current if all(
                entry.get(field) == value for field, value in zip(unique_fields, identity)
            )), None)
            if match is not None:
                stable_id = match.get("connection_id")
                match.update(json.loads(encoded))
                if stable_id is not None:
                    match["connection_id"] = stable_id
                result = dict(match)
            else:
                if len(current) >= limit:
                    raise ValueError("tenant list limit reached")
                current.append(json.loads(encoded))
                result = dict(current[-1])
            self._save_list(cursor, tenant_id, subject_id, normalized, current)
            return result
        return self._atomic(op, tenant_id, subject_id)

    def update_list_item(self, context: TenantContext, key: str, *,
                         match_field: str, match_value: str,
                         updates: dict[str, Any]) -> bool:
        tenant_id, subject_id, normalized = self._scope(context, key)
        if not isinstance(match_field, str) or not match_field or not isinstance(match_value, str):
            raise ValueError("match field and value are required")
        if not isinstance(updates, dict) or not updates:
            raise ValueError("updates are required")
        encoded = self._encode(updates)
        def op(connection: Any, cursor: Any) -> bool:
            current = self._locked_list(connection, cursor, tenant_id, subject_id, normalized)
            target = next((entry for entry in current if entry.get(match_field) == match_value), None)
            if target is None:
                return False
            target.update(json.loads(encoded))
            self._save_list(cursor, tenant_id, subject_id, normalized, current)
            return True
        return self._atomic(op, tenant_id, subject_id)

    def update_list_item_unique(self, context: TenantContext, key: str, *,
                                match_field: str, match_value: str,
                                updates: dict[str, Any],
                                unique_fields: tuple[str, ...]) -> bool:
        tenant_id, subject_id, normalized = self._scope(context, key)
        if not isinstance(match_field, str) or not match_field or not isinstance(match_value, str):
            raise ValueError("match field and value are required")
        if not isinstance(updates, dict) or not updates or not isinstance(unique_fields, tuple) or not unique_fields:
            raise ValueError("updates and unique_fields are required")
        identity = tuple(updates.get(field) for field in unique_fields)
        if any(not isinstance(value, str) or not value for value in identity):
            raise ValueError("unique update fields must be non-empty strings")
        encoded = self._encode(updates)
        def op(connection: Any, cursor: Any) -> bool:
            current = self._locked_list(connection, cursor, tenant_id, subject_id, normalized)
            target = next((entry for entry in current if entry.get(match_field) == match_value), None)
            if target is None:
                return False
            if any(entry is not target and all(
                entry.get(field) == value for field, value in zip(unique_fields, identity)
            ) for entry in current):
                raise ValueError("unique tenant list identity already exists")
            target.update(json.loads(encoded))
            self._save_list(cursor, tenant_id, subject_id, normalized, current)
            return True
        return self._atomic(op, tenant_id, subject_id)
