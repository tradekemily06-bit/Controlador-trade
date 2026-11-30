-- Shared PostgreSQL schema for tenant/subject state.
-- Apply with a migration role. The application role must not own the table and
-- must not have BYPASSRLS; every operation sets both context values locally.
BEGIN;

CREATE TABLE IF NOT EXISTS controlador_tenant_state (
    tenant_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value_json JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, subject_id, key)
);

CREATE INDEX IF NOT EXISTS idx_controlador_tenant_state_updated
    ON controlador_tenant_state (tenant_id, subject_id, updated_at);

ALTER TABLE controlador_tenant_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE controlador_tenant_state FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS controlador_tenant_subject_isolation
    ON controlador_tenant_state;
CREATE POLICY controlador_tenant_subject_isolation
    ON controlador_tenant_state
    USING (
        tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
        AND subject_id = NULLIF(current_setting('app.subject_id', true), '')
    )
    WITH CHECK (
        tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
        AND subject_id = NULLIF(current_setting('app.subject_id', true), '')
    );


CREATE TABLE IF NOT EXISTS controlador_tenant_state_import_receipts (
    tenant_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    snapshot_sha256 TEXT NOT NULL
        CHECK (snapshot_sha256 ~ '^[0-9a-f]{64}$'),
    manifest_json JSONB NOT NULL,
    imported_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, subject_id, snapshot_sha256)
);

ALTER TABLE controlador_tenant_state_import_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE controlador_tenant_state_import_receipts FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS controlador_tenant_subject_isolation
    ON controlador_tenant_state_import_receipts;
CREATE POLICY controlador_tenant_subject_isolation
    ON controlador_tenant_state_import_receipts
    USING (
        tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
        AND subject_id = NULLIF(current_setting('app.subject_id', true), '')
    )
    WITH CHECK (
        tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
        AND subject_id = NULLIF(current_setting('app.subject_id', true), '')
    );

CREATE OR REPLACE FUNCTION controlador_reject_tenant_state_receipt_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'tenant-state migration receipt is append-only'
        USING ERRCODE = '55000';
END;
$$;

DROP TRIGGER IF EXISTS controlador_tenant_state_receipts_immutable
    ON controlador_tenant_state_import_receipts;
CREATE TRIGGER controlador_tenant_state_receipts_immutable
    BEFORE UPDATE OR DELETE ON controlador_tenant_state_import_receipts
    FOR EACH ROW EXECUTE FUNCTION controlador_reject_tenant_state_receipt_mutation();

COMMIT;
