-- Apply with a dedicated migration/owner role, not the application role.
-- The runtime role must not be a superuser and must not have BYPASSRLS.
CREATE TABLE IF NOT EXISTS public.ecosystem_records (
    tenant_id TEXT NOT NULL CHECK (length(tenant_id) BETWEEN 1 AND 255),
    record_id TEXT NOT NULL CHECK (length(record_id) BETWEEN 1 AND 255),
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, record_id)
);

CREATE INDEX IF NOT EXISTS idx_ecosystem_records_tenant_updated
    ON public.ecosystem_records (tenant_id, updated_at DESC, record_id ASC);

ALTER TABLE public.ecosystem_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.ecosystem_records FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS ecosystem_records_tenant_isolation
    ON public.ecosystem_records;

CREATE POLICY ecosystem_records_tenant_isolation
    ON public.ecosystem_records
    USING (
        tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
    )
    WITH CHECK (
        tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
    );

-- Grant SELECT, INSERT, UPDATE to a separately provisioned least-privilege
-- application role in the deployment environment. Do not grant ownership,
-- superuser, BYPASSRLS, TRUNCATE, or schema-migration privileges to that role.
