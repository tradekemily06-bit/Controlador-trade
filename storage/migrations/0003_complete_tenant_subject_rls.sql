-- Complete tenant + subject RLS hardening for the PostgreSQL SaaS schema.
-- Apply as a dedicated schema/migration owner after migrations 1..19.
-- This migration intentionally fails if the restricted application role has not
-- been provisioned. Never run it as controlador_app.

DO $$
DECLARE role_record RECORD;
BEGIN
    FOR role_record IN
        SELECT role_name FROM (VALUES
            ('controlador_app'),
            ('controlador_rls_verifier'),
            ('controlador_identity_reader'),
            ('controlador_worker'),
            ('controlador_membership_admin'),
            ('controlador_worker_broker')
        ) AS required_roles(role_name)
    LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_record.role_name) THEN
            RAISE EXCEPTION 'required PostgreSQL role % must be provisioned by DBA before migration', role_record.role_name;
        END IF;
    END LOOP;
    IF EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname IN ('controlador_app','controlador_rls_verifier',
            'controlador_identity_reader','controlador_worker',
            'controlador_membership_admin','controlador_worker_broker')
          AND rolsuper
    ) THEN
        RAISE EXCEPTION 'RLS roles must never be superusers';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname IN ('controlador_app','controlador_rls_verifier',
            'controlador_identity_reader','controlador_worker',
            'controlador_membership_admin')
          AND rolbypassrls
    ) THEN
        RAISE EXCEPTION 'only the locked no-login scheduler broker may have BYPASSRLS';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname IN ('controlador_rls_verifier','controlador_identity_reader',
            'controlador_worker','controlador_membership_admin','controlador_worker_broker')
          AND rolcanlogin
    ) THEN
        RAISE EXCEPTION 'privileged PostgreSQL capability roles must be NOLOGIN';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname='controlador_worker_broker' AND rolbypassrls AND NOT rolcanlogin AND NOT rolsuper
    ) THEN
        RAISE EXCEPTION 'controlador_worker_broker must be NOLOGIN, non-superuser, BYPASSRLS';
    END IF;
END
$$;

CREATE SCHEMA IF NOT EXISTS security;
REVOKE CREATE ON SCHEMA security FROM PUBLIC, controlador_app;
CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security;

DO $$
DECLARE ext_schema TEXT;
BEGIN
    SELECT n.nspname INTO ext_schema
    FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
    WHERE e.extname='pgcrypto';
    IF ext_schema IS DISTINCT FROM 'security' THEN
        RAISE EXCEPTION 'pgcrypto must be installed in locked security schema; DBA relocation review required';
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
    key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
    secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
    issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_identity_reader, controlador_worker;
GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier;
GRANT SELECT ON security.rls_signing_keys TO controlador_rls_verifier;

CREATE OR REPLACE FUNCTION security.bytea_equal_full_scan(left_value BYTEA, right_value BYTEA)
RETURNS BOOLEAN LANGUAGE plpgsql IMMUTABLE STRICT
SET search_path = pg_catalog
AS $function$
DECLARE difference INTEGER := 0; index_value INTEGER;
BEGIN
    IF octet_length(left_value) <> octet_length(right_value) THEN RETURN FALSE; END IF;
    FOR index_value IN 0..octet_length(left_value)-1 LOOP
        difference := difference | (get_byte(left_value,index_value) # get_byte(right_value,index_value));
    END LOOP;
    RETURN difference = 0;
END
$function$;
REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA,BYTEA) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA,BYTEA) TO controlador_rls_verifier;

CREATE OR REPLACE FUNCTION security.current_tenant_claims()
RETURNS JSONB
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, security
AS $function$
DECLARE
    assertion TEXT;
    payload_part TEXT;
    signature_part TEXT;
    payload_bytes BYTEA;
    expected_signature BYTEA;
    supplied_signature BYTEA;
    claims JSONB;
    signing_secret BYTEA;
    trusted_issuer TEXT;
    issued_at BIGINT;
    expires_at BIGINT;
