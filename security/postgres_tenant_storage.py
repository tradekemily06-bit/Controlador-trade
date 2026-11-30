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
        from security.postgres_schema_migrations import (
            PostgresMigration,
            apply_postgres_migrations,
        )

        apply_postgres_migrations(
            self._connection_factory,
            (
                PostgresMigration(
                    version=1,
                    name="tenant_state_jsonb",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_state (
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            key TEXT NOT NULL,
                            value_json JSONB NOT NULL,
                            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            PRIMARY KEY (tenant_id, subject_id, key)
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_tenant_state_updated
                        ON controlador_tenant_state (tenant_id, subject_id, updated_at)
                        """,
                    ),
                ),
                PostgresMigration(
                    version=2,
                    name="tenant_notification_outbox",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_notification_outbox (
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            notification_id TEXT NOT NULL,
                            payload_json JSONB NOT NULL,
                            status TEXT NOT NULL CHECK (status IN
                                ('PENDING', 'IN_FLIGHT', 'DELIVERED', 'DEAD')),
                            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                            available_at DOUBLE PRECISION NOT NULL,
                            lease_until DOUBLE PRECISION,
                            lease_token TEXT,
                            created_at DOUBLE PRECISION NOT NULL,
                            delivered_at DOUBLE PRECISION,
                            last_error TEXT,
                            PRIMARY KEY (tenant_id, subject_id, notification_id)
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_tenant_notification_due
                        ON controlador_tenant_notification_outbox
                            (status, available_at, lease_until, created_at)
                        """,
                    ),
                ),
                PostgresMigration(
                    version=3,
                    name="tenant_oauth_one_time_state",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_oauth_states (
                            state_hash TEXT PRIMARY KEY CHECK (length(state_hash) = 64),
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            connection_id TEXT NOT NULL,
                            provider_id TEXT NOT NULL,
                            expires_at TIMESTAMPTZ NOT NULL,
                            consumed_at TIMESTAMPTZ
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_tenant_oauth_state_scope
                        ON controlador_tenant_oauth_states
                            (tenant_id, subject_id, connection_id, expires_at)
                        """,
                    ),
                ),
                PostgresMigration(
                    version=4,
                    name="tenant_encrypted_oauth_tokens",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_oauth_tokens (
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            connection_id TEXT NOT NULL,
                            provider_id TEXT NOT NULL,
                            key_id TEXT NOT NULL,
                            ciphertext_b64 TEXT NOT NULL,
                            expires_at TIMESTAMPTZ,
                            scopes_json TEXT NOT NULL,
                            updated_at TIMESTAMPTZ NOT NULL,
                            revoked_at TIMESTAMPTZ,
                            PRIMARY KEY (tenant_id, subject_id, connection_id)
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_tenant_oauth_tokens_refresh
                        ON controlador_tenant_oauth_tokens
                            (provider_id, revoked_at, tenant_id, subject_id, expires_at)
                        """,
                    ),
                ),
                PostgresMigration(
                    version=5,
                    name="tenant_mt5_relay_token_hashes",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_mt5_relay_tokens (
                            token_hash TEXT PRIMARY KEY CHECK (length(token_hash) = 64),
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            connection_id TEXT NOT NULL,
                            source_id TEXT NOT NULL,
                            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            revoked BOOLEAN NOT NULL DEFAULT FALSE
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_tenant_mt5_relay_scope
                        ON controlador_tenant_mt5_relay_tokens
                            (tenant_id, subject_id, connection_id, revoked)
                        """,
                    ),
                ),
                PostgresMigration(
                    version=6,
                    name="tenant_tradingview_webhook_secret_hashes",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_tradingview_webhook_secrets (
                            secret_hash TEXT PRIMARY KEY CHECK (length(secret_hash) = 64),
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            connection_id TEXT NOT NULL,
                            revoked BOOLEAN NOT NULL DEFAULT FALSE
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_tenant_tradingview_webhook_scope
                        ON controlador_tenant_tradingview_webhook_secrets
                            (tenant_id, subject_id, connection_id, revoked)
                        """,
                    ),
                ),
                PostgresMigration(
                    version=7,
                    name="tenant_tradingview_alert_events",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_tradingview_alert_events (
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            connection_id TEXT NOT NULL,
                            event_id TEXT NOT NULL,
                            ticker TEXT NOT NULL,
                            interval TEXT NOT NULL,
                            action TEXT NOT NULL CHECK (action IN ('BUY','SELL','WAIT','ALERT')),
                            price DOUBLE PRECISION,
                            fired_at TIMESTAMPTZ NOT NULL,
                            received_at TIMESTAMPTZ NOT NULL,
                            payload_json JSONB NOT NULL,
                            PRIMARY KEY (tenant_id, subject_id, connection_id, event_id),
                            CHECK (price IS NULL OR (price > 0 AND price < 'Infinity'::float8))
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_tenant_tv_alert_recent
                        ON controlador_tenant_tradingview_alert_events
                            (tenant_id, subject_id, connection_id, received_at DESC)
                        """,
                    ),
                ),
                PostgresMigration(
                    version=8,
                    name="tenant_signal_evidence_and_outcomes",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_signal_evidence (
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            source_id TEXT NOT NULL,
                            signal_id TEXT NOT NULL,
                            symbol TEXT NOT NULL,
                            timeframe TEXT NOT NULL,
                            direction TEXT NOT NULL CHECK (direction IN ('COMPRA','VENDA','AGUARDAR')),
                            model_version TEXT NOT NULL,
                            evidence_score DOUBLE PRECISION NOT NULL CHECK (
                                evidence_score >= 0 AND evidence_score <= 100
                                AND evidence_score < 'Infinity'::float8
                            ),
                            score_semantics TEXT NOT NULL CHECK (
                                score_semantics = 'EVIDENCE_STRENGTH_NOT_WIN_PROBABILITY'
                            ),
                            candle_close_at TIMESTAMPTZ NOT NULL,
                            observed_at TIMESTAMPTZ NOT NULL,
                            valid_until TIMESTAMPTZ NOT NULL,
                            provenance TEXT NOT NULL CHECK (provenance = 'REAL_MARKET_DATA'),
                            PRIMARY KEY (tenant_id, subject_id, signal_id),
                            CHECK (candle_close_at <= observed_at),
                            CHECK (valid_until > observed_at)
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_tenant_signal_context
                        ON controlador_tenant_signal_evidence
                            (tenant_id, subject_id, source_id, symbol, timeframe, observed_at)
                        """,
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_signal_outcomes (
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            signal_id TEXT NOT NULL,
                            outcome BOOLEAN,
                            outcome_status TEXT NOT NULL,
                            outcome_definition TEXT NOT NULL,
                            candle_open_at TIMESTAMPTZ,
                            candle_close_at TIMESTAMPTZ,
                            provenance TEXT NOT NULL CHECK (provenance = 'REAL_MARKET_DATA'),
                            net_profit_status TEXT NOT NULL,
                            PRIMARY KEY (tenant_id, subject_id, signal_id),
                            FOREIGN KEY (tenant_id, subject_id, signal_id)
                                REFERENCES controlador_tenant_signal_evidence
                                (tenant_id, subject_id, signal_id),
                            CHECK (candle_open_at IS NULL OR candle_close_at > candle_open_at)
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_tenant_signal_outcomes
                        ON controlador_tenant_signal_outcomes
                            (tenant_id, subject_id, candle_close_at)
                        """,
                        """
                        CREATE OR REPLACE FUNCTION controlador_reject_signal_audit_mutation()
                        RETURNS trigger LANGUAGE plpgsql
                        AS 'BEGIN RAISE EXCEPTION ''signal audit records are append-only''; END;'
                        """,
                        """
                        DROP TRIGGER IF EXISTS trg_controlador_signal_evidence_immutable
                        ON controlador_tenant_signal_evidence
                        """,
                        """
                        CREATE TRIGGER trg_controlador_signal_evidence_immutable
                        BEFORE UPDATE OR DELETE ON controlador_tenant_signal_evidence
                        FOR EACH ROW EXECUTE FUNCTION controlador_reject_signal_audit_mutation()
                        """,
                        """
                        DROP TRIGGER IF EXISTS trg_controlador_signal_outcomes_immutable
                        ON controlador_tenant_signal_outcomes
                        """,
                        """
                        CREATE TRIGGER trg_controlador_signal_outcomes_immutable
                        BEFORE UPDATE OR DELETE ON controlador_tenant_signal_outcomes
                        FOR EACH ROW EXECUTE FUNCTION controlador_reject_signal_audit_mutation()
                        """,
                    ),
                ),
                PostgresMigration(
                    version=9,
                    name="tenant_connection_timeframe_monitor",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_connection_timeframe_watch (
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            connection_id TEXT NOT NULL,
                            symbol TEXT NOT NULL,
                            timeframe TEXT NOT NULL,
                            enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
                            created_at DOUBLE PRECISION NOT NULL,
                            last_processed_candle TEXT,
                            last_signal TEXT,
                            last_status TEXT NOT NULL DEFAULT 'WAITING',
                            last_error TEXT,
                            PRIMARY KEY (tenant_id, subject_id, connection_id, symbol, timeframe)
                        )
                        """,
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_connection_timeframe_results (
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            connection_id TEXT NOT NULL,
                            symbol TEXT NOT NULL,
                            timeframe TEXT NOT NULL,
                            candle_at TEXT NOT NULL,
                            result_json TEXT NOT NULL,
                            recorded_at DOUBLE PRECISION NOT NULL,
                            PRIMARY KEY (tenant_id, subject_id, connection_id, symbol, timeframe, candle_at)
                        )
                        """,
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_connection_timeframe_processing_lease (
                            lease_key TEXT PRIMARY KEY,
                            owner_token TEXT NOT NULL,
                            expires_at DOUBLE PRECISION NOT NULL
                        )
                        """,
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_connection_notification_outbox (
                            event_id TEXT PRIMARY KEY,
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            connection_id TEXT NOT NULL,
                            symbol TEXT NOT NULL,
                            timeframe TEXT NOT NULL,
                            candle_at TEXT NOT NULL,
                            result_json TEXT NOT NULL,
                            created_at DOUBLE PRECISION NOT NULL,
                            attempts INTEGER NOT NULL DEFAULT 0,
                            lease_until DOUBLE PRECISION,
                            lease_token TEXT,
                            delivered_at DOUBLE PRECISION,
                            dead_at DOUBLE PRECISION,
                            last_error TEXT,
                            UNIQUE (tenant_id, subject_id, connection_id, symbol, timeframe, candle_at)
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_tenant_timeframe_active
                        ON controlador_tenant_connection_timeframe_watch
                            (tenant_id, subject_id, connection_id, enabled, symbol, timeframe)
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_tenant_timeframe_outbox_due
                        ON controlador_tenant_connection_notification_outbox
                            (created_at, event_id)
                        WHERE delivered_at IS NULL AND dead_at IS NULL
                        """,
                    ),
                ),
                PostgresMigration(
                    version=10,
                    name="generic_market_timeframe_monitor",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_market_timeframe_watch_v2 (
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            symbol TEXT NOT NULL,
                            timeframe TEXT NOT NULL,
                            enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
                            created_at DOUBLE PRECISION NOT NULL,
                            last_processed_candle TEXT,
                            last_signal TEXT,
                            last_status TEXT NOT NULL DEFAULT 'WAITING',
                            last_error TEXT,
                            PRIMARY KEY (tenant_id, subject_id, symbol, timeframe)
                        )
                        """,
                        """
                        CREATE TABLE IF NOT EXISTS controlador_market_timeframe_results_v2 (
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            symbol TEXT NOT NULL,
                            timeframe TEXT NOT NULL,
                            candle_at TEXT NOT NULL,
                            result_json TEXT NOT NULL,
                            recorded_at DOUBLE PRECISION NOT NULL,
                            PRIMARY KEY (tenant_id, subject_id, symbol, timeframe, candle_at)
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_market_timeframe_active
                        ON controlador_market_timeframe_watch_v2
                            (tenant_id, subject_id, enabled, symbol, timeframe)
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_market_timeframe_results_recent
                        ON controlador_market_timeframe_results_v2
                            (tenant_id, subject_id, recorded_at DESC)
                        """,
                    ),
                ),
                PostgresMigration(
                    version=11,
                    name="generic_market_timeframe_processing_leases",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_market_timeframe_processing_lease (
                            lease_key TEXT PRIMARY KEY,
                            owner_token TEXT NOT NULL,
                            expires_at DOUBLE PRECISION NOT NULL
                        )
                        """,
                    ),
                ),
                PostgresMigration(
                    version=12,
                    name="tenant_news_evidence_append_only",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_news_evidence (
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            evidence_id TEXT NOT NULL,
                            source_id TEXT NOT NULL,
                            fingerprint TEXT NOT NULL,
                            published_at TIMESTAMPTZ,
                            ingested_at TIMESTAMPTZ NOT NULL,
                            payload_json JSONB NOT NULL,
                            PRIMARY KEY (tenant_id, subject_id, evidence_id),
                            UNIQUE (tenant_id, subject_id, source_id, fingerprint)
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_tenant_news_evidence_time
                        ON controlador_tenant_news_evidence
                            (tenant_id, subject_id, published_at, ingested_at)
                        """,
                        """
                        CREATE OR REPLACE FUNCTION controlador_reject_news_evidence_mutation()
                        RETURNS trigger LANGUAGE plpgsql
                        AS 'BEGIN RAISE EXCEPTION ''tenant news evidence is append-only''; END;'
                        """,
                        """
                        DROP TRIGGER IF EXISTS trg_controlador_tenant_news_evidence_immutable
                        ON controlador_tenant_news_evidence
                        """,
                        """
                        CREATE TRIGGER trg_controlador_tenant_news_evidence_immutable
                        BEFORE UPDATE OR DELETE ON controlador_tenant_news_evidence
                        FOR EACH ROW EXECUTE FUNCTION controlador_reject_news_evidence_mutation()
                        """,
                    ),
                ),
                PostgresMigration(
                    version=13,
                    name="assistant_conversation_store",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_assistant_conversations (
                            id TEXT PRIMARY KEY,
                            owner TEXT NOT NULL,
                            title TEXT NOT NULL,
                            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_assistant_conversations_owner
                        ON controlador_assistant_conversations (owner, updated_at DESC)
                        """,
                        """
                        CREATE TABLE IF NOT EXISTS controlador_assistant_messages (
                            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                            conversation_id TEXT NOT NULL REFERENCES
                                controlador_assistant_conversations(id) ON DELETE CASCADE,
                            role TEXT NOT NULL CHECK (role IN ('user','assistant')),
                            content TEXT NOT NULL,
                            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_assistant_messages_conversation
                        ON controlador_assistant_messages (conversation_id, id DESC)
                        """,
                    ),
                ),
                PostgresMigration(
                    version=14,
                    name="tenant_market_snapshots_append_only",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_market_snapshots (
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            snapshot_id TEXT NOT NULL,
                            source_id TEXT NOT NULL,
                            symbol TEXT NOT NULL,
                            timeframe TEXT NOT NULL,
                            received_at TEXT NOT NULL,
                            first_candle_at TEXT NOT NULL,
                            last_candle_at TEXT NOT NULL,
                            candle_count INTEGER NOT NULL CHECK (candle_count > 0),
                            payload_json TEXT NOT NULL,
                            payload_sha256 TEXT NOT NULL,
                            recorded_at TEXT NOT NULL,
                            PRIMARY KEY (tenant_id, subject_id, snapshot_id)
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_tenant_market_snapshots_lookup
                        ON controlador_tenant_market_snapshots
                            (tenant_id, subject_id, source_id, symbol, timeframe, last_candle_at)
                        """,
                        """
                        CREATE OR REPLACE FUNCTION controlador_reject_market_snapshot_mutation()
                        RETURNS trigger LANGUAGE plpgsql
                        AS 'BEGIN RAISE EXCEPTION ''market snapshots are immutable''; END;'
                        """,
                        """
                        DROP TRIGGER IF EXISTS trg_controlador_tenant_market_snapshots_immutable
                        ON controlador_tenant_market_snapshots
                        """,
                        """
                        CREATE TRIGGER trg_controlador_tenant_market_snapshots_immutable
                        BEFORE UPDATE OR DELETE ON controlador_tenant_market_snapshots
                        FOR EACH ROW EXECUTE FUNCTION controlador_reject_market_snapshot_mutation()
                        """,
                    ),
                ),
                PostgresMigration(
                    version=15,
                    name="tenant_strategy_trial_ledger",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_strategy_experiment_locks (
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            experiment_id TEXT NOT NULL,
                            PRIMARY KEY (tenant_id, subject_id, experiment_id)
                        )
                        """,
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_strategy_trials (
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            experiment_id TEXT NOT NULL,
                            trial_id TEXT NOT NULL,
                            phase TEXT NOT NULL CHECK (phase IN ('SELECTION', 'HOLDOUT')),
                            strategy_version TEXT NOT NULL,
                            dataset_id TEXT NOT NULL,
                            dataset_fingerprint TEXT NOT NULL CHECK (dataset_fingerprint ~ '^[a-f0-9]{64}

    def get(self, context: TenantContext, key: str) -> Any | None:
        tenant_id, subject_id, normalized = self._scope(context, key)
        connection = self._connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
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
        connection = self._connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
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

    def _atomic(self, operation: Callable[[Any, Any], Any]) -> Any:
        connection = self._connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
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
        return self._atomic(op)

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
        return self._atomic(op)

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
        return self._atomic(op)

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
        return self._atomic(op)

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
        return self._atomic(op)
),
                            window_start TEXT NOT NULL,
                            window_end TEXT NOT NULL,
                            evaluated_at TEXT NOT NULL,
                            metrics_json TEXT NOT NULL,
                            record_hash TEXT NOT NULL,
                            PRIMARY KEY (tenant_id, subject_id, experiment_id, trial_id)
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_strategy_trials_experiment
                        ON controlador_tenant_strategy_trials
                            (tenant_id, subject_id, experiment_id, phase, evaluated_at)
                        """,
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_strategy_robustness_assessments (
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            experiment_id TEXT NOT NULL,
                            assessment_id TEXT NOT NULL,
                            payload_json TEXT NOT NULL,
                            record_hash TEXT NOT NULL,
                            recorded_at TEXT NOT NULL,
                            PRIMARY KEY (tenant_id, subject_id, experiment_id, assessment_id)
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_strategy_robustness_experiment
                        ON controlador_tenant_strategy_robustness_assessments
                            (tenant_id, subject_id, experiment_id, recorded_at)
                        """,
                        """
                        CREATE OR REPLACE FUNCTION controlador_reject_strategy_ledger_mutation()
                        RETURNS trigger LANGUAGE plpgsql
                        AS 'BEGIN RAISE EXCEPTION ''strategy research ledger is append-only''; END;'
                        """,
                        """
                        DROP TRIGGER IF EXISTS trg_controlador_strategy_trials_immutable
                        ON controlador_tenant_strategy_trials
                        """,
                        """
                        CREATE TRIGGER trg_controlador_strategy_trials_immutable
                        BEFORE UPDATE OR DELETE ON controlador_tenant_strategy_trials
                        FOR EACH ROW EXECUTE FUNCTION controlador_reject_strategy_ledger_mutation()
                        """,
                        """
                        DROP TRIGGER IF EXISTS trg_controlador_strategy_robustness_immutable
                        ON controlador_tenant_strategy_robustness_assessments
                        """,
                        """
                        CREATE TRIGGER trg_controlador_strategy_robustness_immutable
                        BEFORE UPDATE OR DELETE ON controlador_tenant_strategy_robustness_assessments
                        FOR EACH ROW EXECUTE FUNCTION controlador_reject_strategy_ledger_mutation()
                        """,
                    ),
                ),
                PostgresMigration(
                    version=16,
                    name="tenant_operation_learning_journal",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_operation_learning_locks (
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            PRIMARY KEY (tenant_id, subject_id)
                        )
                        """,
                        """
                        CREATE TABLE IF NOT EXISTS controlador_tenant_operation_learning (
                            journal_sequence BIGINT GENERATED ALWAYS AS IDENTITY,
                            tenant_id TEXT NOT NULL,
                            subject_id TEXT NOT NULL,
                            cycle_id TEXT NOT NULL,
                            note_id TEXT NOT NULL,
                            reconciliation_state TEXT NOT NULL,
                            learning_eligible BOOLEAN NOT NULL,
                            payload_json TEXT NOT NULL,
                            previous_hash TEXT,
                            record_hash TEXT NOT NULL,
                            recorded_at TEXT NOT NULL,
                            PRIMARY KEY (tenant_id, subject_id, cycle_id),
                            UNIQUE (tenant_id, subject_id, note_id),
                            UNIQUE (journal_sequence)
                        )
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_operation_learning_owner_time
                        ON controlador_tenant_operation_learning
                            (tenant_id, subject_id, journal_sequence)
                        """,
                        """
                        CREATE OR REPLACE FUNCTION controlador_reject_operation_learning_mutation()
                        RETURNS trigger LANGUAGE plpgsql
                        AS 'BEGIN RAISE EXCEPTION ''operation learning journal is append-only''; END;'
                        """,
                        """
                        DROP TRIGGER IF EXISTS trg_controlador_operation_learning_immutable
                        ON controlador_tenant_operation_learning
                        """,
                        """
                        CREATE TRIGGER trg_controlador_operation_learning_immutable
                        BEFORE UPDATE OR DELETE ON controlador_tenant_operation_learning
                        FOR EACH ROW EXECUTE FUNCTION controlador_reject_operation_learning_mutation()
                        """,
                    ),
                ),

            ),
        )
        self._schema_initialized = True

    def get(self, context: TenantContext, key: str) -> Any | None:
        tenant_id, subject_id, normalized = self._scope(context, key)
        connection = self._connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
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
        connection = self._connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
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

    def _atomic(self, operation: Callable[[Any, Any], Any]) -> Any:
        connection = self._connection_factory()
        cursor = None
        try:
            cursor = connection.cursor()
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
        return self._atomic(op)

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
        return self._atomic(op)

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
        return self._atomic(op)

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
        return self._atomic(op)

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
        return self._atomic(op)
