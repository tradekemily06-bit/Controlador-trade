"""PostgreSQL-backed implementations of the three fiscal repositories.

The existing repository validation and response contracts are reused. This
module supplies a small DB-API compatibility layer for the SQL already used by
those repositories, while enforcing a transaction-local owner context for
PostgreSQL RLS. It deliberately does not run migrations or switch the runtime.
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from typing import Any, Iterator, Mapping, Sequence

from finance.fiscal_reserve import FiscalReserve
from finance.fiscal_pending_queue import FiscalPendingQueue
from finance.fiscal_domestic_pending import FiscalDomesticPendingQueue


_OWNER_RE = re.compile(r"^(?:tenant|single):[0-9a-f]{64}$")
_NAMED_PARAMETER_RE = re.compile(r":([A-Za-z_][A-Za-z0-9_]*)")
def _psycopg_dict_row():
    """Load the optional PostgreSQL driver only when PostgreSQL is selected."""
    try:
        from psycopg.rows import dict_row
    except ImportError as exc:
        raise RuntimeError(
            "backend PostgreSQL selecionado, mas psycopg não está instalado"
        ) from exc
    return dict_row


_REQUIRED_TABLES = (
    "fiscal_reserve_settings",
    "fiscal_reserve_entries",
    "fiscal_reserve_pending_foreign",
    "fiscal_pending_reviews",
    "fiscal_reserve_pending_domestic",
    "fiscal_domestic_pending_reviews",
    "fiscal_migration_import_receipts",
)


class _HybridRow(dict):
    """Mapping row that also supports SQLite's positional row[index] access."""

    def __init__(self, value: Mapping[str, Any]):
        super().__init__(value)
        self._values = tuple(value.values())

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


class _Cursor:
    def __init__(self, cursor: Any):
        self._cursor = cursor

    @staticmethod
    def _row(value: Any) -> Any:
        if value is None or isinstance(value, _HybridRow):
            return value
        if isinstance(value, Mapping):
            return _HybridRow(value)
        return value

    def fetchone(self) -> Any:
        return self._row(self._cursor.fetchone())

    def fetchall(self) -> list[Any]:
        return [self._row(row) for row in self._cursor.fetchall()]

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    def __iter__(self):
        for row in self._cursor:
            yield self._row(row)

    def close(self) -> None:
        self._cursor.close()


class _PostgresCompatConnection:
    """Translate the narrow SQLite DB-API surface used by fiscal repositories."""

    def __init__(self, connection: Any):
        self.raw = connection
        self.raw.row_factory = _psycopg_dict_row()
        self.row_factory = None
        self._owner_id: str | None = None

    @staticmethod
    def _sql(statement: str, parameters: Any) -> str:
        if isinstance(parameters, Mapping):
            return _NAMED_PARAMETER_RE.sub(r"%(\1)s", statement)
        return statement.replace("?", "%s")

    @staticmethod
    def _owner_from(parameters: Any) -> str | None:
        values = parameters.values() if isinstance(parameters, Mapping) else (
            parameters if isinstance(parameters, Sequence) and not isinstance(parameters, (str, bytes)) else ()
        )
        matches = [value for value in values if isinstance(value, str) and _OWNER_RE.fullmatch(value)]
        if len(set(matches)) > 1:
            raise RuntimeError("uma transação fiscal não pode misturar proprietários")
        return matches[0] if matches else None

    def _set_owner(self, parameters: Any) -> None:
        owner = self._owner_from(parameters)
        if owner is None:
            return
        if self._owner_id is not None and self._owner_id != owner:
            raise RuntimeError("troca de proprietário dentro da mesma transação foi bloqueada")
        if self._owner_id is None:
            self.raw.execute(
                "SELECT set_config('app.fiscal_owner_id', %s, true)",
                (owner,),
            ).fetchone()
            self._owner_id = owner

    def execute(self, statement: str, parameters: Any = ()) -> _Cursor:
        normalized = statement.strip().upper()
        # These are connection-local SQLite pragmas; PostgreSQL schema/constraints
        # are verified separately and RLS is enforced by the migration.
        if normalized.startswith("PRAGMA "):
            return _Cursor(_EmptyCursor())
        if normalized == "BEGIN IMMEDIATE":
            # Serialize ledger idempotency checks. The unique index remains the
            # final guard. This conservative lock can be narrowed after profiling.
            cursor = self.raw.execute("SELECT pg_advisory_xact_lock(731946205)")
            cursor.fetchone()
            cursor.close()
            return _Cursor(_EmptyCursor())
        self._set_owner(parameters)
        return _Cursor(self.raw.execute(self._sql(statement, parameters), parameters))

    def executemany(self, statement: str, parameters: Sequence[Any]) -> _Cursor:
        for item in parameters:
            self._set_owner(item)
        cursor = self.raw.cursor()
        cursor.executemany(self._sql(statement, parameters[0] if parameters else ()), parameters)
        return _Cursor(cursor)

    def commit(self) -> None:
        self.raw.commit()
        self._owner_id = None

    def rollback(self) -> None:
        self.raw.rollback()
        self._owner_id = None

    def close(self) -> None:
        self.raw.close()