BEGIN
    assertion := current_setting('app.tenant_assertion', TRUE);
    IF assertion IS NULL OR length(assertion) > 8192
       OR length(assertion) - length(replace(assertion, '.', '')) <> 1 THEN
        RETURN NULL;
    END IF;

    payload_part := split_part(assertion, '.', 1);
    signature_part := split_part(assertion, '.', 2);
    IF payload_part = '' OR signature_part !~ '^[0-9a-f]{64}$' THEN
        RETURN NULL;
    END IF;

    payload_bytes := decode(
        translate(payload_part, '-_', '+/') ||
        repeat('=', (4 - length(payload_part) % 4) % 4),
        'base64'
    );
    claims := convert_from(payload_bytes, 'UTF8')::JSONB;

    SELECT secret, issuer INTO signing_secret, trusted_issuer
    FROM security.rls_signing_keys
    WHERE key_id = claims->>'kid' AND active = TRUE;
    IF signing_secret IS NULL THEN RETURN NULL; END IF;

    expected_signature := security.hmac(convert_to(payload_part, 'UTF8'), signing_secret, 'sha256');
    supplied_signature := decode(signature_part, 'hex');
    IF NOT security.bytea_equal_full_scan(expected_signature, supplied_signature) THEN
        RETURN NULL;
    END IF;

    IF claims->>'aud' IS DISTINCT FROM 'controlador-postgres-rls'
       OR claims->>'iss' IS DISTINCT FROM trusted_issuer
       OR COALESCE(claims->>'tenant_id','') = ''
       OR COALESCE(claims->>'sub','') = ''
       OR length(claims->>'tenant_id') > 256
       OR length(claims->>'sub') > 256
       OR (claims->>'iat') !~ '^[0-9]{1,12}$'
       OR (claims->>'exp') !~ '^[0-9]{1,12}$' THEN
        RETURN NULL;
    END IF;

    issued_at := (claims->>'iat')::BIGINT;
    expires_at := (claims->>'exp')::BIGINT;
    IF issued_at > extract(epoch FROM statement_timestamp())::BIGINT + 5
       OR issued_at < extract(epoch FROM statement_timestamp())::BIGINT - 300
       OR expires_at <= extract(epoch FROM statement_timestamp())::BIGINT
       OR expires_at <= issued_at OR expires_at - issued_at > 300 THEN
        RETURN NULL;
    END IF;
    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;

ALTER FUNCTION security.current_tenant_claims() OWNER TO controlador_rls_verifier;
REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier;
REVOKE ALL ON FUNCTION security.current_tenant_claims() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION security.current_tenant_claims() TO controlador_app;

CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT LANGUAGE sql STABLE
SET search_path = pg_catalog, security
AS $function$ SELECT security.current_tenant_claims()->>'tenant_id' $function$;
CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT LANGUAGE sql STABLE
SET search_path = pg_catalog, security
AS $function$ SELECT security.current_tenant_claims()->>'subject_id' $function$;
REVOKE ALL ON FUNCTION security.current_tenant_id() FROM PUBLIC;
REVOKE ALL ON FUNCTION security.current_subject_id() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker;
GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker;
GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker, controlador_identity_reader;

-- The generic ecosystem record store is tenant-shared, while the application
-- data below is private to a specific subject inside that tenant.
ALTER TABLE public.ecosystem_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.ecosystem_records FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS ecosystem_records_tenant_isolation ON public.ecosystem_records;
CREATE POLICY ecosystem_records_tenant_isolation ON public.ecosystem_records
    USING (tenant_id = security.current_tenant_id())
    WITH CHECK (tenant_id = security.current_tenant_id());

DO $$
DECLARE
    table_name TEXT;
    tenant_subject_tables TEXT[] := ARRAY[
        'controlador_tenant_state',
        'controlador_tenant_notification_outbox',
        'controlador_tenant_oauth_states',
        'controlador_tenant_oauth_tokens',
        'controlador_tenant_mt5_relay_tokens',
        'controlador_tenant_tradingview_webhook_secrets',
        'controlador_tenant_tradingview_alert_events',
        'controlador_tenant_signal_evidence',
        'controlador_tenant_signal_outcomes',
        'controlador_tenant_connection_timeframe_watch',
        'controlador_tenant_connection_timeframe_results',
        'controlador_tenant_connection_notification_outbox',
        'controlador_market_timeframe_watch_v2',
        'controlador_market_timeframe_results_v2',
        'controlador_tenant_news_evidence',
        'controlador_tenant_market_snapshots',
        'controlador_tenant_strategy_experiment_locks',
        'controlador_tenant_strategy_trials',
        'controlador_tenant_strategy_robustness_assessments',
        'controlador_tenant_operation_learning_locks',
        'controlador_tenant_operation_learning'
    ];
