CREATE TABLE IF NOT EXISTS public.execution_intents (
    tenant_id TEXT NOT NULL CHECK (length(tenant_id) BETWEEN 1 AND 255),
    request_id TEXT NOT NULL CHECK (length(request_id) BETWEEN 1 AND 255),
    idempotency_key TEXT NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 255),
    payload_sha256 TEXT NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    provider TEXT NOT NULL CHECK (length(provider) BETWEEN 1 AND 128),
    state TEXT NOT NULL DEFAULT 'RESERVED'
        CHECK (state IN ('RESERVED', 'ACCEPTED', 'REJECTED', 'UNKNOWN', 'RECONCILED_EXECUTED', 'RECONCILED_NOT_EXECUTED')),
    external_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, request_id),
    UNIQUE (tenant_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_execution_intents_unresolved
    ON public.execution_intents (tenant_id, created_at)
    WHERE state IN ('RESERVED', 'UNKNOWN');

CREATE TABLE IF NOT EXISTS public.execution_intent_events (
    event_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    state TEXT NOT NULL,
    details JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(details) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant_id, request_id)
        REFERENCES public.execution_intents (tenant_id, request_id)
);

CREATE INDEX IF NOT EXISTS idx_execution_intent_events_tenant_request
    ON public.execution_intent_events (tenant_id, request_id, created_at);

ALTER TABLE public.execution_intents ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.execution_intents FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS execution_intents_tenant_isolation ON public.execution_intents;
CREATE POLICY execution_intents_tenant_isolation ON public.execution_intents
    USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
    WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''));

ALTER TABLE public.execution_intent_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.execution_intent_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS execution_intent_events_tenant_isolation ON public.execution_intent_events;
CREATE POLICY execution_intent_events_tenant_isolation ON public.execution_intent_events
    USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''))
    WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), ''));

-- Provision only SELECT/INSERT/UPDATE on execution_intents and SELECT/INSERT on
-- execution_intent_events to the least-privilege service role. Do not grant
-- UPDATE/DELETE/TRUNCATE on the append-only event table to application roles.