class _EmptyCursor:
    rowcount = -1

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def __iter__(self):
        return iter(())

    def close(self):
        return None


class _PostgresFiscalRepositoryMixin:
    def _configure_postgres(self, connection_factory: Any) -> None:
        if not callable(connection_factory):
            raise ValueError("connection_factory deve ser callable")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("atestado de banco PostgreSQL compartilhado obrigatório")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("atestado de persistência durável obrigatório")
        self._connection_factory = connection_factory
        self._schema_initialized = False

    @contextmanager
    def _connect(self) -> Iterator[_PostgresCompatConnection]:
        connection = _PostgresCompatConnection(self._connection_factory())
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize_schema(self) -> None:
        """Verify a pre-applied schema; application runtime never creates DDL."""
        self._schema_initialized = False
        connection = self._connection_factory()
        try:
            connection.row_factory = _psycopg_dict_row()
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT table_name
                    FROM information_schema.tables
                    WHERE table_schema = current_schema()
                      AND table_name = ANY(%s)
                    """,
                    (list(_REQUIRED_TABLES),),
                )
                found = {row["table_name"] for row in cursor.fetchall()}
                if found != set(_REQUIRED_TABLES):
                    raise RuntimeError("schema PostgreSQL fiscal incompleto")
                expected_columns = {
                    "fiscal_reserve_settings": {
                        "owner_id", "category", "rate", "rate_source",
                    },
                    "fiscal_reserve_entries": {
                        "entry_id", "owner_id", "category", "entry_type",
                        "realized_result_brl", "reserve_rate", "reserve_amount_brl",
                        "reference", "occurred_on", "created_at", "notes",
                    },
                    "fiscal_reserve_pending_foreign": {
                        "pending_id", "owner_id", "reference", "original_amount",
                        "original_currency", "instrument", "jurisdiction", "occurred_on",
                        "fx_rate", "fx_date", "fx_source", "notes", "status",
                        "original_result", "record_kind", "tax_residency_at_event",
                        "income_nature", "event_type", "fx_conversion_method",
                        "institution", "custody_location", "contract_type",
                        "acquisition_cost", "transaction_fees", "foreign_tax_paid",
                        "created_at",
                    },
                    "fiscal_pending_reviews": {
                        "review_id", "owner_id", "pending_id", "candidate_classification",
                        "confirmed_jurisdiction", "reviewer_name", "reviewer_role",
                        "professional_registration", "evidence_reference", "reviewed_on",
                        "review_notes", "created_at",
                    },
                    "fiscal_reserve_pending_domestic": {
                        "pending_id", "owner_id", "reference", "category_candidate",
                        "instrument", "market_scope", "occurred_on", "realized_result_brl",
                        "notes", "status", "created_at",
                    },
                    "fiscal_domestic_pending_reviews": {
                        "review_id", "owner_id", "pending_id", "candidate_classification",
                        "confirmed_jurisdiction", "reviewer_name", "reviewer_role",
                        "professional_registration", "evidence_reference", "reviewed_on",
                        "review_notes", "created_at",
                    },
                    "fiscal_migration_import_receipts": {
                        "owner_id", "source_snapshot_sha256", "source_kind",
                        "manifest_json", "imported_at",
                    },
                }
                cursor.execute(
                    """
                    SELECT table_name, column_name
                    FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = ANY(%s)
                    """,
                    (list(_REQUIRED_TABLES),),
                )
                actual_columns: dict[str, set[str]] = {}
                for row in cursor.fetchall():
                    actual_columns.setdefault(row["table_name"], set()).add(row["column_name"])
                if any(actual_columns.get(table, set()) != columns
                       for table, columns in expected_columns.items()):
                    raise RuntimeError("colunas do schema PostgreSQL fiscal incompatíveis")
                cursor.execute(
                    """
                    SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = current_schema()
                      AND c.relname = ANY(%s)
                    """,
                    (list(_REQUIRED_TABLES),),
                )
                security = {row["relname"]: (row["relrowsecurity"], row["relforcerowsecurity"])
                            for row in cursor.fetchall()}
                if set(security) != set(_REQUIRED_TABLES) or any(
                    flags != (True, True) for flags in security.values()
                ):
                    raise RuntimeError("RLS e FORCE RLS são obrigatórios em todas as tabelas fiscais")
                cursor.execute(
                    """
                    SELECT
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
                              AND c.relname = ANY(%s)
                              AND c.relowner = (
                                  SELECT oid FROM pg_roles WHERE rolname = current_user
                              )
                        ) AS runtime_role_safe
                    """,
                    (list(_REQUIRED_TABLES),),
                )
                role_row = cursor.fetchone()
                if not role_row or role_row["runtime_role_safe"] is not True:
                    raise RuntimeError("runtime PostgreSQL não pode ser superuser, BYPASSRLS ou proprietário das tabelas fiscais")
                cursor.execute(
                    """
                    SELECT tablename, policyname
                    FROM pg_policies
                    WHERE schemaname = current_schema()
                      AND tablename = ANY(%s)
                    """,
                    (list(_REQUIRED_TABLES),),
                )
                policies = {(row["tablename"], row["policyname"]) for row in cursor.fetchall()}
                if any((table, "fiscal_owner_isolation") not in policies for table in _REQUIRED_TABLES):
                    raise RuntimeError("política fiscal de isolamento por proprietário ausente")
                cursor.execute(
                    """
                    SELECT event_object_table, trigger_name
                    FROM information_schema.triggers
                    WHERE trigger_schema = current_schema()
                      AND trigger_name IN (
                        'fiscal_pending_reviews_immutable',
                        'fiscal_domestic_pending_reviews_immutable',
                        'fiscal_migration_receipts_immutable'
                      )
                    """
                )
                triggers = {(row["event_object_table"], row["trigger_name"]) for row in cursor.fetchall()}
                if not {
                    ("fiscal_pending_reviews", "fiscal_pending_reviews_immutable"),
                    ("fiscal_domestic_pending_reviews", "fiscal_domestic_pending_reviews_immutable"),
                    ("fiscal_migration_import_receipts", "fiscal_migration_receipts_immutable"),
                }.issubset(triggers):
                    raise RuntimeError("triggers de histórico fiscal imutável ausentes")
            connection.commit()
            self._schema_initialized = True
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _require_schema(self) -> None:
        if not self._schema_initialized:
            raise RuntimeError("schema PostgreSQL fiscal não foi verificado")


class PostgresFiscalReserve(_PostgresFiscalRepositoryMixin, FiscalReserve):
    def __init__(self, connection_factory: Any):
        self._configure_postgres(connection_factory)

    def _connect(self):
        self._require_schema()
        return super()._connect()


class PostgresFiscalPendingQueue(_PostgresFiscalRepositoryMixin, FiscalPendingQueue):
    def __init__(self, connection_factory: Any):
        self._configure_postgres(connection_factory)

    def _connect(self):
        self._require_schema()
        return super()._connect()


class PostgresFiscalDomesticPendingQueue(
    _PostgresFiscalRepositoryMixin, FiscalDomesticPendingQueue
):
    def __init__(self, connection_factory: Any):
        self._configure_postgres(connection_factory)

    def _connect(self):
        self._require_schema()
        return super()._connect()