BEGIN
    FOREACH table_name IN ARRAY tenant_subject_tables LOOP
        IF to_regclass(format('public.%I', table_name)) IS NULL THEN
            RAISE EXCEPTION 'required tenant table public.% is missing', table_name;
        END IF;
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', table_name);
        EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY', table_name);
        EXECUTE format('DROP POLICY IF EXISTS tenant_subject_isolation ON public.%I', table_name);
        EXECUTE format(
            'CREATE POLICY tenant_subject_isolation ON public.%I USING ' ||
            '(tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) ' ||
            'WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
            table_name
        );
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON public.%I TO controlador_app', table_name);
    END LOOP;
END
$$;

-- Assistant conversations: legacy owner hashes are retained for audit/compatibility,
-- but rows without an explicit verified tenant+subject binding remain invisible.
ALTER TABLE public.controlador_assistant_conversations
    ADD COLUMN IF NOT EXISTS tenant_id TEXT,
    ADD COLUMN IF NOT EXISTS subject_id TEXT;
ALTER TABLE public.controlador_assistant_messages
    ADD COLUMN IF NOT EXISTS tenant_id TEXT,
    ADD COLUMN IF NOT EXISTS subject_id TEXT;

ALTER TABLE public.controlador_assistant_conversations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.controlador_assistant_conversations FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS assistant_conversation_owner_isolation ON public.controlador_assistant_conversations;
CREATE POLICY assistant_conversation_owner_isolation
ON public.controlador_assistant_conversations
USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())
WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id());

ALTER TABLE public.controlador_assistant_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.controlador_assistant_messages FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS assistant_message_owner_isolation ON public.controlador_assistant_messages;
CREATE POLICY assistant_message_owner_isolation
ON public.controlador_assistant_messages
USING (
    tenant_id = security.current_tenant_id()
    AND subject_id = security.current_subject_id()
    AND EXISTS (
        SELECT 1 FROM public.controlador_assistant_conversations c
        WHERE c.id = conversation_id
          AND c.tenant_id = security.current_tenant_id()
          AND c.subject_id = security.current_subject_id()
    )
)
WITH CHECK (
    tenant_id = security.current_tenant_id()
    AND subject_id = security.current_subject_id()
    AND EXISTS (
        SELECT 1 FROM public.controlador_assistant_conversations c
        WHERE c.id = conversation_id
          AND c.tenant_id = security.current_tenant_id()
          AND c.subject_id = security.current_subject_id()
    )
);
GRANT SELECT, INSERT, UPDATE, DELETE ON public.controlador_assistant_conversations,
    public.controlador_assistant_messages TO controlador_app;
GRANT USAGE, SELECT ON SEQUENCE public.controlador_assistant_messages_id_seq TO controlador_app;

-- Fiscal owner_id values are not assumed to equal OIDC subjects. An explicit,
-- operator-provisioned binding is mandatory. Unmapped legacy rows stay inaccessible.
CREATE TABLE IF NOT EXISTS public.controlador_fiscal_owner_bindings (
    owner_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (tenant_id, subject_id, owner_id)
);
REVOKE ALL ON public.controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app,
    controlador_identity_reader, controlador_worker;


CREATE OR REPLACE FUNCTION security.ensure_fiscal_owner_binding()
RETURNS TEXT
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, security
AS $function$
DECLARE claims JSONB := security.current_tenant_claims();
    computed_owner TEXT;
    bound_tenant TEXT;
    bound_subject TEXT;
