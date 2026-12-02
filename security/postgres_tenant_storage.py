from __future__ import annotations

import json
from typing import Any, Callable

from security.tenant_context import TenantContext
from security.tenant_storage import TenantStorageBoundary, require_tenant_context


def _unclassified_schema_tables(
    discovered_tables: set[str],
    classifications: dict[str, str],
) -> list[str]:
    """Return every discovered table without an explicit non-empty classification."""
    return sorted(
        name for name in discovered_tables
        if not isinstance(classifications.get(name), str)
        or not classifications[name].strip()
    )


class PostgresTenantStorage(TenantStorageBoundary):
    """Tenant/subject-scoped PostgreSQL JSONB store with transactional list ops.

    The injected factory must explicitly attest that it targets a shared
    PostgreSQL database. Production durability is tracked separately and remains
    false unless the deployment proves backup/restore readiness. Authentication
    is external: callers supply a TenantContext from trusted identity middleware.
    """
    _MAX_KEY_LENGTH = 200

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        schema_connection_factory: Callable[[], Any] | None = None,
    ) -> None:
        if not callable(connection_factory):
            raise ValueError("connection_factory must be callable")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if schema_connection_factory is not None and not callable(schema_connection_factory):
            raise ValueError("schema_connection_factory must be callable")
        self._connection_factory = connection_factory
        self._schema_connection_factory = schema_connection_factory or connection_factory
        self.shared_database = True
        self.production_durable = (
            getattr(connection_factory, "production_durable", False) is True
        )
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
        if getattr(self._schema_connection_factory, "schema_migrations_allowed", False) is not True:
            # Runtime/request identities verify a pre-migrated schema only.
            # Use the unwrapped restricted application connection for catalog
            # checks; the request-scoped factory requires a tenant assertion
            # and must never be called during process startup.
            self.verify_schema(connection_factory=self._schema_connection_factory)
            return

        from security.postgres_schema_migrations import (
            PostgresMigration,
            apply_postgres_migrations,
        )

        from security.postgres_tenant_ledger_migrations import tenant_ledger_migrations
        from security.postgres_tenant_fiscal_migrations import tenant_fiscal_migrations
        from security.postgres_tenant_membership_migrations import tenant_membership_migrations
        from security.postgres_tenant_rls_migrations import postgres_tenant_rls_migrations

        apply_postgres_migrations(
            self._schema_connection_factory,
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
                *tenant_ledger_migrations(),
                *tenant_fiscal_migrations(),
                *tenant_membership_migrations(),
                *postgres_tenant_rls_migrations(),
                PostgresMigration(
                    version=22,
                    name="assistant_conversations_verified_tenant_subject_scope",
                    statements=(
                        """
                        ALTER TABLE controlador_assistant_conversations
                        ADD COLUMN IF NOT EXISTS tenant_id TEXT
                        """,
                        """
                        ALTER TABLE controlador_assistant_conversations
                        ADD COLUMN IF NOT EXISTS subject_id TEXT
                        """,
                        """
                        ALTER TABLE controlador_assistant_messages
                        ADD COLUMN IF NOT EXISTS tenant_id TEXT
                        """,
                        """
                        ALTER TABLE controlador_assistant_messages
                        ADD COLUMN IF NOT EXISTS subject_id TEXT
                        """,
                        """
                        DO $$
                        BEGIN
                            IF NOT EXISTS (
                                SELECT 1 FROM pg_constraint
                                WHERE conname='assistant_conversations_require_verified_owner'
                                  AND conrelid='controlador_assistant_conversations'::regclass
                            ) THEN
                                ALTER TABLE controlador_assistant_conversations
                                ADD CONSTRAINT assistant_conversations_require_verified_owner
                                CHECK (tenant_id IS NOT NULL AND subject_id IS NOT NULL) NOT VALID;
                            END IF;
                            IF NOT EXISTS (
                                SELECT 1 FROM pg_constraint
                                WHERE conname='assistant_messages_require_verified_owner'
                                  AND conrelid='controlador_assistant_messages'::regclass
                            ) THEN
                                ALTER TABLE controlador_assistant_messages
                                ADD CONSTRAINT assistant_messages_require_verified_owner
                                CHECK (tenant_id IS NOT NULL AND subject_id IS NOT NULL) NOT VALID;
                            END IF;
                        END
                        $$
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_assistant_conversations_tenant_subject
                        ON controlador_assistant_conversations (tenant_id, subject_id, updated_at DESC)
                        """,
                        """
                        CREATE INDEX IF NOT EXISTS idx_controlador_assistant_messages_tenant_subject
                        ON controlador_assistant_messages (tenant_id, subject_id, conversation_id, id DESC)
                        """,
                    ),
                ),
                PostgresMigration(
                    version=23,
                    name="economic_calendar_ingester_insert_privilege",
                    statements=(
                        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
                    ),
                ),
                PostgresMigration(
                    version=24,
                    name="notification_outbox_provider_acceptance_semantics",
                    statements=(
                        """
                        ALTER TABLE controlador_tenant_notification_outbox
                        RENAME COLUMN delivered_at TO provider_accepted_at
                        """,
                        """
                        ALTER TABLE controlador_tenant_notification_outbox
                        DROP CONSTRAINT IF EXISTS controlador_tenant_notification_outbox_status_check
                        """,
                        """
                        UPDATE controlador_tenant_notification_outbox
                        SET status='PROVIDER_ACCEPTED'
                        WHERE status='DELIVERED'
                        """,
                        """
                        ALTER TABLE controlador_tenant_notification_outbox
                        ADD CONSTRAINT controlador_tenant_notification_outbox_status_check
                        CHECK (status IN ('PENDING', 'IN_FLIGHT', 'PROVIDER_ACCEPTED', 'DEAD'))
                        """,
                    ),
                ),
                PostgresMigration(
                    version=25,
                    name="single_use_backup_restore_attestation_registry",
                    statements=(
                        """
                        CREATE TABLE IF NOT EXISTS controlador_backup_restore_attestation_uses (
                            attestation_id TEXT PRIMARY KEY
                                CHECK (length(attestation_id) BETWEEN 1 AND 200),
                            payload_sha256 TEXT NOT NULL
                                CHECK (length(payload_sha256) = 64),
                            signer_key_id TEXT NOT NULL
                                CHECK (length(signer_key_id) BETWEEN 1 AND 64),
                            issued_at TIMESTAMPTZ NOT NULL,
                            expires_at TIMESTAMPTZ NOT NULL,
                            consumed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            CHECK (expires_at > issued_at)
                        )
                        """,
                        "REVOKE ALL ON controlador_backup_restore_attestation_uses FROM PUBLIC",
                        "GRANT INSERT ON controlador_backup_restore_attestation_uses TO controlador_app",
                        "GRANT INSERT ON controlador_backup_restore_attestation_uses TO controlador_calendar_ingester",
                    ),
                ),
            ),
        )
        self._schema_initialized = True

    def verify_schema(
        self,
        *,
        connection_factory: Callable[[], Any] | None = None,
        expected_role: str = "controlador_app",
    ) -> dict[str, Any]:
        """Read-only readiness check for a pre-migrated, RLS-protected database.

        Runtime logins must never run DDL migrations. A separate schema owner
        applies migrations; request/identity logins only verify the resulting
        catalog state here.
        """
        if expected_role not in {"controlador_app", "controlador_identity_reader"}:
            raise ValueError("expected_role must be a designated restricted runtime role")
        factory = connection_factory or self._connection_factory
        if not callable(factory):
            raise TypeError("schema verification connection factory is required")
        expected_tables = {
            "controlador_tenant_state",
            "controlador_tenant_notification_outbox",
            "controlador_tenant_oauth_states",
            "controlador_tenant_oauth_tokens",
            "controlador_tenant_mt5_relay_tokens",
            "controlador_tenant_tradingview_webhook_secrets",
            "controlador_tenant_tradingview_alert_events",
            "controlador_tenant_signal_evidence",
            "controlador_tenant_signal_outcomes",
            "controlador_tenant_connection_timeframe_watch",
            "controlador_tenant_connection_timeframe_results",
            "controlador_tenant_connection_timeframe_processing_lease",
            "controlador_tenant_connection_notification_outbox",
            "controlador_market_timeframe_watch_v2",
            "controlador_market_timeframe_results_v2",
            "controlador_market_timeframe_processing_lease",
            "controlador_tenant_news_evidence",
            "controlador_assistant_conversations",
            "controlador_assistant_messages",
            "controlador_tenant_market_snapshots",
            "controlador_tenant_strategy_experiment_locks",
            "controlador_tenant_strategy_trials",
            "controlador_tenant_strategy_robustness_assessments",
            "controlador_tenant_operation_learning_locks",
            "controlador_tenant_operation_learning",
            "controlador_economic_calendar_observations",
            "controlador_fiscal_reserve_settings",
            "controlador_fiscal_reserve_entries",
            "controlador_fiscal_reserve_pending_foreign",
            "controlador_fiscal_pending_reviews",
            "controlador_fiscal_reserve_pending_domestic",
            "controlador_fiscal_domestic_pending_reviews",
            "controlador_tenant_directory",
            "controlador_tenant_memberships",
            "controlador_tenant_membership_audit",
        }
        table_classification = {
            name: "tenant_subject"
            for name in expected_tables
        }
        for name in {
            "controlador_assistant_conversations",
            "controlador_assistant_messages",
            "controlador_fiscal_reserve_settings",
            "controlador_fiscal_reserve_entries",
            "controlador_fiscal_reserve_pending_foreign",
            "controlador_fiscal_pending_reviews",
            "controlador_fiscal_reserve_pending_domestic",
            "controlador_fiscal_domestic_pending_reviews",
        }:
            table_classification[name] = "owner_bound"
        for name in {
            "controlador_tenant_directory",
            "controlador_tenant_memberships",
            "controlador_tenant_membership_audit",
        }:
            table_classification[name] = "identity_control"
        table_classification["controlador_economic_calendar_observations"] = "shared_read_only"
        # Migration history is the only explicitly allowed infrastructure table
        # in this schema. Any other newly-created table must be classified before
        # runtime readiness can pass.
        table_classification["controlador_schema_migrations"] = "infrastructure"
        table_classification["controlador_backup_restore_attestation_uses"] = "infrastructure"

        connection = factory()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                SELECT c.relname
                FROM pg_class AS c
                JOIN pg_namespace AS n ON n.oid=c.relnamespace
                WHERE n.nspname=current_schema()
                  AND c.relkind IN ('r', 'p')
                  AND NOT c.relispartition
                ORDER BY c.relname
                """
            )
            discovered_tables = {str(row[0]) for row in cursor.fetchall()}
            unclassified_tables = _unclassified_schema_tables(
                discovered_tables, table_classification
            )
            cursor.execute(
                """
                SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, r.rolname
                FROM pg_class AS c
                JOIN pg_namespace AS n ON n.oid=c.relnamespace
                JOIN pg_roles AS r ON r.oid=c.relowner
                WHERE n.nspname=current_schema() AND c.relname = ANY(%s)
                """,
                (sorted(expected_tables),),
            )
            rows = cursor.fetchall()
            catalog = {
                str(row[0]): (bool(row[1]), bool(row[2]), str(row[3]))
                for row in rows
            }
            missing = sorted(expected_tables - set(catalog))
            cursor.execute(
                """
                SELECT relation.relname, attribute.attname
                FROM pg_catalog.pg_attribute AS attribute
                JOIN pg_catalog.pg_class AS relation
                  ON relation.oid = attribute.attrelid
                JOIN pg_catalog.pg_namespace AS namespace
                  ON namespace.oid = relation.relnamespace
                WHERE namespace.nspname = current_schema()
                  AND relation.relname = ANY(%s)
                  AND attribute.attname IN ('tenant_id','subject_id')
                  AND attribute.attnum > 0
                  AND NOT attribute.attisdropped
                """,
                (["controlador_assistant_conversations", "controlador_assistant_messages"],),
            )
            assistant_columns = {(str(row[0]), str(row[1])) for row in cursor.fetchall()}
            required_assistant_columns = {
                ("controlador_assistant_conversations", "tenant_id"),
                ("controlador_assistant_conversations", "subject_id"),
                ("controlador_assistant_messages", "tenant_id"),
                ("controlador_assistant_messages", "subject_id"),
            }
            missing_assistant_columns = sorted(required_assistant_columns - assistant_columns)
            unsafe = sorted(
                name for name, flags in catalog.items()
                if flags[:2] != (True, True) or flags[2] == "controlador_app"
            )
            cursor.execute(
                """
                SELECT
                    to_regprocedure('security.current_tenant_id()') IS NOT NULL,
                    to_regprocedure('security.current_subject_id()') IS NOT NULL,
                    to_regprocedure('security.current_tenant_claims()') IS NOT NULL,
                    to_regprocedure(format('%I.is_active_membership(text,text,text)', current_schema())) IS NOT NULL,
                    to_regprocedure(format('%I.controlador_claim_tenant_connection_timeframe_work(integer)', current_schema())) IS NOT NULL,
                    to_regprocedure(format('%I.controlador_claim_market_timeframe_work(integer)', current_schema())) IS NOT NULL,
                    to_regprocedure(format('%I.controlador_claim_tenant_notification_owners(integer)', current_schema())) IS NOT NULL
                """
            )
            functions = tuple(cursor.fetchone())
            cursor.execute(
                """
                SELECT tablename, policyname, qual, with_check
                FROM pg_policies WHERE schemaname=current_schema()
                """
            )
            policy_rows = cursor.fetchall()
            policies: dict[str, list[tuple[str, str, str]]] = {}
            for table_name, policy_name, qual, with_check in policy_rows:
                policies.setdefault(str(table_name), []).append(
                    (str(policy_name), str(qual or ""), str(with_check or ""))
                )
            direct_tables = expected_tables - {
                "controlador_assistant_conversations",
                "controlador_assistant_messages",
                "controlador_fiscal_reserve_settings",
                "controlador_fiscal_reserve_entries",
                "controlador_fiscal_reserve_pending_foreign",
                "controlador_fiscal_pending_reviews",
                "controlador_fiscal_reserve_pending_domestic",
                "controlador_fiscal_domestic_pending_reviews",
                "controlador_tenant_directory",
                "controlador_tenant_memberships",
                "controlador_tenant_membership_audit",
                "controlador_economic_calendar_observations",
            }
            policy_errors = []
            for table_name in direct_tables:
                matching = policies.get(table_name, [])
                if not any(
                    name == "tenant_subject_isolation"
                    and "current_tenant_id" in qual
                    and "current_subject_id" in qual
                    and "current_tenant_id" in check
                    and "current_subject_id" in check
                    for name, qual, check in matching
                ):
                    policy_errors.append(table_name)
            if not any(
                name == "assistant_owner_isolation" and "assistant_owner_is_current" in qual
                for name, qual, _ in policies.get("controlador_assistant_conversations", [])
            ):
                policy_errors.append("controlador_assistant_conversations")
            if not any(
                name == "assistant_message_owner_isolation" and "assistant_owner_is_current" in qual
                for name, qual, _ in policies.get("controlador_assistant_messages", [])
            ):
                policy_errors.append("controlador_assistant_messages")
            fiscal_tables = {
                "controlador_fiscal_reserve_settings",
                "controlador_fiscal_reserve_entries",
                "controlador_fiscal_reserve_pending_foreign",
                "controlador_fiscal_pending_reviews",
                "controlador_fiscal_reserve_pending_domestic",
                "controlador_fiscal_domestic_pending_reviews",
            }
            for table_name in fiscal_tables:
                if not any(
                    name == "fiscal_owner_isolation" and "fiscal_owner_is_current" in qual
                    for name, qual, _ in policies.get(table_name, [])
                ):
                    policy_errors.append(table_name)
            required_policies = {
                "controlador_tenant_directory": "identity_verifier_select",
                "controlador_tenant_memberships": "identity_verifier_select",
                "controlador_tenant_membership_audit": "membership_audit_admin_insert",
                "controlador_economic_calendar_observations": "economic_calendar_read",
                "controlador_tenant_connection_timeframe_watch": "worker_claim_read",
                "controlador_market_timeframe_watch_v2": "worker_claim_read",
                "controlador_tenant_connection_notification_outbox": "worker_claim_read",
            }
            for table_name, required_policy in required_policies.items():
                if not any(
                    name == required_policy
                    for name, _, _ in policies.get(table_name, [])
                ):
                    policy_errors.append(table_name + ":" + required_policy)

            cursor.execute(
                """
                SELECT
                    (SELECT rolsuper FROM pg_roles WHERE rolname=current_user),
                    (SELECT rolbypassrls FROM pg_roles WHERE rolname=current_user),
                    (SELECT bool_or(rolsuper) FROM pg_roles
                     WHERE rolname IN ('controlador_app','controlador_rls_verifier','controlador_timeframe_worker_data')),
                    (SELECT bool_or(rolbypassrls) FROM pg_roles
                     WHERE rolname IN ('controlador_app','controlador_rls_verifier')),
                    pg_has_role(current_user, 'controlador_app', 'USAGE'),
                    pg_has_role(current_user, 'controlador_identity_reader', 'USAGE'),
                    pg_has_role(current_user, 'controlador_membership_admin', 'USAGE'),
                    pg_has_role(current_user, 'controlador_audit_reader', 'USAGE'),
                    pg_has_role(current_user, 'controlador_calendar_ingester', 'USAGE'),
                    pg_has_role(current_user, 'controlador_tenant_provisioner', 'USAGE'),
                    pg_has_role(current_user, 'controlador_background_worker', 'USAGE'),
                    pg_has_role(current_user, 'controlador_timeframe_worker_data', 'USAGE'),
                    pg_has_role(current_user, 'controlador_rls_verifier', 'USAGE')
                """
            )
            role_flags = cursor.fetchone()
            expected_memberships = (
                (True, False, False, False, False, False, False, False, False)
                if expected_role == "controlador_app"
                else (False, True, False, False, False, False, False, False, False)
            )
            cursor.execute(
                """
                SELECT c.relname
                FROM pg_class AS c
                JOIN pg_namespace AS n ON n.oid=c.relnamespace
                WHERE n.nspname=current_schema() AND c.relname = ANY(%s)
                  AND c.relowner = (SELECT oid FROM pg_roles WHERE rolname=current_user)
                """,
                (sorted(expected_tables),),
            )
            current_user_owned_tables = sorted(str(row[0]) for row in cursor.fetchall())
            if (
                missing or missing_assistant_columns or unsafe or unclassified_tables
                or functions != (True, True, True, True, True, True, True)
                or policy_errors or role_flags is None
                or role_flags[:4] != (False, False, False, False)
                or role_flags[4:] != expected_memberships
                or current_user_owned_tables
            ):
                raise RuntimeError(
                    "PostgreSQL tenant RLS schema is incomplete or unsafe: "
                    f"missing_tables={missing}, missing_assistant_columns={missing_assistant_columns}, "
                    f"unsafe_tables={unsafe}, "
                    f"unclassified_tables={unclassified_tables}, "
                    f"verified_claim_functions={functions}, policy_errors={policy_errors}, "
                    f"restricted_role_flags={role_flags}, expected_role={expected_role}, "
                    f"expected_role_memberships={expected_memberships}, "
                    f"runtime_owned_tables={current_user_owned_tables}"
                )
            cursor.execute(
                """
                SELECT
                    has_table_privilege(current_user,
                        format('%I.%I', current_schema(), 'controlador_tenant_connection_timeframe_processing_lease'), 'SELECT'),
                    has_table_privilege(current_user,
                        format('%I.%I', current_schema(), 'controlador_market_timeframe_processing_lease'), 'SELECT'),
                    has_table_privilege(current_user,
                        'security.rls_signing_keys', 'SELECT')
                """
            )
            lease_select, market_lease_select, signing_key_select = cursor.fetchone()
            expected_lease_access = expected_role == "controlador_app"
            if (
                bool(lease_select) is not expected_lease_access
                or bool(market_lease_select) is not expected_lease_access
                or signing_key_select
            ):
                raise RuntimeError(
                    "PostgreSQL restricted login has unexpected lease or signing-key privileges"
                )
            cursor.execute(
                """
                SELECT
                    has_table_privilege(current_user,
                        format('%I.%I', current_schema(), 'controlador_tenant_directory'), 'SELECT'),
                    has_table_privilege(current_user,
                        format('%I.%I', current_schema(), 'controlador_tenant_memberships'), 'SELECT'),
                    has_function_privilege(current_user,
                        format('%I.is_active_membership(text,text,text)', current_schema()), 'EXECUTE'),
                    pg_has_role(current_user, 'controlador_identity_verifier', 'USAGE')
                """
            )
            directory_select, membership_select, membership_function_execute, verifier_role_usage = cursor.fetchone()
            expected_identity_privileges = (
                (False, False, False, False)
                if expected_role == "controlador_app"
                else (False, False, True, False)
            )
            cursor.execute(
                """
                SELECT rolsuper, rolbypassrls, rolcanlogin
                FROM pg_roles WHERE rolname='controlador_identity_verifier'
                """
            )
            identity_verifier_flags = cursor.fetchone()
            if (
                (directory_select, membership_select, membership_function_execute, verifier_role_usage)
                != expected_identity_privileges
                or identity_verifier_flags != (False, False, False)
            ):
                raise RuntimeError(
                    "PostgreSQL identity lookup role has unexpected table/function privileges"
                )
            cursor.execute(
                """
                SELECT
                    to_regclass(format('%I.%I', current_schema(),
                        'controlador_backup_restore_attestation_uses')) IS NOT NULL,
                    has_table_privilege(current_user,
                        format('%I.%I', current_schema(), 'controlador_backup_restore_attestation_uses'), 'INSERT'),
                    has_table_privilege(current_user,
                        format('%I.%I', current_schema(), 'controlador_backup_restore_attestation_uses'), 'SELECT'),
                    has_table_privilege(current_user,
                        format('%I.%I', current_schema(), 'controlador_backup_restore_attestation_uses'), 'UPDATE'),
                    has_table_privilege(current_user,
                        format('%I.%I', current_schema(), 'controlador_backup_restore_attestation_uses'), 'DELETE')
                """
            )
            replay_registry_flags = cursor.fetchone()
            expected_replay_registry_flags = (
                (True, True, False, False, False)
                if expected_role == "controlador_app"
                else (True, False, False, False, False)
            )
            if replay_registry_flags != expected_replay_registry_flags:
                raise RuntimeError(
                    "PostgreSQL backup/restore replay registry is missing or has unsafe privileges"
                )
            connection.commit()
            return {
                "schema_verified": True,
                "table_count": len(expected_tables),
                "discovered_schema_table_count": len(discovered_tables),
                "classified_schema_table_count": len(table_classification),
                "unclassified_schema_tables": [],
                "table_classification": dict(sorted(table_classification.items())),
                "forced_rls_table_count": len(catalog),
                "verified_claim_functions": functions,
                "tenant_subject_policies_verified": True,
                "assistant_fiscal_owner_policies_verified": True,
                "assistant_tenant_subject_columns_verified": True,
                "application_and_verifier_roles_restricted": True,
                "identity_lookup_function_verified": True,
                "runtime_role_verified": expected_role,
                "lease_tables_scoped_by_tenant_subject": True,
                "signing_keys_hidden_from_runtime_role": True,
            }
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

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
    def verify_schema(
        self,
        *,
        connection_factory: Callable[[], Any] | None = None,
        expected_role: str = "controlador_app",
    ) -> dict[str, Any]:
        """Read-only readiness check for a pre-migrated, RLS-protected database.

        Runtime logins must never run DDL migrations. A separate schema owner
        applies migrations; request/identity logins only verify the resulting
        catalog state here.
        """
        if expected_role not in {"controlador_app", "controlador_identity_reader"}:
            raise ValueError("expected_role must be a designated restricted runtime role")
        factory = connection_factory or self._connection_factory
        if not callable(factory):
            raise TypeError("schema verification connection factory is required")
        expected_tables = {
            "controlador_tenant_state",
            "controlador_tenant_notification_outbox",
            "controlador_tenant_oauth_states",
            "controlador_tenant_oauth_tokens",
            "controlador_tenant_mt5_relay_tokens",
            "controlador_tenant_tradingview_webhook_secrets",
            "controlador_tenant_tradingview_alert_events",
            "controlador_tenant_signal_evidence",
            "controlador_tenant_signal_outcomes",
            "controlador_tenant_connection_timeframe_watch",
            "controlador_tenant_connection_timeframe_results",
            "controlador_tenant_connection_timeframe_processing_lease",
            "controlador_tenant_connection_notification_outbox",
            "controlador_market_timeframe_watch_v2",
            "controlador_market_timeframe_results_v2",
            "controlador_market_timeframe_processing_lease",
            "controlador_tenant_news_evidence",
            "controlador_assistant_conversations",
            "controlador_assistant_messages",
            "controlador_tenant_market_snapshots",
            "controlador_tenant_strategy_experiment_locks",
            "controlador_tenant_strategy_trials",
            "controlador_tenant_strategy_robustness_assessments",
            "controlador_tenant_operation_learning_locks",
            "controlador_tenant_operation_learning",
            "controlador_economic_calendar_observations",
            "controlador_fiscal_reserve_settings",
            "controlador_fiscal_reserve_entries",
            "controlador_fiscal_reserve_pending_foreign",
            "controlador_fiscal_pending_reviews",
            "controlador_fiscal_reserve_pending_domestic",
            "controlador_fiscal_domestic_pending_reviews",
            "controlador_tenant_directory",
            "controlador_tenant_memberships",
            "controlador_tenant_membership_audit",
        }
        table_classification = {
            name: "tenant_subject"
            for name in expected_tables
        }
        for name in {
            "controlador_assistant_conversations",
            "controlador_assistant_messages",
            "controlador_fiscal_reserve_settings",
            "controlador_fiscal_reserve_entries",
            "controlador_fiscal_reserve_pending_foreign",
            "controlador_fiscal_pending_reviews",
            "controlador_fiscal_reserve_pending_domestic",
            "controlador_fiscal_domestic_pending_reviews",
        }:
            table_classification[name] = "owner_bound"
        for name in {
            "controlador_tenant_directory",
            "controlador_tenant_memberships",
            "controlador_tenant_membership_audit",
        }:
            table_classification[name] = "identity_control"
        table_classification["controlador_economic_calendar_observations"] = "shared_read_only"
        # Migration history is the only explicitly allowed infrastructure table
        # in this schema. Any other newly-created table must be classified before
        # runtime readiness can pass.
        table_classification["controlador_schema_migrations"] = "infrastructure"
        table_classification["controlador_backup_restore_attestation_uses"] = "infrastructure"

        connection = factory()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                SELECT c.relname
                FROM pg_class AS c
                JOIN pg_namespace AS n ON n.oid=c.relnamespace
                WHERE n.nspname=current_schema()
                  AND c.relkind IN ('r', 'p')
                  AND NOT c.relispartition
                ORDER BY c.relname
                """
            )
            discovered_tables = {str(row[0]) for row in cursor.fetchall()}
            unclassified_tables = _unclassified_schema_tables(
                discovered_tables, table_classification
            )
            cursor.execute(
                """
                SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, r.rolname
                FROM pg_class AS c
                JOIN pg_namespace AS n ON n.oid=c.relnamespace
                JOIN pg_roles AS r ON r.oid=c.relowner
                WHERE n.nspname=current_schema() AND c.relname = ANY(%s)
                """,
                (sorted(expected_tables),),
            )
            rows = cursor.fetchall()
            catalog = {
                str(row[0]): (bool(row[1]), bool(row[2]), str(row[3]))
                for row in rows
            }
            missing = sorted(expected_tables - set(catalog))
            cursor.execute(
                """
                SELECT relation.relname, attribute.attname
                FROM pg_catalog.pg_attribute AS attribute
                JOIN pg_catalog.pg_class AS relation
                  ON relation.oid = attribute.attrelid
                JOIN pg_catalog.pg_namespace AS namespace
                  ON namespace.oid = relation.relnamespace
                WHERE namespace.nspname = current_schema()
                  AND relation.relname = ANY(%s)
                  AND attribute.attname IN ('tenant_id','subject_id')
                  AND attribute.attnum > 0
                  AND NOT attribute.attisdropped
                """,
                (["controlador_assistant_conversations", "controlador_assistant_messages"],),
            )
            assistant_columns = {(str(row[0]), str(row[1])) for row in cursor.fetchall()}
            required_assistant_columns = {
                ("controlador_assistant_conversations", "tenant_id"),
                ("controlador_assistant_conversations", "subject_id"),
                ("controlador_assistant_messages", "tenant_id"),
                ("controlador_assistant_messages", "subject_id"),
            }
            missing_assistant_columns = sorted(required_assistant_columns - assistant_columns)
            unsafe = sorted(
                name for name, flags in catalog.items()
                if flags[:2] != (True, True) or flags[2] == "controlador_app"
            )
            cursor.execute(
                """
                SELECT
                    to_regprocedure('security.current_tenant_id()') IS NOT NULL,
                    to_regprocedure('security.current_subject_id()') IS NOT NULL,
                    to_regprocedure('security.current_tenant_claims()') IS NOT NULL,
                    to_regprocedure(format('%I.is_active_membership(text,text,text)', current_schema())) IS NOT NULL,
                    to_regprocedure(format('%I.controlador_claim_tenant_connection_timeframe_work(integer)', current_schema())) IS NOT NULL,
                    to_regprocedure(format('%I.controlador_claim_market_timeframe_work(integer)', current_schema())) IS NOT NULL,
                    to_regprocedure(format('%I.controlador_claim_tenant_notification_owners(integer)', current_schema())) IS NOT NULL
                """
            )
            functions = tuple(cursor.fetchone())
            cursor.execute(
                """
                SELECT tablename, policyname, qual, with_check
                FROM pg_policies WHERE schemaname=current_schema()
                """
            )
            policy_rows = cursor.fetchall()
            policies: dict[str, list[tuple[str, str, str]]] = {}
            for table_name, policy_name, qual, with_check in policy_rows:
                policies.setdefault(str(table_name), []).append(
                    (str(policy_name), str(qual or ""), str(with_check or ""))
                )
            direct_tables = expected_tables - {
                "controlador_assistant_conversations",
                "controlador_assistant_messages",
                "controlador_fiscal_reserve_settings",
                "controlador_fiscal_reserve_entries",
                "controlador_fiscal_reserve_pending_foreign",
                "controlador_fiscal_pending_reviews",
                "controlador_fiscal_reserve_pending_domestic",
                "controlador_fiscal_domestic_pending_reviews",
                "controlador_tenant_directory",
                "controlador_tenant_memberships",
                "controlador_tenant_membership_audit",
                "controlador_economic_calendar_observations",
            }
            policy_errors = []
            for table_name in direct_tables:
                matching = policies.get(table_name, [])
                if not any(
                    name == "tenant_subject_isolation"
                    and "current_tenant_id" in qual
                    and "current_subject_id" in qual
                    and "current_tenant_id" in check
                    and "current_subject_id" in check
                    for name, qual, check in matching
                ):
                    policy_errors.append(table_name)
            if not any(
                name == "assistant_owner_isolation" and "assistant_owner_is_current" in qual
                for name, qual, _ in policies.get("controlador_assistant_conversations", [])
            ):
                policy_errors.append("controlador_assistant_conversations")
            if not any(
                name == "assistant_message_owner_isolation" and "assistant_owner_is_current" in qual
                for name, qual, _ in policies.get("controlador_assistant_messages", [])
            ):
                policy_errors.append("controlador_assistant_messages")
            fiscal_tables = {
                "controlador_fiscal_reserve_settings",
                "controlador_fiscal_reserve_entries",
                "controlador_fiscal_reserve_pending_foreign",
                "controlador_fiscal_pending_reviews",
                "controlador_fiscal_reserve_pending_domestic",
                "controlador_fiscal_domestic_pending_reviews",
            }
            for table_name in fiscal_tables:
                if not any(
                    name == "fiscal_owner_isolation" and "fiscal_owner_is_current" in qual
                    for name, qual, _ in policies.get(table_name, [])
                ):
                    policy_errors.append(table_name)
            required_policies = {
                "controlador_tenant_directory": "identity_verifier_select",
                "controlador_tenant_memberships": "identity_verifier_select",
                "controlador_tenant_membership_audit": "membership_audit_admin_insert",
                "controlador_economic_calendar_observations": "economic_calendar_read",
                "controlador_tenant_connection_timeframe_watch": "worker_claim_read",
                "controlador_market_timeframe_watch_v2": "worker_claim_read",
                "controlador_tenant_connection_notification_outbox": "worker_claim_read",
            }
            for table_name, required_policy in required_policies.items():
                if not any(
                    name == required_policy
                    for name, _, _ in policies.get(table_name, [])
                ):
                    policy_errors.append(table_name + ":" + required_policy)

            cursor.execute(
                """
                SELECT
                    (SELECT rolsuper FROM pg_roles WHERE rolname=current_user),
                    (SELECT rolbypassrls FROM pg_roles WHERE rolname=current_user),
                    (SELECT bool_or(rolsuper) FROM pg_roles
                     WHERE rolname IN ('controlador_app','controlador_rls_verifier','controlador_timeframe_worker_data')),
                    (SELECT bool_or(rolbypassrls) FROM pg_roles
                     WHERE rolname IN ('controlador_app','controlador_rls_verifier')),
                    pg_has_role(current_user, 'controlador_app', 'USAGE'),
                    pg_has_role(current_user, 'controlador_identity_reader', 'USAGE'),
                    pg_has_role(current_user, 'controlador_membership_admin', 'USAGE'),
                    pg_has_role(current_user, 'controlador_audit_reader', 'USAGE'),
                    pg_has_role(current_user, 'controlador_calendar_ingester', 'USAGE'),
                    pg_has_role(current_user, 'controlador_tenant_provisioner', 'USAGE'),
                    pg_has_role(current_user, 'controlador_background_worker', 'USAGE'),
                    pg_has_role(current_user, 'controlador_timeframe_worker_data', 'USAGE'),
                    pg_has_role(current_user, 'controlador_rls_verifier', 'USAGE')
                """
            )
            role_flags = cursor.fetchone()
            expected_memberships = (
                (True, False, False, False, False, False, False, False, False)
                if expected_role == "controlador_app"
                else (False, True, False, False, False, False, False, False, False)
            )
            cursor.execute(
                """
                SELECT c.relname
                FROM pg_class AS c
                JOIN pg_namespace AS n ON n.oid=c.relnamespace
                WHERE n.nspname=current_schema() AND c.relname = ANY(%s)
                  AND c.relowner = (SELECT oid FROM pg_roles WHERE rolname=current_user)
                """,
                (sorted(expected_tables),),
            )
            current_user_owned_tables = sorted(str(row[0]) for row in cursor.fetchall())
            if (
                missing or missing_assistant_columns or unsafe or unclassified_tables
                or functions != (True, True, True, True, True, True, True)
                or policy_errors or role_flags is None
                or role_flags[:4] != (False, False, False, False)
                or role_flags[4:] != expected_memberships
                or current_user_owned_tables
            ):
                raise RuntimeError(
                    "PostgreSQL tenant RLS schema is incomplete or unsafe: "
                    f"missing_tables={missing}, missing_assistant_columns={missing_assistant_columns}, "
                    f"unsafe_tables={unsafe}, "
                    f"unclassified_tables={unclassified_tables}, "
                    f"verified_claim_functions={functions}, policy_errors={policy_errors}, "
                    f"restricted_role_flags={role_flags}, expected_role={expected_role}, "
                    f"expected_role_memberships={expected_memberships}, "
                    f"runtime_owned_tables={current_user_owned_tables}"
                )
            cursor.execute(
                """
                SELECT
                    has_table_privilege(current_user,
                        format('%I.%I', current_schema(), 'controlador_tenant_connection_timeframe_processing_lease'), 'SELECT'),
                    has_table_privilege(current_user,
                        format('%I.%I', current_schema(), 'controlador_market_timeframe_processing_lease'), 'SELECT'),
                    has_table_privilege(current_user,
                        'security.rls_signing_keys', 'SELECT')
                """
            )
            lease_select, market_lease_select, signing_key_select = cursor.fetchone()
            expected_lease_access = expected_role == "controlador_app"
            if (
                bool(lease_select) is not expected_lease_access
                or bool(market_lease_select) is not expected_lease_access
                or signing_key_select
            ):
                raise RuntimeError(
                    "PostgreSQL restricted login has unexpected lease or signing-key privileges"
                )
            cursor.execute(
                """
                SELECT
                    has_table_privilege(current_user,
                        format('%I.%I', current_schema(), 'controlador_tenant_directory'), 'SELECT'),
                    has_table_privilege(current_user,
                        format('%I.%I', current_schema(), 'controlador_tenant_memberships'), 'SELECT'),
                    has_function_privilege(current_user,
                        format('%I.is_active_membership(text,text,text)', current_schema()), 'EXECUTE'),
                    pg_has_role(current_user, 'controlador_identity_verifier', 'USAGE')
                """
            )
            directory_select, membership_select, membership_function_execute, verifier_role_usage = cursor.fetchone()
            expected_identity_privileges = (
                (False, False, False, False)
                if expected_role == "controlador_app"
                else (False, False, True, False)
            )
            cursor.execute(
                """
                SELECT rolsuper, rolbypassrls, rolcanlogin
                FROM pg_roles WHERE rolname='controlador_identity_verifier'
                """
            )
            identity_verifier_flags = cursor.fetchone()
            if (
                (directory_select, membership_select, membership_function_execute, verifier_role_usage)
                != expected_identity_privileges
                or identity_verifier_flags != (False, False, False)
            ):
                raise RuntimeError(
                    "PostgreSQL identity lookup role has unexpected table/function privileges"
                )
            cursor.execute(
                """
                SELECT
                    to_regclass(format('%I.%I', current_schema(),
                        'controlador_backup_restore_attestation_uses')) IS NOT NULL,
                    has_table_privilege(current_user,
                        format('%I.%I', current_schema(), 'controlador_backup_restore_attestation_uses'), 'INSERT'),
                    has_table_privilege(current_user,
                        format('%I.%I', current_schema(), 'controlador_backup_restore_attestation_uses'), 'SELECT'),
                    has_table_privilege(current_user,
                        format('%I.%I', current_schema(), 'controlador_backup_restore_attestation_uses'), 'UPDATE'),
                    has_table_privilege(current_user,
                        format('%I.%I', current_schema(), 'controlador_backup_restore_attestation_uses'), 'DELETE')
                """
            )
            replay_registry_flags = cursor.fetchone()
            expected_replay_registry_flags = (
                (True, True, False, False, False)
                if expected_role == "controlador_app"
                else (True, False, False, False, False)
            )
            if replay_registry_flags != expected_replay_registry_flags:
                raise RuntimeError(
                    "PostgreSQL backup/restore replay registry is missing or has unsafe privileges"
                )
            connection.commit()
            return {
                "schema_verified": True,
                "table_count": len(expected_tables),
                "discovered_schema_table_count": len(discovered_tables),
                "classified_schema_table_count": len(table_classification),
                "unclassified_schema_tables": [],
                "table_classification": dict(sorted(table_classification.items())),
                "forced_rls_table_count": len(catalog),
                "verified_claim_functions": functions,
                "tenant_subject_policies_verified": True,
                "assistant_fiscal_owner_policies_verified": True,
                "assistant_tenant_subject_columns_verified": True,
                "application_and_verifier_roles_restricted": True,
                "identity_lookup_function_verified": True,
                "runtime_role_verified": expected_role,
                "lease_tables_scoped_by_tenant_subject": True,
                "signing_keys_hidden_from_runtime_role": True,
            }
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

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
