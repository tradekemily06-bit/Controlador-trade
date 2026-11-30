from __future__ import annotations

from security.postgres_schema_migrations import PostgresMigration


def tenant_fiscal_migrations() -> tuple[PostgresMigration, ...]:
    """Shared PostgreSQL schema for tenant- and subject-scoped fiscal evidence."""
    return (
        PostgresMigration(
            version=18,
            name="tenant_fiscal_reserve_and_pending_queues",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS controlador_fiscal_reserve_settings (
                    owner_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    rate DOUBLE PRECISION NOT NULL CHECK (rate >= 0 AND rate <= 100),
                    rate_source TEXT NOT NULL DEFAULT 'LEGACY_UNKNOWN'
                        CHECK (rate_source IN ('DEFAULT','USER_CONFIGURED','LEGACY_UNKNOWN')),
                    PRIMARY KEY (owner_id, category)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS controlador_fiscal_reserve_entries (
                    entry_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    entry_type TEXT NOT NULL,
                    realized_result_brl DOUBLE PRECISION NOT NULL,
                    reserve_rate DOUBLE PRECISION NOT NULL,
                    reserve_amount_brl DOUBLE PRECISION NOT NULL,
                    reference TEXT NOT NULL,
                    occurred_on TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    notes TEXT NOT NULL,
                    UNIQUE (owner_id, category, reference)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS controlador_fiscal_reserve_pending_foreign (
                    pending_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    reference TEXT NOT NULL,
                    original_amount DOUBLE PRECISION NOT NULL,
                    original_currency TEXT NOT NULL,
                    instrument TEXT NOT NULL,
                    jurisdiction TEXT NOT NULL,
                    occurred_on TEXT NOT NULL,
                    fx_rate DOUBLE PRECISION,
                    fx_date TEXT,
                    fx_source TEXT,
                    notes TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL CHECK (status = 'PENDING_CLASSIFICATION'),
                    original_result DOUBLE PRECISION,
                    record_kind TEXT NOT NULL DEFAULT 'ASSET_AMOUNT',
                    tax_residency_at_event TEXT NOT NULL DEFAULT 'NOT_INFORMED',
                    income_nature TEXT NOT NULL DEFAULT 'NOT_INFORMED',
                    event_type TEXT NOT NULL DEFAULT 'NOT_INFORMED',
                    fx_conversion_method TEXT NOT NULL DEFAULT 'NOT_INFORMED',
                    institution TEXT NOT NULL DEFAULT '',
                    custody_location TEXT NOT NULL DEFAULT 'NOT_INFORMED',
                    contract_type TEXT NOT NULL DEFAULT 'NOT_INFORMED',
                    acquisition_cost DOUBLE PRECISION CHECK (acquisition_cost IS NULL OR (acquisition_cost >= 0 AND acquisition_cost <= 1000000000000.0)),
                    transaction_fees DOUBLE PRECISION CHECK (transaction_fees IS NULL OR (transaction_fees >= 0 AND transaction_fees <= 1000000000000.0)),
                    foreign_tax_paid DOUBLE PRECISION CHECK (foreign_tax_paid IS NULL OR (foreign_tax_paid >= 0 AND foreign_tax_paid <= 1000000000000.0)),
                    created_at TEXT NOT NULL,
                    UNIQUE (owner_id, pending_id),
                    UNIQUE (owner_id, reference)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS controlador_fiscal_pending_reviews (
                    review_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    pending_id TEXT NOT NULL,
                    candidate_classification TEXT NOT NULL,
                    confirmed_jurisdiction TEXT NOT NULL,
                    reviewer_name TEXT NOT NULL,
                    reviewer_role TEXT NOT NULL,
                    professional_registration TEXT NOT NULL,
                    evidence_reference TEXT NOT NULL,
                    reviewed_on TEXT NOT NULL,
                    review_notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (owner_id, pending_id)
                        REFERENCES controlador_fiscal_reserve_pending_foreign(owner_id, pending_id)
                        ON DELETE RESTRICT
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS controlador_fiscal_reserve_pending_domestic (
                    pending_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    reference TEXT NOT NULL,
                    category_candidate TEXT NOT NULL DEFAULT '',
                    instrument TEXT NOT NULL,
                    market_scope TEXT NOT NULL DEFAULT '',
                    occurred_on TEXT NOT NULL,
                    realized_result_brl DOUBLE PRECISION,
                    notes TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL CHECK (status = 'PENDING_CLASSIFICATION'),
                    created_at TEXT NOT NULL,
                    UNIQUE (owner_id, reference),
                    UNIQUE (owner_id, pending_id)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS controlador_fiscal_domestic_pending_reviews (
                    review_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    pending_id TEXT NOT NULL,
                    candidate_classification TEXT NOT NULL,
                    confirmed_jurisdiction TEXT NOT NULL,
                    reviewer_name TEXT NOT NULL,
                    reviewer_role TEXT NOT NULL,
                    professional_registration TEXT NOT NULL,
                    evidence_reference TEXT NOT NULL,
                    reviewed_on TEXT NOT NULL,
                    review_notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (owner_id, pending_id)
                        REFERENCES controlador_fiscal_reserve_pending_domestic(owner_id, pending_id)
                        ON DELETE RESTRICT
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_controlador_fiscal_foreign_reviews
                ON controlador_fiscal_pending_reviews(owner_id, pending_id, created_at DESC)
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_controlador_fiscal_domestic_pending
                ON controlador_fiscal_reserve_pending_domestic(owner_id, occurred_on DESC)
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_controlador_fiscal_domestic_reviews
                ON controlador_fiscal_domestic_pending_reviews(owner_id, pending_id, created_at DESC)
                """,
                """
                CREATE OR REPLACE FUNCTION controlador_reject_fiscal_review_mutation()
                RETURNS trigger LANGUAGE plpgsql
                AS 'BEGIN RAISE EXCEPTION ''fiscal review history is append-only''; END;'
                """,
                """
                DROP TRIGGER IF EXISTS trg_controlador_fiscal_pending_reviews_immutable
                ON controlador_fiscal_pending_reviews
                """,
                """
                CREATE TRIGGER trg_controlador_fiscal_pending_reviews_immutable
                BEFORE UPDATE OR DELETE ON controlador_fiscal_pending_reviews
                FOR EACH ROW EXECUTE FUNCTION controlador_reject_fiscal_review_mutation()
                """,
                """
                DROP TRIGGER IF EXISTS trg_controlador_fiscal_domestic_reviews_immutable
                ON controlador_fiscal_domestic_pending_reviews
                """,
                """
                CREATE TRIGGER trg_controlador_fiscal_domestic_reviews_immutable
                BEFORE UPDATE OR DELETE ON controlador_fiscal_domestic_pending_reviews
                FOR EACH ROW EXECUTE FUNCTION controlador_reject_fiscal_review_mutation()
                """,
            ),
        ),
    )