BEGIN
    IF claims IS NULL THEN RETURN NULL; END IF;
    computed_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                (claims->>'tenant_id') || ':subject:' || (claims->>'subject_id'),
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );

    -- Never adopt an unbound legacy owner_id. Existing rows need a reviewed,
    -- explicit owner mapping; a new binding is allowed only for an empty owner.
    IF EXISTS (SELECT 1 FROM public.controlador_fiscal_reserve_settings WHERE owner_id=computed_owner)
       OR EXISTS (SELECT 1 FROM public.controlador_fiscal_reserve_entries WHERE owner_id=computed_owner)
       OR EXISTS (SELECT 1 FROM public.controlador_fiscal_reserve_pending_foreign WHERE owner_id=computed_owner)
       OR EXISTS (SELECT 1 FROM public.controlador_fiscal_pending_reviews WHERE owner_id=computed_owner)
       OR EXISTS (SELECT 1 FROM public.controlador_fiscal_reserve_pending_domestic WHERE owner_id=computed_owner)
       OR EXISTS (SELECT 1 FROM public.controlador_fiscal_domestic_pending_reviews WHERE owner_id=computed_owner) THEN
        SELECT tenant_id, subject_id INTO bound_tenant, bound_subject
        FROM public.controlador_fiscal_owner_bindings WHERE owner_id=computed_owner;
        IF bound_tenant IS DISTINCT FROM claims->>'tenant_id'
           OR bound_subject IS DISTINCT FROM claims->>'subject_id' THEN
            RETURN NULL;
        END IF;
    ELSE
        INSERT INTO public.controlador_fiscal_owner_bindings(owner_id, tenant_id, subject_id)
        VALUES (computed_owner, claims->>'tenant_id', claims->>'subject_id')
        ON CONFLICT (owner_id) DO NOTHING;
    END IF;

    SELECT tenant_id, subject_id INTO bound_tenant, bound_subject
    FROM public.controlador_fiscal_owner_bindings WHERE owner_id=computed_owner;
    IF bound_tenant IS DISTINCT FROM claims->>'tenant_id'
       OR bound_subject IS DISTINCT FROM claims->>'subject_id' THEN
        RETURN NULL;
    END IF;
    RETURN computed_owner;
END
$function$;
REVOKE ALL ON FUNCTION security.ensure_fiscal_owner_binding() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION security.ensure_fiscal_owner_binding() TO controlador_app;

CREATE OR REPLACE FUNCTION security.fiscal_owner_matches(requested_owner_id TEXT)
RETURNS BOOLEAN
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, security
AS $function$
    SELECT EXISTS (
        SELECT 1 FROM public.controlador_fiscal_owner_bindings b
        WHERE b.owner_id = requested_owner_id
          AND b.tenant_id = security.current_tenant_id()
          AND b.subject_id = security.current_subject_id()
    )
