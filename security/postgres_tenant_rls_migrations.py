from __future__ import annotations

from security.postgres_schema_migrations import PostgresMigration


def postgres_tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Complete tenant + subject RLS boundary for the shared PostgreSQL schema.

    Provisioning rows in the assistant/fiscal owner-binding tables is an
    operator-controlled step. Background dispatch and tenant data processing
    use separate restricted worker roles and signed tenant assertions.
    """
    return (
        PostgresMigration(
            version=20,
            name="verified_tenant_subject_rls_and_role_separation",
            statements=(
                """
                CREATE SCHEMA IF NOT EXISTS security
                """,
                """
                REVOKE CREATE ON SCHEMA security FROM PUBLIC
                """,
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_app') THEN
                        CREATE ROLE controlador_app NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_rls_verifier') THEN
                        CREATE ROLE controlador_rls_verifier NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_identity_reader') THEN
                        CREATE ROLE controlador_identity_reader NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_membership_admin') THEN
                        CREATE ROLE controlador_membership_admin NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_audit_reader') THEN
                        CREATE ROLE controlador_audit_reader NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_calendar_ingester') THEN
                        CREATE ROLE controlador_calendar_ingester NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_tenant_provisioner') THEN
                        CREATE ROLE controlador_tenant_provisioner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_background_worker') THEN
                        CREATE ROLE controlador_background_worker NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_timeframe_worker_data') THEN
                        CREATE ROLE controlador_timeframe_worker_data NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
                    END IF;
                END
                $$
                """,
                """
                DO $$
                DECLARE role_name TEXT;
                DECLARE role_row RECORD;
                BEGIN
                    FOREACH role_name IN ARRAY ARRAY[
                        'controlador_app',
                        'controlador_rls_verifier',
                        'controlador_identity_reader',
                        'controlador_membership_admin',
                        'controlador_audit_reader',
                        'controlador_calendar_ingester',
                        'controlador_tenant_provisioner',
                        'controlador_background_worker',
                        'controlador_timeframe_worker_data'
                    ] LOOP
                        SELECT rolsuper, rolbypassrls INTO role_row
                        FROM pg_roles WHERE rolname = role_name;
                        IF role_row.rolsuper OR role_row.rolbypassrls THEN
                            RAISE EXCEPTION 'unsafe PostgreSQL role attributes for %', role_name;
                        END IF;
                    END LOOP;
                    IF current_user = 'controlador_app' THEN
                        RAISE EXCEPTION 'tenant RLS migration must not run as the application role';
                    END IF;
                END
                $$
                """,
                """
                CREATE SCHEMA IF NOT EXISTS extensions
                """,
                """
                CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA extensions
                """,
                """
                GRANT USAGE ON SCHEMA extensions TO controlador_rls_verifier
                """,
                """
                GRANT EXECUTE ON FUNCTION extensions.hmac(BYTEA, BYTEA, TEXT) TO controlador_rls_verifier
                """,
                """
                DO $$
                DECLARE extension_schema TEXT;
                BEGIN
                    SELECT namespace.nspname INTO extension_schema
                    FROM pg_extension AS extension
                    JOIN pg_namespace AS namespace ON namespace.oid = extension.extnamespace
                    WHERE extension.extname = 'pgcrypto';
                    IF extension_schema IS DISTINCT FROM 'extensions' THEN
                        RAISE EXCEPTION 'pgcrypto must be installed in the Supabase-compatible extensions schema';
                    END IF;
                END
                $$
                """,
                """
                CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
                    key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
                    secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
                    issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
                    active BOOLEAN NOT NULL DEFAULT TRUE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """,
                """
                REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app
                """,
                """
                GRANT USAGE ON SCHEMA security TO controlador_rls_verifier
                """,
                """
                GRANT SELECT ON security.rls_signing_keys TO controlador_rls_verifier
                """,
                """
                CREATE OR REPLACE FUNCTION security.bytea_equal_full_scan(left_value BYTEA, right_value BYTEA)
                RETURNS BOOLEAN
                LANGUAGE plpgsql
                IMMUTABLE
                STRICT
                SET search_path = pg_catalog
                AS $function$
                DECLARE
                    difference INTEGER := 0;
                    index_value INTEGER;
                BEGIN
                    IF octet_length(left_value) <> octet_length(right_value) THEN
                        RETURN FALSE;
                    END IF;
                    FOR index_value IN 0..octet_length(left_value) - 1 LOOP
                        difference := difference | (get_byte(left_value, index_value) # get_byte(right_value, index_value));
                    END LOOP;
                    RETURN difference = 0;
                END
                $function$
                """,
                """
                ALTER FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) OWNER TO controlador_rls_verifier
                """,
                """
                REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC
                """,
                """
                GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier
                """,
                """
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
                    now_epoch BIGINT;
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
                    IF jsonb_typeof(claims) IS DISTINCT FROM 'object' THEN
                        RETURN NULL;
                    END IF;
                    SELECT secret, issuer INTO signing_secret, trusted_issuer
                    FROM security.rls_signing_keys
                    WHERE key_id = claims->>'kid' AND active = TRUE;
                    IF signing_secret IS NULL THEN
                        RETURN NULL;
                    END IF;
                    expected_signature := extensions.hmac(convert_to(payload_part, 'UTF8'), signing_secret, 'sha256');
                    supplied_signature := decode(signature_part, 'hex');
                    IF NOT security.bytea_equal_full_scan(expected_signature, supplied_signature) THEN
                        RETURN NULL;
                    END IF;
                    now_epoch := extract(epoch FROM statement_timestamp())::BIGINT;
                    IF claims->>'aud' IS DISTINCT FROM 'controlador-postgres-rls'
                       OR claims->>'iss' IS DISTINCT FROM trusted_issuer
                       OR claims->>'sub' IS NULL OR claims->>'sub' = ''
                       OR length(claims->>'sub') > 512
                       OR claims->>'tenant_id' IS NULL OR claims->>'tenant_id' = ''
                       OR length(claims->>'tenant_id') > 255
                       OR claims->>'exp' IS NULL OR (claims->>'exp') !~ '^[0-9]{1,12}$'
                       OR claims->>'iat' IS NULL OR (claims->>'iat') !~ '^[0-9]{1,12}$'
                       OR (claims->>'exp')::BIGINT <= now_epoch
                       OR (claims->>'iat')::BIGINT > now_epoch + 5
                       OR (claims->>'iat')::BIGINT < now_epoch - 300
                       OR (claims->>'exp')::BIGINT <= (claims->>'iat')::BIGINT
                       OR (claims->>'exp')::BIGINT - (claims->>'iat')::BIGINT > 300 THEN
                        RETURN NULL;
                    END IF;
                    RETURN claims;
                EXCEPTION WHEN OTHERS THEN
                    RETURN NULL;
                END
                $function$
                """,
                """
                ALTER FUNCTION security.current_tenant_claims() OWNER TO controlador_rls_verifier
                """,
                """
                REVOKE ALL ON FUNCTION security.current_tenant_claims() FROM PUBLIC
                """,
                """
                GRANT EXECUTE ON FUNCTION security.current_tenant_claims() TO controlador_rls_verifier
                """,
                """
                CREATE OR REPLACE FUNCTION security.current_tenant_id()
                RETURNS TEXT
                LANGUAGE SQL
                STABLE
                SECURITY DEFINER
                SET search_path = pg_catalog, security
                AS $function$ SELECT security.current_tenant_claims()->>'tenant_id' $function$
                """,
                """
                ALTER FUNCTION security.current_tenant_id() OWNER TO controlador_rls_verifier
                """,
                """
                REVOKE ALL ON FUNCTION security.current_tenant_id() FROM PUBLIC
                """,
                """
                GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app
                """,
                """
                CREATE OR REPLACE FUNCTION security.current_subject_id()
                RETURNS TEXT
                LANGUAGE SQL
                STABLE
                SECURITY DEFINER
                SET search_path = pg_catalog, security
                AS $function$ SELECT security.current_tenant_claims()->>'sub' $function$
                """,
                """
                ALTER FUNCTION security.current_subject_id() OWNER TO controlador_rls_verifier
                """,
                """
                REVOKE ALL ON FUNCTION security.current_subject_id() FROM PUBLIC
                """,
                """
                GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app
                """,
                """
                CREATE OR REPLACE FUNCTION security.current_issuer()
                RETURNS TEXT
                LANGUAGE SQL
                STABLE
                SECURITY DEFINER
                SET search_path = pg_catalog, security
                AS $function$ SELECT security.current_tenant_claims()->>'iss' $function$
                """,
                """
                ALTER FUNCTION security.current_issuer() OWNER TO controlador_rls_verifier
                """,
                """
                REVOKE ALL ON FUNCTION security.current_issuer() FROM PUBLIC
                """,
                """
                GRANT EXECUTE ON FUNCTION security.current_issuer() TO controlador_app
                """,
                """
                CREATE OR REPLACE FUNCTION security.issue_worker_assertion(
                    tenant_value TEXT,
                    subject_value TEXT,
                    task_value TEXT
                )
                RETURNS TEXT
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog, security
                AS $function$
                DECLARE
                    signing_secret BYTEA;
                    claims JSONB;
                    payload_part TEXT;
                    signature_part TEXT;
                    issued_at BIGINT;
                BEGIN
                    IF tenant_value IS NULL OR tenant_value = '' OR length(tenant_value) > 255
                       OR subject_value IS NULL OR subject_value = '' OR length(subject_value) > 512
                       OR task_value IS NULL OR task_value = '' OR length(task_value) > 512 THEN
                        RAISE EXCEPTION 'invalid worker assertion scope';
                    END IF;
                    SELECT secret INTO signing_secret
                    FROM security.rls_signing_keys
                    WHERE key_id = 'controlador-worker-v1'
                      AND issuer = 'urn:controlador:worker'
                      AND active = TRUE;
                    IF signing_secret IS NULL THEN
                        RAISE EXCEPTION 'worker assertion signing key is not provisioned';
                    END IF;
                    issued_at := extract(epoch FROM statement_timestamp())::BIGINT;
                    claims := jsonb_build_object(
                        'aud', 'controlador-postgres-rls',
                        'exp', issued_at + 300,
                        'iat', issued_at,
                        'iss', 'urn:controlador:worker',
                        'kid', 'controlador-worker-v1',
                        'sub', subject_value,
                        'tenant_id', tenant_value,
                        'task_id', task_value,
                        'token_use', 'worker'
                    );
                    payload_part := rtrim(
                        translate(
                            replace(encode(convert_to(claims::TEXT, 'UTF8'), 'base64'), chr(10), ''),
                            '+/', '-_'
                        ),
                        '='
                    );
                    signature_part := encode(
                        extensions.hmac(convert_to(payload_part, 'UTF8'), signing_secret, 'sha256'),
                        'hex'
                    );
                    RETURN payload_part || '.' || signature_part;
                END
                $function$
                """,
                """
                ALTER FUNCTION security.issue_worker_assertion(TEXT, TEXT, TEXT) OWNER TO controlador_rls_verifier
                """,
                """
                REVOKE ALL ON FUNCTION security.issue_worker_assertion(TEXT, TEXT, TEXT) FROM PUBLIC
                """,
                """
                GRANT EXECUTE ON FUNCTION security.issue_worker_assertion(TEXT, TEXT, TEXT) TO controlador_rls_verifier
                """,
                """
                CREATE TABLE IF NOT EXISTS security.assistant_owner_bindings (
                    owner TEXT PRIMARY KEY CHECK (length(owner) BETWEEN 1 AND 512),
                    issuer TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','REVOKED')),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS security.fiscal_owner_bindings (
                    owner_id TEXT PRIMARY KEY CHECK (length(owner_id) BETWEEN 1 AND 512),
                    issuer TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','REVOKED')),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """,
                """
                REVOKE ALL ON security.assistant_owner_bindings, security.fiscal_owner_bindings FROM PUBLIC, controlador_app
                """,
                """
                GRANT SELECT ON security.assistant_owner_bindings, security.fiscal_owner_bindings TO controlador_rls_verifier
                """,
                """
                GRANT SELECT, INSERT ON security.assistant_owner_bindings, security.fiscal_owner_bindings TO controlador_tenant_provisioner
                """,
                """
                GRANT UPDATE (status) ON security.assistant_owner_bindings, security.fiscal_owner_bindings TO controlador_tenant_provisioner
                """,
                """
                CREATE OR REPLACE FUNCTION security.reject_owner_binding_identity_change()
                RETURNS trigger
                LANGUAGE plpgsql
                SET search_path = pg_catalog
                AS $function$
                BEGIN
                    IF NEW.owner IS DISTINCT FROM OLD.owner
                       OR NEW.issuer IS DISTINCT FROM OLD.issuer
                       OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
                       OR NEW.subject_id IS DISTINCT FROM OLD.subject_id
                       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                        RAISE EXCEPTION 'owner binding identity is immutable; revoke and provision a new owner key';
                    END IF;
                    RETURN NEW;
                END
                $function$
                """,
                """
                CREATE OR REPLACE FUNCTION security.reject_fiscal_binding_identity_change()
                RETURNS trigger
                LANGUAGE plpgsql
                SET search_path = pg_catalog
                AS $function$
                BEGIN
                    IF NEW.owner_id IS DISTINCT FROM OLD.owner_id
                       OR NEW.issuer IS DISTINCT FROM OLD.issuer
                       OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
                       OR NEW.subject_id IS DISTINCT FROM OLD.subject_id
                       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
                        RAISE EXCEPTION 'fiscal owner binding identity is immutable; revoke and provision a new owner key';
                    END IF;
                    RETURN NEW;
                END
                $function$
                """,
                """
                DROP TRIGGER IF EXISTS trg_assistant_owner_binding_immutable ON security.assistant_owner_bindings
                """,
                """
                CREATE TRIGGER trg_assistant_owner_binding_immutable
                BEFORE UPDATE ON security.assistant_owner_bindings
                FOR EACH ROW EXECUTE FUNCTION security.reject_owner_binding_identity_change()
                """,
                """
                DROP TRIGGER IF EXISTS trg_fiscal_owner_binding_immutable ON security.fiscal_owner_bindings
                """,
                """
                CREATE TRIGGER trg_fiscal_owner_binding_immutable
                BEFORE UPDATE ON security.fiscal_owner_bindings
                FOR EACH ROW EXECUTE FUNCTION security.reject_fiscal_binding_identity_change()
                """,
                """
                CREATE OR REPLACE FUNCTION security.assistant_owner_is_current(owner_value TEXT)
                RETURNS BOOLEAN
                LANGUAGE SQL
                STABLE
                SECURITY DEFINER
                SET search_path = pg_catalog, security
                AS $function$
                    SELECT EXISTS (
                        SELECT 1 FROM security.assistant_owner_bindings AS binding
                        WHERE binding.owner = owner_value
                          AND binding.status = 'ACTIVE'
                          AND binding.issuer = security.current_tenant_claims()->>'iss'
                          AND binding.tenant_id = security.current_tenant_claims()->>'tenant_id'
                          AND binding.subject_id = security.current_tenant_claims()->>'sub'
                    )
                $function$
                """,
                """
                ALTER FUNCTION security.assistant_owner_is_current(TEXT) OWNER TO controlador_rls_verifier
                """,
                """
                REVOKE ALL ON FUNCTION security.assistant_owner_is_current(TEXT) FROM PUBLIC
                """,
                """
                GRANT EXECUTE ON FUNCTION security.assistant_owner_is_current(TEXT) TO controlador_app
                """,
                """
                CREATE OR REPLACE FUNCTION security.fiscal_owner_is_current(owner_value TEXT)
                RETURNS BOOLEAN
                LANGUAGE SQL
                STABLE
                SECURITY DEFINER
                SET search_path = pg_catalog, security
                AS $function$
                    SELECT EXISTS (
                        SELECT 1 FROM security.fiscal_owner_bindings AS binding
                        WHERE binding.owner_id = owner_value
                          AND binding.status = 'ACTIVE'
                          AND binding.issuer = security.current_tenant_claims()->>'iss'
                          AND binding.tenant_id = security.current_tenant_claims()->>'tenant_id'
                          AND binding.subject_id = security.current_tenant_claims()->>'sub'
                    )
                $function$
                """,
                """
                ALTER FUNCTION security.fiscal_owner_is_current(TEXT) OWNER TO controlador_rls_verifier
                """,
                """
                REVOKE ALL ON FUNCTION security.fiscal_owner_is_current(TEXT) FROM PUBLIC
                """,
                """
                GRANT EXECUTE ON FUNCTION security.fiscal_owner_is_current(TEXT) TO controlador_app
                """,
                """
                DO $$
                DECLARE table_name TEXT;
                DECLARE target_schema TEXT := current_schema();
                DECLARE tenant_tables TEXT[] := ARRAY[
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
                    FOREACH table_name IN ARRAY tenant_tables LOOP
                        EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, table_name);
                        EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, table_name);
                        EXECUTE format('DROP POLICY IF EXISTS tenant_subject_isolation ON %I.%I', target_schema, table_name);
                        EXECUTE format(
                            'CREATE POLICY tenant_subject_isolation ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
                            target_schema, table_name
                        );
                        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, table_name);
                    END LOOP;
                END
                $$
                """,
                """
                DO $$
                DECLARE target_schema TEXT := current_schema();
                DECLARE message_sequence TEXT;
                BEGIN
                    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, 'controlador_assistant_conversations');
                    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, 'controlador_assistant_conversations');
                    EXECUTE format('DROP POLICY IF EXISTS assistant_owner_isolation ON %I.%I', target_schema, 'controlador_assistant_conversations');
                    EXECUTE format(
                        'CREATE POLICY assistant_owner_isolation ON %I.%I USING (security.assistant_owner_is_current(owner)) WITH CHECK (security.assistant_owner_is_current(owner))',
                        target_schema, 'controlador_assistant_conversations'
                    );
                    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, 'controlador_assistant_conversations');

                    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, 'controlador_assistant_messages');
                    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, 'controlador_assistant_messages');
                    EXECUTE format('DROP POLICY IF EXISTS assistant_message_owner_isolation ON %I.%I', target_schema, 'controlador_assistant_messages');
                    EXECUTE format(
                        'CREATE POLICY assistant_message_owner_isolation ON %I.%I USING (EXISTS (SELECT 1 FROM %I.%I AS conversation WHERE conversation.id = conversation_id AND security.assistant_owner_is_current(conversation.owner))) WITH CHECK (EXISTS (SELECT 1 FROM %I.%I AS conversation WHERE conversation.id = conversation_id AND security.assistant_owner_is_current(conversation.owner)))',
                        target_schema, 'controlador_assistant_messages',
                        target_schema, 'controlador_assistant_conversations',
                        target_schema, 'controlador_assistant_conversations'
                    );
                    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, 'controlador_assistant_messages');
                    message_sequence := pg_get_serial_sequence(
                        format('%I.%I', target_schema, 'controlador_assistant_messages'), 'id'
                    );
                    IF message_sequence IS NOT NULL THEN
                        EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE %s TO controlador_app', message_sequence);
                    END IF;
                END
                $$
                """,
                """
                DO $$
                DECLARE table_name TEXT;
                DECLARE target_schema TEXT := current_schema();
                DECLARE fiscal_tables TEXT[] := ARRAY[
                    'controlador_fiscal_reserve_settings',
                    'controlador_fiscal_reserve_entries',
                    'controlador_fiscal_reserve_pending_foreign',
                    'controlador_fiscal_pending_reviews',
                    'controlador_fiscal_reserve_pending_domestic',
                    'controlador_fiscal_domestic_pending_reviews'
                ];
                BEGIN
                    FOREACH table_name IN ARRAY fiscal_tables LOOP
                        EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, table_name);
                        EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, table_name);
                        EXECUTE format('DROP POLICY IF EXISTS fiscal_owner_isolation ON %I.%I', target_schema, table_name);
                        EXECUTE format(
                            'CREATE POLICY fiscal_owner_isolation ON %I.%I USING (security.fiscal_owner_is_current(owner_id)) WITH CHECK (security.fiscal_owner_is_current(owner_id))',
                            target_schema, table_name
                        );
                        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, table_name);
                    END LOOP;
                END
                $$
                """,
                """
                DO $$
                DECLARE table_name TEXT;
                DECLARE target_schema TEXT := current_schema();
                BEGIN
                    FOREACH table_name IN ARRAY ARRAY[
                        'controlador_tenant_connection_timeframe_processing_lease',
                        'controlador_market_timeframe_processing_lease'
                    ] LOOP
                        EXECUTE format('ALTER TABLE %I.%I ADD COLUMN IF NOT EXISTS tenant_id TEXT', target_schema, table_name);
                        EXECUTE format('ALTER TABLE %I.%I ADD COLUMN IF NOT EXISTS subject_id TEXT', target_schema, table_name);
                        -- Legacy lease keys are JSON arrays beginning with tenant + subject.
                        -- Backfill those exact values; invalidate unparseable legacy keys
                        -- so they cannot permanently block a new scoped lease via PK conflict.
                        EXECUTE format(
                            'UPDATE %I.%I SET tenant_id = CASE WHEN pg_input_is_valid(lease_key, ''jsonb'') AND jsonb_typeof(lease_key::jsonb) = ''array'' THEN lease_key::jsonb ->> 0 ELSE NULL END, subject_id = CASE WHEN pg_input_is_valid(lease_key, ''jsonb'') AND jsonb_typeof(lease_key::jsonb) = ''array'' THEN lease_key::jsonb ->> 1 ELSE NULL END WHERE tenant_id IS NULL AND subject_id IS NULL',
                            target_schema, table_name
                        );
                        EXECUTE format(
                            'UPDATE %I.%I SET lease_key = ''legacy:'' || md5(lease_key || clock_timestamp()::text), expires_at = 0 WHERE tenant_id IS NULL OR subject_id IS NULL',
                            target_schema, table_name
                        );
                        EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, table_name);
                        EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, table_name);
                        EXECUTE format('DROP POLICY IF EXISTS tenant_subject_isolation ON %I.%I', target_schema, table_name);
                        EXECUTE format(
                            'CREATE POLICY tenant_subject_isolation ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
                            target_schema, table_name
                        );
                        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, table_name);
                    END LOOP;
                END
                $$
                """,
                """
                DO $$
                DECLARE
                    target_schema TEXT := current_schema();
                    table_name TEXT;
                BEGIN
                    -- The verifier role can read only the minimal dispatch columns
                    -- through a dedicated permissive policy. The worker login can
                    -- execute claim functions but cannot SELECT these tables.
                    FOREACH table_name IN ARRAY ARRAY[
                        'controlador_tenant_connection_timeframe_watch',
                        'controlador_market_timeframe_watch_v2',
                        'controlador_tenant_connection_notification_outbox'
                    ] LOOP
                        EXECUTE format('DROP POLICY IF EXISTS worker_claim_read ON %I.%I', target_schema, table_name);
                        EXECUTE format('CREATE POLICY worker_claim_read ON %I.%I FOR SELECT TO controlador_rls_verifier USING (TRUE)', target_schema, table_name);
                        EXECUTE format('GRANT SELECT ON %I.%I TO controlador_rls_verifier', target_schema, table_name);
                    END LOOP;

                    GRANT USAGE ON SCHEMA security TO controlador_rls_verifier, controlador_timeframe_worker_data;
                    EXECUTE format(
                        'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_identity_reader, controlador_membership_admin, controlador_audit_reader, controlador_calendar_ingester, controlador_tenant_provisioner, controlador_background_worker, controlador_timeframe_worker_data, controlador_rls_verifier',
                        target_schema
                    );
                    EXECUTE format('GRANT USAGE, CREATE ON SCHEMA %I TO controlador_rls_verifier', target_schema);
                    EXECUTE format('GRANT USAGE ON SCHEMA %I TO controlador_background_worker', target_schema);

                    EXECUTE format($ddl$
                        CREATE OR REPLACE FUNCTION %I.controlador_claim_tenant_connection_timeframe_work(p_limit INTEGER DEFAULT 200)
                        RETURNS TABLE(
                            tenant_id TEXT, subject_id TEXT, connection_id TEXT, symbol TEXT,
                            timeframe TEXT, last_processed_candle TEXT, last_signal TEXT,
                            tenant_assertion TEXT
                        )
                        LANGUAGE plpgsql
                        SECURITY DEFINER
                        SET search_path = pg_catalog, security, %I
                        AS $function$
                        BEGIN
                            IF NOT pg_has_role(session_user, 'controlador_background_worker', 'USAGE') THEN
                                RAISE EXCEPTION 'background worker role required';
                            END IF;
                            IF p_limit < 1 OR p_limit > 500 THEN
                                RAISE EXCEPTION 'invalid worker claim limit';
                            END IF;
                            PERFORM security.issue_worker_assertion('probe', 'probe', 'schema-readiness');
                            RETURN QUERY
                            SELECT watch.tenant_id, watch.subject_id, watch.connection_id,
                                   watch.symbol, watch.timeframe, watch.last_processed_candle,
                                   watch.last_signal,
                                   security.issue_worker_assertion(
                                       watch.tenant_id, watch.subject_id,
                                       'account:' || watch.connection_id || ':' || watch.symbol || ':' || watch.timeframe
                                   )
                            FROM controlador_tenant_connection_timeframe_watch AS watch
                            WHERE watch.enabled = 1
                            ORDER BY watch.tenant_id, watch.subject_id, watch.connection_id, watch.symbol, watch.timeframe
                            LIMIT p_limit;
                        END
                        $function$
                    $ddl$, target_schema, target_schema);
                    EXECUTE format('ALTER FUNCTION %I.controlador_claim_tenant_connection_timeframe_work(INTEGER) OWNER TO controlador_rls_verifier', target_schema);
                    EXECUTE format('REVOKE ALL ON FUNCTION %I.controlador_claim_tenant_connection_timeframe_work(INTEGER) FROM PUBLIC', target_schema);
                    EXECUTE format('GRANT EXECUTE ON FUNCTION %I.controlador_claim_tenant_connection_timeframe_work(INTEGER) TO controlador_background_worker', target_schema);

                    EXECUTE format($ddl$
                        CREATE OR REPLACE FUNCTION %I.controlador_claim_market_timeframe_work(p_limit INTEGER DEFAULT 200)
                        RETURNS TABLE(
                            tenant_id TEXT, subject_id TEXT, symbol TEXT, timeframe TEXT,
                            last_processed_candle TEXT, last_signal TEXT, tenant_assertion TEXT
                        )
                        LANGUAGE plpgsql
                        SECURITY DEFINER
                        SET search_path = pg_catalog, security, %I
                        AS $function$
                        BEGIN
                            IF NOT pg_has_role(session_user, 'controlador_background_worker', 'USAGE') THEN
                                RAISE EXCEPTION 'background worker role required';
                            END IF;
                            IF p_limit < 1 OR p_limit > 500 THEN
                                RAISE EXCEPTION 'invalid worker claim limit';
                            END IF;
                            PERFORM security.issue_worker_assertion('probe', 'probe', 'schema-readiness');
                            RETURN QUERY
                            SELECT watch.tenant_id, watch.subject_id, watch.symbol, watch.timeframe,
                                   watch.last_processed_candle, watch.last_signal,
                                   security.issue_worker_assertion(
                                       watch.tenant_id, watch.subject_id,
                                       'market:' || watch.symbol || ':' || watch.timeframe
                                   )
                            FROM controlador_market_timeframe_watch_v2 AS watch
                            WHERE watch.enabled = 1
                            ORDER BY watch.tenant_id, watch.subject_id, watch.symbol, watch.timeframe
                            LIMIT p_limit;
                        END
                        $function$
                    $ddl$, target_schema, target_schema);
                    EXECUTE format('ALTER FUNCTION %I.controlador_claim_market_timeframe_work(INTEGER) OWNER TO controlador_rls_verifier', target_schema);
                    EXECUTE format('REVOKE ALL ON FUNCTION %I.controlador_claim_market_timeframe_work(INTEGER) FROM PUBLIC', target_schema);
                    EXECUTE format('GRANT EXECUTE ON FUNCTION %I.controlador_claim_market_timeframe_work(INTEGER) TO controlador_background_worker', target_schema);

                    EXECUTE format($ddl$
                        CREATE OR REPLACE FUNCTION %I.controlador_claim_tenant_notification_owners(p_limit INTEGER DEFAULT 200)
                        RETURNS TABLE(tenant_id TEXT, subject_id TEXT, tenant_assertion TEXT)
                        LANGUAGE plpgsql
                        SECURITY DEFINER
                        SET search_path = pg_catalog, security, %I
                        AS $function$
                        BEGIN
                            IF NOT pg_has_role(session_user, 'controlador_background_worker', 'USAGE') THEN
                                RAISE EXCEPTION 'background worker role required';
                            END IF;
                            IF p_limit < 1 OR p_limit > 500 THEN
                                RAISE EXCEPTION 'invalid worker claim limit';
                            END IF;
                            PERFORM security.issue_worker_assertion('probe', 'probe', 'schema-readiness');
                            RETURN QUERY
                            SELECT DISTINCT outbox.tenant_id, outbox.subject_id,
                                   security.issue_worker_assertion(
                                       outbox.tenant_id, outbox.subject_id, 'notification-dispatch'
                                   )
                            FROM controlador_tenant_connection_notification_outbox AS outbox
                            WHERE outbox.delivered_at IS NULL AND outbox.dead_at IS NULL
                            ORDER BY outbox.tenant_id, outbox.subject_id
                            LIMIT p_limit;
                        END
                        $function$
                    $ddl$, target_schema, target_schema);
                    EXECUTE format('ALTER FUNCTION %I.controlador_claim_tenant_notification_owners(INTEGER) OWNER TO controlador_rls_verifier', target_schema);
                    EXECUTE format('REVOKE ALL ON FUNCTION %I.controlador_claim_tenant_notification_owners(INTEGER) FROM PUBLIC', target_schema);
                    EXECUTE format('GRANT EXECUTE ON FUNCTION %I.controlador_claim_tenant_notification_owners(INTEGER) TO controlador_background_worker', target_schema);

                    EXECUTE format('REVOKE CREATE ON SCHEMA %I FROM PUBLIC, controlador_app, controlador_background_worker, controlador_rls_verifier', target_schema);
                END
                $$
                """,
                """
                DO $$
                DECLARE target_schema TEXT := current_schema();
                BEGIN
                    EXECUTE format(
                        'GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I, %I.%I, %I.%I, %I.%I, %I.%I, %I.%I, %I.%I TO controlador_timeframe_worker_data',
                        target_schema, 'controlador_tenant_connection_timeframe_watch',
                        target_schema, 'controlador_tenant_connection_timeframe_results',
                        target_schema, 'controlador_market_timeframe_watch_v2',
                        target_schema, 'controlador_market_timeframe_results_v2',
                        target_schema, 'controlador_tenant_connection_notification_outbox',
                        target_schema, 'controlador_tenant_connection_timeframe_processing_lease',
                        target_schema, 'controlador_market_timeframe_processing_lease'
                    );
                    EXECUTE format(
                        'GRANT SELECT ON %I.%I, %I.%I, %I.%I TO controlador_timeframe_worker_data',
                        target_schema, 'controlador_tenant_state',
                        target_schema, 'controlador_tenant_oauth_tokens',
                        target_schema, 'controlador_tenant_mt5_relay_tokens'
                    );
                    EXECUTE format(
                        'GRANT SELECT, INSERT ON %I.%I, %I.%I, %I.%I TO controlador_timeframe_worker_data',
                        target_schema, 'controlador_tenant_signal_evidence',
                        target_schema, 'controlador_tenant_signal_outcomes',
                        target_schema, 'controlador_tenant_market_snapshots'
                    );
                    GRANT USAGE ON SCHEMA security TO controlador_timeframe_worker_data;
                    GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_timeframe_worker_data;
                    GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_timeframe_worker_data;
                    GRANT EXECUTE ON FUNCTION security.current_issuer() TO controlador_timeframe_worker_data;
                END
                $$
                """,
                """
                DO $$
                DECLARE target_schema TEXT := current_schema();
                BEGIN
                    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, 'controlador_economic_calendar_observations');
                    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, 'controlador_economic_calendar_observations');
                    EXECUTE format('DROP POLICY IF EXISTS economic_calendar_read ON %I.%I', target_schema, 'controlador_economic_calendar_observations');
                    EXECUTE format('CREATE POLICY economic_calendar_read ON %I.%I FOR SELECT TO controlador_app USING (TRUE)', target_schema, 'controlador_economic_calendar_observations');
                    EXECUTE format('DROP POLICY IF EXISTS economic_calendar_ingest ON %I.%I', target_schema, 'controlador_economic_calendar_observations');
                    EXECUTE format('CREATE POLICY economic_calendar_ingest ON %I.%I FOR INSERT TO controlador_calendar_ingester WITH CHECK (TRUE)', target_schema, 'controlador_economic_calendar_observations');
                    EXECUTE format('GRANT SELECT ON %I.%I TO controlador_app', target_schema, 'controlador_economic_calendar_observations');
                    EXECUTE format('GRANT INSERT ON %I.%I TO controlador_calendar_ingester', target_schema, 'controlador_economic_calendar_observations');
                END
                $$
                """,
                """
                DO $$
                DECLARE target_schema TEXT := current_schema();
                DECLARE audit_sequence TEXT;
                BEGIN
                    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, 'controlador_tenant_directory');
                    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, 'controlador_tenant_directory');
                    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, 'controlador_tenant_memberships');
                    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, 'controlador_tenant_memberships');
                    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, 'controlador_tenant_membership_audit');
                    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, 'controlador_tenant_membership_audit');

                    EXECUTE format('DROP POLICY IF EXISTS identity_reader_select ON %I.%I', target_schema, 'controlador_tenant_directory');
                    EXECUTE format('CREATE POLICY identity_reader_select ON %I.%I FOR SELECT TO controlador_identity_reader USING (TRUE)', target_schema, 'controlador_tenant_directory');
                    EXECUTE format('DROP POLICY IF EXISTS membership_admin_manage ON %I.%I', target_schema, 'controlador_tenant_directory');
                    EXECUTE format('CREATE POLICY membership_admin_manage ON %I.%I FOR ALL TO controlador_membership_admin USING (TRUE) WITH CHECK (TRUE)', target_schema, 'controlador_tenant_directory');

                    EXECUTE format('DROP POLICY IF EXISTS identity_membership_reader_select ON %I.%I', target_schema, 'controlador_tenant_memberships');
                    EXECUTE format('CREATE POLICY identity_membership_reader_select ON %I.%I FOR SELECT TO controlador_identity_reader USING (TRUE)', target_schema, 'controlador_tenant_memberships');
                    EXECUTE format('DROP POLICY IF EXISTS membership_admin_manage ON %I.%I', target_schema, 'controlador_tenant_memberships');
                    EXECUTE format('CREATE POLICY membership_admin_manage ON %I.%I FOR ALL TO controlador_membership_admin USING (TRUE) WITH CHECK (TRUE)', target_schema, 'controlador_tenant_memberships');

                    EXECUTE format('DROP POLICY IF EXISTS membership_audit_admin_insert ON %I.%I', target_schema, 'controlador_tenant_membership_audit');
                    EXECUTE format('CREATE POLICY membership_audit_admin_insert ON %I.%I FOR INSERT TO controlador_membership_admin WITH CHECK (TRUE)', target_schema, 'controlador_tenant_membership_audit');
                    EXECUTE format('DROP POLICY IF EXISTS membership_audit_reader_select ON %I.%I', target_schema, 'controlador_tenant_membership_audit');
                    EXECUTE format('CREATE POLICY membership_audit_reader_select ON %I.%I FOR SELECT TO controlador_audit_reader USING (TRUE)', target_schema, 'controlador_tenant_membership_audit');

                    EXECUTE format('REVOKE ALL ON %I.%I, %I.%I, %I.%I FROM PUBLIC, controlador_app',
                        target_schema, 'controlador_tenant_directory',
                        target_schema, 'controlador_tenant_memberships',
                        target_schema, 'controlador_tenant_membership_audit');
                    EXECUTE format('GRANT SELECT ON %I.%I, %I.%I TO controlador_identity_reader',
                        target_schema, 'controlador_tenant_directory',
                        target_schema, 'controlador_tenant_memberships');
                    EXECUTE format('GRANT SELECT, INSERT, UPDATE ON %I.%I, %I.%I TO controlador_membership_admin',
                        target_schema, 'controlador_tenant_directory',
                        target_schema, 'controlador_tenant_memberships');
                    EXECUTE format('GRANT INSERT ON %I.%I TO controlador_membership_admin', target_schema, 'controlador_tenant_membership_audit');
                    EXECUTE format('GRANT SELECT ON %I.%I TO controlador_audit_reader', target_schema, 'controlador_tenant_membership_audit');
                    audit_sequence := pg_get_serial_sequence(
                        format('%I.%I', target_schema, 'controlador_tenant_membership_audit'), 'audit_id'
                    );
                    IF audit_sequence IS NOT NULL THEN
                        EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE %s TO controlador_membership_admin', audit_sequence);
                    END IF;
                END
                $$
                """,
                """
                GRANT USAGE ON SCHEMA security TO controlador_app, controlador_tenant_provisioner, controlador_identity_reader, controlador_timeframe_worker_data
                """,
                """
                REVOKE CREATE ON SCHEMA security FROM PUBLIC, controlador_app, controlador_rls_verifier, controlador_identity_reader, controlador_membership_admin, controlador_audit_reader, controlador_calendar_ingester, controlador_tenant_provisioner, controlador_background_worker
                """,
                """
                DO $$
                DECLARE unsafe_owner TEXT;
                BEGIN
                    SELECT c.relname INTO unsafe_owner
                    FROM pg_class AS c
                    JOIN pg_namespace AS n ON n.oid = c.relnamespace
                    JOIN pg_roles AS r ON r.oid = c.relowner
                    WHERE n.nspname = current_schema()
                      AND c.relkind = 'r'
                      AND r.rolname = 'controlador_app'
                      AND c.relname LIKE 'controlador_%'
                    LIMIT 1;
                    IF unsafe_owner IS NOT NULL THEN
                        RAISE EXCEPTION 'application role owns protected table %', unsafe_owner;
                    END IF;
                END
                $$
                """,
            ),
        ),
        PostgresMigration(
            version=21,
            name="narrow_identity_membership_lookup",
            statements=(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_roles WHERE rolname='controlador_identity_verifier'
                    ) THEN
                        CREATE ROLE controlador_identity_verifier
                            NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
                    END IF;
                    IF EXISTS (
                        SELECT 1 FROM pg_roles
                        WHERE rolname='controlador_identity_verifier'
                          AND (rolsuper OR rolbypassrls OR rolcanlogin)
                    ) THEN
                        RAISE EXCEPTION 'identity verifier must be NOLOGIN, non-superuser and non-BYPASSRLS';
                    END IF;
                END
                $$
                """,
                """
                DO $$
                DECLARE target_schema TEXT := current_schema();
                BEGIN
                    EXECUTE format(
                        'GRANT USAGE ON SCHEMA %I TO controlador_identity_verifier, controlador_identity_reader',
                        target_schema
                    );
                    EXECUTE format(
                        'GRANT SELECT ON %I.%I, %I.%I TO controlador_identity_verifier',
                        target_schema, 'controlador_tenant_directory',
                        target_schema, 'controlador_tenant_memberships'
                    );
                    EXECUTE format(
                        'REVOKE SELECT ON %I.%I, %I.%I FROM controlador_identity_reader',
                        target_schema, 'controlador_tenant_directory',
                        target_schema, 'controlador_tenant_memberships'
                    );
                    EXECUTE format(
                        'DROP POLICY IF EXISTS identity_reader_select ON %I.%I',
                        target_schema, 'controlador_tenant_directory'
                    );
                    EXECUTE format(
                        'DROP POLICY IF EXISTS identity_membership_reader_select ON %I.%I',
                        target_schema, 'controlador_tenant_memberships'
                    );
                    EXECUTE format(
                        'DROP POLICY IF EXISTS identity_verifier_select ON %I.%I',
                        target_schema, 'controlador_tenant_directory'
                    );
                    EXECUTE format(
                        'CREATE POLICY identity_verifier_select ON %I.%I FOR SELECT TO controlador_identity_verifier USING (TRUE)',
                        target_schema, 'controlador_tenant_directory'
                    );
                    EXECUTE format(
                        'DROP POLICY IF EXISTS identity_verifier_select ON %I.%I',
                        target_schema, 'controlador_tenant_memberships'
                    );
                    EXECUTE format(
                        'CREATE POLICY identity_verifier_select ON %I.%I FOR SELECT TO controlador_identity_verifier USING (TRUE)',
                        target_schema, 'controlador_tenant_memberships'
                    );
                    EXECUTE format(
                        'CREATE OR REPLACE FUNCTION %I.is_active_membership(requested_issuer TEXT, requested_tenant TEXT, requested_subject TEXT) RETURNS BOOLEAN LANGUAGE SQL STABLE SECURITY DEFINER SET search_path = pg_catalog, %I AS $function$ SELECT EXISTS (SELECT 1 FROM %I.controlador_tenant_directory AS tenant JOIN %I.controlador_tenant_memberships AS member ON member.issuer=tenant.issuer AND member.tenant_id=tenant.tenant_id WHERE tenant.issuer=requested_issuer AND tenant.tenant_id=requested_tenant AND tenant.status=''ACTIVE'' AND member.subject_id=requested_subject AND member.status=''ACTIVE'') $function$',
                        target_schema, target_schema, target_schema, target_schema
                    );
                    EXECUTE format(
                        'ALTER FUNCTION %I.is_active_membership(TEXT, TEXT, TEXT) OWNER TO controlador_identity_verifier',
                        target_schema
                    );
                    EXECUTE format(
                        'REVOKE ALL ON FUNCTION %I.is_active_membership(TEXT, TEXT, TEXT) FROM PUBLIC',
                        target_schema
                    );
                    EXECUTE format(
                        'GRANT EXECUTE ON FUNCTION %I.is_active_membership(TEXT, TEXT, TEXT) TO controlador_identity_reader',
                        target_schema
                    );
                END
                $$
                """,
                """
                REVOKE controlador_identity_verifier FROM controlador_identity_reader
                """,
            ),
        ),
        PostgresMigration(
            version=31,
            name="revoke_mutation_privileges_from_append_only_ledgers",
            statements=(
                """
                DO $$
                DECLARE
                    target_schema TEXT := current_schema();
                    table_name TEXT;
                    runtime_roles TEXT[] := ARRAY[
                        'controlador_app',
                        'controlador_background_worker',
                        'controlador_timeframe_worker_data',
                        'controlador_calendar_ingester',
                        'controlador_audit_reader',
                        'controlador_identity_reader',
                        'controlador_membership_admin',
                        'controlador_tenant_provisioner',
                        'controlador_rls_verifier',
                        'controlador_identity_verifier'
                    ];
                    role_name TEXT;
                BEGIN
                    FOREACH table_name IN ARRAY ARRAY[
                        'controlador_tenant_strategy_trials',
                        'controlador_tenant_strategy_robustness_assessments',
                        'controlador_tenant_operation_learning',
                        'controlador_economic_calendar_observations'
                    ] LOOP
                        IF to_regclass(format('%I.%I', target_schema, table_name)) IS NULL THEN
                            RAISE EXCEPTION 'append-only ledger table is missing: %.%', target_schema, table_name;
                        END IF;
                        EXECUTE format(
                            'REVOKE TRUNCATE, UPDATE, DELETE ON TABLE %I.%I FROM PUBLIC',
                            target_schema, table_name
                        );
                        FOREACH role_name IN ARRAY runtime_roles LOOP
                            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
                                EXECUTE format(
                                    'REVOKE TRUNCATE, UPDATE, DELETE ON TABLE %I.%I FROM %I',
                                    target_schema, table_name, role_name
                                );
                            END IF;
                        END LOOP;
                    END LOOP;
                END
                $$
                """,
            ),
        ),
        PostgresMigration(
            version=32,
            name="reassert_private_security_function_execute_acl",
            statements=(
                "SET LOCAL ROLE controlador_rls_verifier",
                "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC, controlador_app, controlador_timeframe_worker_data",
                "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
                "REVOKE ALL ON FUNCTION security.current_tenant_claims() FROM PUBLIC, controlador_app, controlador_timeframe_worker_data",
                "GRANT EXECUTE ON FUNCTION security.current_tenant_claims() TO controlador_rls_verifier",
                "REVOKE ALL ON FUNCTION security.current_tenant_id() FROM PUBLIC, controlador_app, controlador_timeframe_worker_data",
                "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_timeframe_worker_data",
                "REVOKE ALL ON FUNCTION security.current_subject_id() FROM PUBLIC, controlador_app, controlador_timeframe_worker_data",
                "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_timeframe_worker_data",
                "REVOKE ALL ON FUNCTION security.current_issuer() FROM PUBLIC, controlador_app, controlador_timeframe_worker_data",
                "GRANT EXECUTE ON FUNCTION security.current_issuer() TO controlador_app, controlador_timeframe_worker_data",
                "REVOKE ALL ON FUNCTION security.issue_worker_assertion(TEXT, TEXT, TEXT) FROM PUBLIC, controlador_app, controlador_timeframe_worker_data",
                "GRANT EXECUTE ON FUNCTION security.issue_worker_assertion(TEXT, TEXT, TEXT) TO controlador_rls_verifier",
                "RESET ROLE",
            ),
        ),

        PostgresMigration(
            version=33,
            name="revoke_supabase_data_api_default_privileges",
            statements=(
                """
                DO $$
                DECLARE
                    target_schema TEXT := current_schema();
                    migration_owner TEXT := current_user;
                    migration_owner_oid OID := current_user::regrole;
                    role_name TEXT;
                    object_name TEXT;
                    function_signature TEXT;
                BEGIN
                    IF target_schema IS NULL OR target_schema = '' THEN
                        RAISE EXCEPTION 'Controlador schema migration requires a current schema';
                    END IF;

                    -- Revoke existing grants only from Controlador objects owned by
                    -- this migration role. Never modify unrelated Supabase objects or
                    -- objects owned by platform/security roles.
                    FOR object_name IN
                        SELECT c.relname
                        FROM pg_class AS c
                        JOIN pg_namespace AS n ON n.oid = c.relnamespace
                        WHERE n.nspname = target_schema
                          AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
                          AND c.relowner = migration_owner_oid
                          AND c.relname LIKE 'controlador!_%' ESCAPE '!'
                    LOOP
                        EXECUTE format(
                            'REVOKE ALL ON TABLE %I.%I FROM PUBLIC',
                            target_schema, object_name
                        );
                    END LOOP;

                    FOR object_name IN
                        SELECT c.relname
                        FROM pg_class AS c
                        JOIN pg_namespace AS n ON n.oid = c.relnamespace
                        WHERE n.nspname = target_schema
                          AND c.relkind = 'S'
                          AND c.relowner = migration_owner_oid
                          AND c.relname LIKE 'controlador!_%' ESCAPE '!'
                    LOOP
                        EXECUTE format(
                            'REVOKE ALL ON SEQUENCE %I.%I FROM PUBLIC',
                            target_schema, object_name
                        );
                    END LOOP;

                    FOREACH role_name IN ARRAY ARRAY[
                        'anon', 'authenticated', 'service_role'
                    ] LOOP
                        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
                            FOR object_name IN
                                SELECT c.relname
                                FROM pg_class AS c
                                JOIN pg_namespace AS n ON n.oid = c.relnamespace
                                WHERE n.nspname = target_schema
                                  AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
                                  AND c.relowner = migration_owner_oid
                                  AND c.relname LIKE 'controlador!_%' ESCAPE '!'
                            LOOP
                                EXECUTE format(
                                    'REVOKE ALL ON TABLE %I.%I FROM %I',
                                    target_schema, object_name, role_name
                                );
                            END LOOP;

                            FOR object_name IN
                                SELECT c.relname
                                FROM pg_class AS c
                                JOIN pg_namespace AS n ON n.oid = c.relnamespace
                                WHERE n.nspname = target_schema
                                  AND c.relkind = 'S'
                                  AND c.relowner = migration_owner_oid
                                  AND c.relname LIKE 'controlador!_%' ESCAPE '!'
                            LOOP
                                EXECUTE format(
                                    'REVOKE ALL ON SEQUENCE %I.%I FROM %I',
                                    target_schema, object_name, role_name
                                );
                            END LOOP;

                            FOR function_signature IN
                                SELECT format(
                                    '%I.%I(%s)',
                                    n.nspname,
                                    p.proname,
                                    pg_get_function_identity_arguments(p.oid)
                                )
                                FROM pg_proc AS p
                                JOIN pg_namespace AS n ON n.oid = p.pronamespace
                                WHERE n.nspname = target_schema
                                  AND p.proowner = migration_owner_oid
                                  AND p.proname LIKE 'controlador!_%' ESCAPE '!'
                            LOOP
                                EXECUTE format(
                                    'REVOKE EXECUTE ON FUNCTION %s FROM %I',
                                    function_signature, role_name
                                );
                            END LOOP;

                            EXECUTE format(
                                'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I REVOKE ALL ON TABLES FROM %I',
                                migration_owner, target_schema, role_name
                            );
                            EXECUTE format(
                                'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I REVOKE ALL ON SEQUENCES FROM %I',
                                migration_owner, target_schema, role_name
                            );
                            EXECUTE format(
                                'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I REVOKE EXECUTE ON FUNCTIONS FROM %I',
                                migration_owner, target_schema, role_name
                            );
                        END IF;
                    END LOOP;

                    FOR function_signature IN
                        SELECT format(
                            '%I.%I(%s)',
                            n.nspname,
                            p.proname,
                            pg_get_function_identity_arguments(p.oid)
                        )
                        FROM pg_proc AS p
                        JOIN pg_namespace AS n ON n.oid = p.pronamespace
                        WHERE n.nspname = target_schema
                          AND p.proowner = migration_owner_oid
                          AND p.proname LIKE 'controlador!_%' ESCAPE '!'
                    LOOP
                        EXECUTE format(
                            'REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC',
                            function_signature
                        );
                    END LOOP;

                    EXECUTE format(
                        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I REVOKE ALL ON TABLES FROM PUBLIC',
                        migration_owner, target_schema
                    );
                    EXECUTE format(
                        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I REVOKE ALL ON SEQUENCES FROM PUBLIC',
                        migration_owner, target_schema
                    );
                    EXECUTE format(
                        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA %I REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC',
                        migration_owner, target_schema
                    );
                    -- PostgreSQL grants EXECUTE to PUBLIC globally by default;
                    -- a schema-scoped revoke alone cannot cancel that grant.
                    EXECUTE format(
                        'ALTER DEFAULT PRIVILEGES FOR ROLE %I REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC',
                        migration_owner
                    );
                END
                $$
                """,
            ),
        ),
    )
