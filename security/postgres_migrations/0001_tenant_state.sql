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

COMMIT;
