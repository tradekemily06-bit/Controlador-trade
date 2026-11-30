-- PostgreSQL relational foundation for Reserva Fiscal.
-- Apply with a migration role; runtime roles must not own these tables and must not
-- have BYPASSRLS. Every request transaction must SET LOCAL app.fiscal_owner_id.
BEGIN;

CREATE TABLE IF NOT EXISTS fiscal_reserve_settings (
    owner_id TEXT NOT NULL,
    category TEXT NOT NULL,
    rate NUMERIC(7,4) NOT NULL CHECK (rate >= 0 AND rate <= 100),
    rate_source TEXT NOT NULL DEFAULT 'LEGACY_UNKNOWN'
        CHECK (rate_source IN ('DEFAULT','USER_CONFIGURED','LEGACY_UNKNOWN')),
    PRIMARY KEY (owner_id, category)
);

CREATE TABLE IF NOT EXISTS fiscal_reserve_entries (
    entry_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    category TEXT NOT NULL,
    entry_type TEXT NOT NULL,
    realized_result_brl NUMERIC(24,8) NOT NULL,
    reserve_rate NUMERIC(7,4) NOT NULL CHECK (reserve_rate >= 0 AND reserve_rate <= 100),
    reserve_amount_brl NUMERIC(24,8) NOT NULL,
    reference TEXT NOT NULL,
    occurred_on TEXT NOT NULL,
    created_at TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    CONSTRAINT uq_fiscal_entry_owner_category_reference UNIQUE (owner_id, category, reference)
);
CREATE INDEX IF NOT EXISTS ix_fiscal_entries_owner_created
    ON fiscal_reserve_entries(owner_id, created_at DESC, entry_id);

CREATE TABLE IF NOT EXISTS fiscal_reserve_pending_foreign (
    pending_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    reference TEXT NOT NULL,
    original_amount NUMERIC(24,8) NOT NULL,
    original_currency TEXT NOT NULL,
    instrument TEXT NOT NULL,
    jurisdiction TEXT NOT NULL,
    occurred_on TEXT NOT NULL,
    fx_rate NUMERIC(24,10),
    fx_date TEXT,
    fx_source TEXT,
    notes TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status = 'PENDING_CLASSIFICATION'),
    original_result NUMERIC(24,8),
    record_kind TEXT NOT NULL DEFAULT 'ASSET_AMOUNT',
    tax_residency_at_event TEXT NOT NULL DEFAULT 'NOT_INFORMED',
    income_nature TEXT NOT NULL DEFAULT 'NOT_INFORMED',
    event_type TEXT NOT NULL DEFAULT 'NOT_INFORMED',
    fx_conversion_method TEXT NOT NULL DEFAULT 'NOT_INFORMED',
    institution TEXT NOT NULL DEFAULT '',
    custody_location TEXT NOT NULL DEFAULT 'NOT_INFORMED',
    contract_type TEXT NOT NULL DEFAULT 'NOT_INFORMED',
    acquisition_cost NUMERIC(24,8) CHECK (acquisition_cost IS NULL OR acquisition_cost BETWEEN 0 AND 1000000000000),
    transaction_fees NUMERIC(24,8) CHECK (transaction_fees IS NULL OR transaction_fees BETWEEN 0 AND 1000000000000),
    foreign_tax_paid NUMERIC(24,8) CHECK (foreign_tax_paid IS NULL OR foreign_tax_paid BETWEEN 0 AND 1000000000000),
    created_at TEXT NOT NULL,
    CONSTRAINT uq_fiscal_foreign_owner_pending UNIQUE (owner_id, pending_id),
    CONSTRAINT uq_fiscal_foreign_owner_reference UNIQUE (owner_id, reference)
);
CREATE INDEX IF NOT EXISTS ix_fiscal_foreign_owner_created
    ON fiscal_reserve_pending_foreign(owner_id, created_at DESC, pending_id);

CREATE TABLE IF NOT EXISTS fiscal_pending_reviews (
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
    CONSTRAINT fk_fiscal_foreign_review_owner_pending
        FOREIGN KEY (owner_id, pending_id)
        REFERENCES fiscal_reserve_pending_foreign(owner_id, pending_id)
        ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS ix_fiscal_foreign_reviews_owner_item
    ON fiscal_pending_reviews(owner_id, pending_id, created_at DESC, review_id);

CREATE TABLE IF NOT EXISTS fiscal_reserve_pending_domestic (
    pending_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    reference TEXT NOT NULL,
    category_candidate TEXT NOT NULL DEFAULT '',
    instrument TEXT NOT NULL,
    market_scope TEXT NOT NULL DEFAULT '',
    occurred_on TEXT NOT NULL,
    realized_result_brl NUMERIC(24,8),
    notes TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status = 'PENDING_CLASSIFICATION'),
    created_at TEXT NOT NULL,
    CONSTRAINT uq_fiscal_domestic_owner_reference UNIQUE (owner_id, reference),
    CONSTRAINT uq_fiscal_domestic_owner_pending UNIQUE (owner_id, pending_id)
);
CREATE INDEX IF NOT EXISTS ix_fiscal_domestic_owner_date
    ON fiscal_reserve_pending_domestic(owner_id, occurred_on DESC, pending_id);