$function$;
REVOKE ALL ON FUNCTION security.fiscal_owner_matches(TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION security.fiscal_owner_matches(TEXT) TO controlador_app;

DO $
DECLARE table_name TEXT;
    fiscal_tables TEXT[] := ARRAY[
        'controlador_fiscal_reserve_settings',
        'controlador_fiscal_reserve_entries',
        'controlador_fiscal_reserve_pending_foreign',
        'controlador_fiscal_pending_reviews',
        'controlador_fiscal_reserve_pending_domestic',
        'controlador_fiscal_domestic_pending_reviews'
    ];
BEGIN
    FOREACH table_name IN ARRAY fiscal_tables LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', table_name);
        EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY', table_name);
        EXECUTE format('DROP POLICY IF EXISTS fiscal_owner_binding_isolation ON public.%I', table_name);
        EXECUTE format(
            'CREATE POLICY fiscal_owner_binding_isolation ON public.%I ' ||
            'USING (security.fiscal_owner_matches(owner_id)) ' ||
            'WITH CHECK (security.fiscal_owner_matches(owner_id))',
            table_name
        );
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON public.%I TO controlador_app', table_name);
    END LOOP;
END
$$;


-- A no-login BYPASSRLS owner is confined to one SECURITY DEFINER scheduler
-- function. The login worker role itself has no BYPASSRLS and no table grants.
GRANT USAGE, CREATE ON SCHEMA security TO controlador_worker_broker;
GRANT SELECT ON public.controlador_tenant_connection_timeframe_watch,
    public.controlador_market_timeframe_watch_v2 TO controlador_worker_broker;

CREATE OR REPLACE FUNCTION security.list_active_timeframe_watches(watch_kind TEXT)
RETURNS TABLE(
    tenant_id TEXT, subject_id TEXT, connection_id TEXT, symbol TEXT,
    timeframe TEXT, last_processed_candle TEXT, last_signal TEXT
)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, security
AS $function$
BEGIN
    IF watch_kind = 'account' THEN
        RETURN QUERY
        SELECT w.tenant_id, w.subject_id, w.connection_id, w.symbol, w.timeframe,
               w.last_processed_candle, w.last_signal
        FROM public.controlador_tenant_connection_timeframe_watch w
        WHERE w.enabled = 1
        ORDER BY w.tenant_id, w.subject_id, w.connection_id, w.symbol, w.timeframe;
    ELSIF watch_kind = 'market' THEN
        RETURN QUERY
        SELECT w.tenant_id, w.subject_id, ''::TEXT, w.symbol, w.timeframe,
               w.last_processed_candle, w.last_signal
        FROM public.controlador_market_timeframe_watch_v2 w
        WHERE w.enabled = 1
        ORDER BY w.tenant_id, w.subject_id, w.symbol, w.timeframe;
    ELSE
        RAISE EXCEPTION 'unsupported timeframe watch kind';
    END IF;
END
$function$;
ALTER FUNCTION security.list_active_timeframe_watches(TEXT) OWNER TO controlador_worker_broker;
REVOKE CREATE ON SCHEMA security FROM controlador_worker_broker;
REVOKE ALL ON FUNCTION security.list_active_timeframe_watches(TEXT) FROM PUBLIC;
GRANT USAGE ON SCHEMA security TO controlador_worker;
GRANT EXECUTE ON FUNCTION security.list_active_timeframe_watches(TEXT) TO controlador_worker;

-- The lease tables are not directly readable/writable by application roles.
-- SECURITY DEFINER functions namespace every lease by verified tenant+subject.
REVOKE ALL ON public.controlador_tenant_connection_timeframe_processing_lease,
    public.controlador_market_timeframe_processing_lease FROM PUBLIC, controlador_app,
    controlador_worker;

CREATE OR REPLACE FUNCTION security.acquire_tenant_lease(
    target_table TEXT, lease_key TEXT, owner_token TEXT, ttl_seconds INTEGER
) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, security
AS $function$
DECLARE claims JSONB := security.current_tenant_claims();
    namespaced_key TEXT;
    changed INTEGER;
BEGIN
    IF claims IS NULL OR target_table NOT IN (
        'controlador_tenant_connection_timeframe_processing_lease',
        'controlador_market_timeframe_processing_lease'
    ) OR lease_key IS NULL OR length(lease_key) NOT BETWEEN 1 AND 512
      OR owner_token IS NULL OR length(owner_token) NOT BETWEEN 1 AND 256
      OR ttl_seconds NOT BETWEEN 1 AND 3600 THEN
        RETURN FALSE;
    END IF;
    namespaced_key := claims->>'tenant_id' || chr(31) || claims->>'subject_id' || chr(31) || lease_key;
    IF target_table = 'controlador_tenant_connection_timeframe_processing_lease' THEN
        INSERT INTO public.controlador_tenant_connection_timeframe_processing_lease
            (lease_key, owner_token, expires_at)
        VALUES (namespaced_key, owner_token, extract(epoch FROM clock_timestamp()) + ttl_seconds)
        ON CONFLICT (lease_key) DO UPDATE
        SET owner_token=EXCLUDED.owner_token, expires_at=EXCLUDED.expires_at
        WHERE public.controlador_tenant_connection_timeframe_processing_lease.expires_at
            <= extract(epoch FROM clock_timestamp());
        GET DIAGNOSTICS changed = ROW_COUNT;
    ELSE
        INSERT INTO public.controlador_market_timeframe_processing_lease
            (lease_key, owner_token, expires_at)
        VALUES (namespaced_key, owner_token, extract(epoch FROM clock_timestamp()) + ttl_seconds)
        ON CONFLICT (lease_key) DO UPDATE
        SET owner_token=EXCLUDED.owner_token, expires_at=EXCLUDED.expires_at
        WHERE public.controlador_market_timeframe_processing_lease.expires_at
            <= extract(epoch FROM clock_timestamp());
        GET DIAGNOSTICS changed = ROW_COUNT;
    END IF;
    RETURN changed = 1;
END
$function$;

CREATE OR REPLACE FUNCTION security.release_tenant_lease(
    target_table TEXT, lease_key TEXT, requested_owner_token TEXT
) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, security
AS $function$
DECLARE claims JSONB := security.current_tenant_claims();
    namespaced_key TEXT;
    changed INTEGER;
BEGIN
    IF claims IS NULL OR target_table NOT IN (
        'controlador_tenant_connection_timeframe_processing_lease',
        'controlador_market_timeframe_processing_lease'
    ) OR lease_key IS NULL OR length(lease_key) NOT BETWEEN 1 AND 512
      OR requested_owner_token IS NULL OR length(requested_owner_token) NOT BETWEEN 1 AND 256 THEN
        RETURN FALSE;
    END IF;
    namespaced_key := claims->>'tenant_id' || chr(31) || claims->>'subject_id' || chr(31) || lease_key;
    IF target_table = 'controlador_tenant_connection_timeframe_processing_lease' THEN
        DELETE FROM public.controlador_tenant_connection_timeframe_processing_lease
        WHERE lease_key=namespaced_key AND owner_token=requested_owner_token;
        GET DIAGNOSTICS changed = ROW_COUNT;
    ELSE
        DELETE FROM public.controlador_market_timeframe_processing_lease
        WHERE lease_key=namespaced_key AND owner_token=requested_owner_token;
        GET DIAGNOSTICS changed = ROW_COUNT;
    END IF;
    RETURN changed = 1;
END
$function$;

REVOKE ALL ON FUNCTION security.acquire_tenant_lease(TEXT,TEXT,TEXT,INTEGER) FROM PUBLIC;
REVOKE ALL ON FUNCTION security.release_tenant_lease(TEXT,TEXT,TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION security.acquire_tenant_lease(TEXT,TEXT,TEXT,INTEGER)
    TO controlador_app, controlador_worker;
GRANT EXECUTE ON FUNCTION security.release_tenant_lease(TEXT,TEXT,TEXT)
    TO controlador_app, controlador_worker;


CREATE OR REPLACE FUNCTION security.renew_tenant_lease(
    target_table TEXT, lease_key TEXT, requested_owner_token TEXT, ttl_seconds INTEGER
) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, security
AS $function$
DECLARE claims JSONB := security.current_tenant_claims();
    namespaced_key TEXT;
    changed INTEGER;
BEGIN
    IF claims IS NULL OR target_table NOT IN (
        'controlador_tenant_connection_timeframe_processing_lease',
        'controlador_market_timeframe_processing_lease'
    ) OR lease_key IS NULL OR length(lease_key) NOT BETWEEN 1 AND 512
      OR requested_owner_token IS NULL OR length(requested_owner_token) NOT BETWEEN 1 AND 256
      OR ttl_seconds NOT BETWEEN 1 AND 3600 THEN
        RETURN FALSE;
    END IF;
    namespaced_key := claims->>'tenant_id' || chr(31) || claims->>'subject_id' || chr(31) || lease_key;
    IF target_table = 'controlador_tenant_connection_timeframe_processing_lease' THEN
        UPDATE public.controlador_tenant_connection_timeframe_processing_lease
        SET expires_at=extract(epoch FROM clock_timestamp()) + ttl_seconds
        WHERE lease_key=namespaced_key AND owner_token=requested_owner_token
          AND expires_at>extract(epoch FROM clock_timestamp());
    ELSE
        UPDATE public.controlador_market_timeframe_processing_lease
        SET expires_at=extract(epoch FROM clock_timestamp()) + ttl_seconds
        WHERE lease_key=namespaced_key AND owner_token=requested_owner_token
          AND expires_at>extract(epoch FROM clock_timestamp());
    END IF;
    GET DIAGNOSTICS changed = ROW_COUNT;
    RETURN changed = 1;
END
$function$;

CREATE OR REPLACE FUNCTION security.owns_tenant_lease(
    target_table TEXT, lease_key TEXT, requested_owner_token TEXT
) RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, security
AS $function$
DECLARE claims JSONB := security.current_tenant_claims();
    namespaced_key TEXT;
BEGIN
    IF claims IS NULL OR target_table NOT IN (
        'controlador_tenant_connection_timeframe_processing_lease',
        'controlador_market_timeframe_processing_lease'
    ) OR lease_key IS NULL OR length(lease_key) NOT BETWEEN 1 AND 512
      OR requested_owner_token IS NULL OR length(requested_owner_token) NOT BETWEEN 1 AND 256 THEN
        RETURN FALSE;
    END IF;
    namespaced_key := claims->>'tenant_id' || chr(31) || claims->>'subject_id' || chr(31) || lease_key;
    IF target_table = 'controlador_tenant_connection_timeframe_processing_lease' THEN
        RETURN EXISTS (
            SELECT 1 FROM public.controlador_tenant_connection_timeframe_processing_lease
            WHERE lease_key=namespaced_key AND owner_token=requested_owner_token
              AND expires_at>extract(epoch FROM clock_timestamp())
        );
    END IF;
    RETURN EXISTS (
        SELECT 1 FROM public.controlador_market_timeframe_processing_lease
        WHERE lease_key=namespaced_key AND owner_token=requested_owner_token
          AND expires_at>extract(epoch FROM clock_timestamp())
    );
END
$function$;
REVOKE ALL ON FUNCTION security.renew_tenant_lease(TEXT,TEXT,TEXT,INTEGER) FROM PUBLIC;
REVOKE ALL ON FUNCTION security.owns_tenant_lease(TEXT,TEXT,TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION security.renew_tenant_lease(TEXT,TEXT,TEXT,INTEGER)
    TO controlador_app, controlador_worker;
GRANT EXECUTE ON FUNCTION security.owns_tenant_lease(TEXT,TEXT,TEXT)
    TO controlador_app, controlador_worker;

CREATE OR REPLACE FUNCTION security.is_active_membership(
    requested_issuer TEXT, requested_tenant TEXT, requested_subject TEXT
) RETURNS BOOLEAN
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, security
AS $function$
    SELECT EXISTS (
        SELECT 1
        FROM public.controlador_tenant_directory t
        JOIN public.controlador_tenant_memberships m
          ON m.issuer=t.issuer AND m.tenant_id=t.tenant_id
        WHERE t.issuer=requested_issuer AND t.tenant_id=requested_tenant
          AND m.subject_id=requested_subject
          AND t.status='ACTIVE' AND m.status='ACTIVE'
    )
$function$;
REVOKE ALL ON FUNCTION security.is_active_membership(TEXT,TEXT,TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION security.is_active_membership(TEXT,TEXT,TEXT)
    TO controlador_identity_reader;

-- Identity tables are control-plane only. Normal tenant app sessions cannot read
-- or mutate directory/membership/audit records.
REVOKE ALL ON public.controlador_tenant_directory,
    public.controlador_tenant_memberships,
    public.controlador_tenant_membership_audit
    FROM PUBLIC, controlador_app, controlador_worker;
REVOKE ALL ON public.controlador_tenant_directory,
    public.controlador_tenant_memberships,
    public.controlador_tenant_membership_audit FROM controlador_identity_reader;
GRANT SELECT, INSERT, UPDATE ON public.controlador_tenant_directory,
    public.controlador_tenant_memberships TO controlador_membership_admin;
GRANT INSERT ON public.controlador_tenant_membership_audit TO controlador_membership_admin;
GRANT USAGE, SELECT ON SEQUENCE public.controlador_tenant_membership_audit_audit_id_seq
    TO controlador_membership_admin;
REVOKE controlador_membership_admin FROM controlador_app, controlador_worker, controlador_identity_reader;

-- Shared calendar observations are intentionally global and read-only to app;
-- a separately provisioned ingestion principal owns the write path.
REVOKE ALL ON public.controlador_economic_calendar_observations
    FROM PUBLIC, controlador_app, controlador_worker;
GRANT SELECT ON public.controlador_economic_calendar_observations TO controlador_app;

-- App must not create objects or assume control-plane roles.
REVOKE CREATE ON SCHEMA public FROM controlador_app;
REVOKE controlador_rls_verifier, controlador_identity_reader FROM controlador_app;