CREATE TABLE IF NOT EXISTS fiscal_domestic_pending_reviews (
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
    CONSTRAINT fk_fiscal_domestic_review_owner_pending
        FOREIGN KEY (owner_id, pending_id)
        REFERENCES fiscal_reserve_pending_domestic(owner_id, pending_id)
        ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS ix_fiscal_domestic_reviews_owner_item
    ON fiscal_domestic_pending_reviews(owner_id, pending_id, created_at DESC, review_id);

CREATE TABLE IF NOT EXISTS fiscal_migration_import_receipts (
    owner_id TEXT NOT NULL,
    source_snapshot_sha256 TEXT NOT NULL
        CHECK (source_snapshot_sha256 ~ '^[0-9a-f]{64}RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'fiscal review history is append-only'
        USING ERRCODE = '55000';
END;
$$;

DROP TRIGGER IF EXISTS fiscal_pending_reviews_immutable ON fiscal_pending_reviews;
CREATE TRIGGER fiscal_pending_reviews_immutable
    BEFORE UPDATE OR DELETE ON fiscal_pending_reviews
    FOR EACH ROW EXECUTE FUNCTION controlador_reject_fiscal_review_mutation();
DROP TRIGGER IF EXISTS fiscal_domestic_pending_reviews_immutable ON fiscal_domestic_pending_reviews;
CREATE TRIGGER fiscal_domestic_pending_reviews_immutable
    BEFORE UPDATE OR DELETE ON fiscal_domestic_pending_reviews
    FOR EACH ROW EXECUTE FUNCTION controlador_reject_fiscal_review_mutation();

-- Defense in depth. The application must set this transaction-locally after
-- authenticating the tenant; unset context deliberately sees no tenant rows.
DO $$
DECLARE t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'fiscal_reserve_settings',
        'fiscal_reserve_entries',
        'fiscal_reserve_pending_foreign',
        'fiscal_pending_reviews',
        'fiscal_reserve_pending_domestic',
        'fiscal_domestic_pending_reviews',
        'fiscal_migration_import_receipts'
    ] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS fiscal_owner_isolation ON %I', t);
        EXECUTE format(
            'CREATE POLICY fiscal_owner_isolation ON %I USING (owner_id = NULLIF(current_setting(''app.fiscal_owner_id'', true), '''')) WITH CHECK (owner_id = NULLIF(current_setting(''app.fiscal_owner_id'', true), ''''))',
            t
        );
    END LOOP;
END;
$$;

COMMIT;
),
    source_kind TEXT NOT NULL CHECK (source_kind IN ('shared', 'tenant_shard')),
    manifest_json JSONB NOT NULL,
    imported_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (owner_id, source_snapshot_sha256)
);

CREATE OR REPLACE FUNCTION controlador_reject_fiscal_review_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'fiscal review history is append-only'
        USING ERRCODE = '55000';
END;
$$;

DROP TRIGGER IF EXISTS fiscal_pending_reviews_immutable ON fiscal_pending_reviews;
CREATE TRIGGER fiscal_pending_reviews_immutable
    BEFORE UPDATE OR DELETE ON fiscal_pending_reviews
    FOR EACH ROW EXECUTE FUNCTION controlador_reject_fiscal_review_mutation();
DROP TRIGGER IF EXISTS fiscal_domestic_pending_reviews_immutable ON fiscal_domestic_pending_reviews;
CREATE TRIGGER fiscal_domestic_pending_reviews_immutable
    BEFORE UPDATE OR DELETE ON fiscal_domestic_pending_reviews
    FOR EACH ROW EXECUTE FUNCTION controlador_reject_fiscal_review_mutation();

-- Defense in depth. The application must set this transaction-locally after
-- authenticating the tenant; unset context deliberately sees no tenant rows.
DO $$
DECLARE t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'fiscal_reserve_settings',
        'fiscal_reserve_entries',
        'fiscal_reserve_pending_foreign',
        'fiscal_pending_reviews',
        'fiscal_reserve_pending_domestic',
        'fiscal_domestic_pending_reviews'
    ] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS fiscal_owner_isolation ON %I', t);
        EXECUTE format(
            'CREATE POLICY fiscal_owner_isolation ON %I USING (owner_id = NULLIF(current_setting(''app.fiscal_owner_id'', true), '''')) WITH CHECK (owner_id = NULLIF(current_setting(''app.fiscal_owner_id'', true), ''''))',
            t
        );
    END LOOP;
END;
$$;

COMMIT;
