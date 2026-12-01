from __future__ import annotations

from security.postgres_schema_migrations import PostgresMigration


_TENANT_SUBJECT_TABLES = (
    "controlador_assistant_conversations",
    "controlador_assistant_messages",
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
    "controlador_tenant_connection_notification_outbox",
    "controlador_market_timeframe_watch_v2",
    "controlador_market_timeframe_results_v2",
    "controlador_tenant_news_evidence",
    "controlador_tenant_market_snapshots",
    "controlador_tenant_strategy_experiment_locks",
    "controlador_tenant_strategy_trials",
    "controlador_tenant_strategy_robustness_assessments",
    "controlador_tenant_operation_learning_locks",
    "controlador_tenant_operation_learning",
)

# These tables deliberately remain inaccessible to tenant-data sessions until
# their ownership/lease model is migrated and independently tested.
_FISCAL_OWNER_TABLES = (
    "controlador_fiscal_reserve_settings",
    "controlador_fiscal_reserve_entries",
    "controlador_fiscal_reserve_pending_foreign",
    "controlador_fiscal_pending_reviews",
    "controlador_fiscal_reserve_pending_domestic",
    "controlador_fiscal_domestic_pending_reviews",
)

_DENY_UNTIL_MODELLED_TABLES = (
    "controlador_tenant_connection_timeframe_processing_lease",
    "controlador_market_timeframe_processing_lease",
)


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject claims and schema-local deny-by-default RLS."""
    statements = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $rls$
        DECLARE ext_schema TEXT;
        BEGIN
            SELECT n.nspname INTO ext_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF ext_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in locked schema security';
            END IF;
        END
        $rls$
        """,
        """
        DO $rls$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='controlador_rls_verifier') THEN
                CREATE ROLE controlador_rls_verifier NOLOGIN NOSUPERUSER NOCREATEDB
                    NOCREATEROLE NOINHERIT NOBYPASSRLS;
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_roles
                WHERE rolname='controlador_rls_verifier'
                  AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
                       OR rolreplication OR rolbypassrls OR rolinherit)
            ) THEN
                RAISE EXCEPTION 'controlador_rls_verifier has unsafe role attributes';
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_auth_members m
                WHERE m.roleid=(SELECT oid FROM pg_roles WHERE rolname='controlador_rls_verifier')
                   OR m.member=(SELECT oid FROM pg_roles WHERE rolname='controlador_rls_verifier')
            ) THEN
                RAISE EXCEPTION 'controlador_rls_verifier must not participate in role memberships';
            END IF;
        END
        $rls$
        """,
        """
        DO $rls$
        DECLARE role_name TEXT;
        BEGIN
            FOREACH role_name IN ARRAY ARRAY[
                'controlador_identity_reader',
                'controlador_membership_admin',
                'controlador_audit_reader'
            ] LOOP
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname=role_name) THEN
                    EXECUTE format(
                        'CREATE ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS',
                        role_name
                    );
                END IF;
                IF EXISTS (
                    SELECT 1 FROM pg_roles
                    WHERE rolname=role_name
                      AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
                           OR rolreplication OR rolbypassrls OR rolinherit)
                ) THEN
                    RAISE EXCEPTION 'security role % has unsafe attributes', role_name;
                END IF;
            END LOOP;
        END
        $rls$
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
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC",
        "GRANT USAGE ON SCHEMA security TO controlador_rls_verifier",
        "GRANT SELECT ON security.rls_signing_keys TO controlador_rls_verifier",
        """
        CREATE OR REPLACE FUNCTION security.bytea_equal_full_scan(left_value BYTEA, right_value BYTEA)
        RETURNS BOOLEAN
        LANGUAGE plpgsql IMMUTABLE STRICT SET search_path=pg_catalog
        AS $function$
        DECLARE difference INTEGER := 0; index_value INTEGER;
        BEGIN
            IF octet_length(left_value) <> octet_length(right_value) THEN RETURN FALSE; END IF;
            FOR index_value IN 0..octet_length(left_value)-1 LOOP
                difference := difference | (get_byte(left_value,index_value) # get_byte(right_value,index_value));
            END LOOP;
            RETURN difference=0;
        END
        $function$
        """,
        """
        CREATE OR REPLACE FUNCTION security.current_tenant_claims()
        RETURNS TABLE(tenant_id TEXT, subject_id TEXT)
        LANGUAGE plpgsql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,security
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
            token_tenant TEXT;
            token_subject TEXT;
            issued BIGINT;
            expires BIGINT;
            now_epoch BIGINT;
        BEGIN
            assertion := current_setting('app.tenant_assertion', TRUE);
            IF assertion IS NULL OR length(assertion)>8192
               OR length(assertion)-length(replace(assertion,'.',''))<>1 THEN RETURN; END IF;
            payload_part := split_part(assertion,'.',1);
            signature_part := split_part(assertion,'.',2);
            IF payload_part='' OR signature_part !~ '^[0-9a-f]{64}$' THEN RETURN; END IF;
            payload_bytes := decode(
                translate(payload_part,'-_','+/') ||
                repeat('=',(4-length(payload_part)%4)%4),
                'base64'
            );
            claims := convert_from(payload_bytes,'UTF8')::JSONB;
            SELECT k.secret,k.issuer INTO signing_secret,trusted_issuer
            FROM security.rls_signing_keys k
            WHERE k.key_id=claims->>'kid' AND k.active=TRUE;
            IF signing_secret IS NULL THEN RETURN; END IF;
            expected_signature := security.hmac(convert_to(payload_part,'UTF8'),signing_secret,'sha256');
            supplied_signature := decode(signature_part,'hex');
            IF NOT security.bytea_equal_full_scan(expected_signature,supplied_signature) THEN RETURN; END IF;
            IF claims->>'aud' IS DISTINCT FROM 'controlador-postgres-rls'
               OR claims->>'iss' IS DISTINCT FROM trusted_issuer
               OR claims->>'sub' IS NULL OR claims->>'sub'=''
               OR claims->>'tenant_id' IS NULL OR claims->>'tenant_id'=''
               OR length(claims->>'tenant_id')>255 OR length(claims->>'sub')>512
               OR (claims->>'iat') IS NULL OR (claims->>'iat') !~ '^[0-9]{1,12}$'
               OR (claims->>'exp') IS NULL OR (claims->>'exp') !~ '^[0-9]{1,12}$' THEN RETURN; END IF;
            issued := (claims->>'iat')::BIGINT;
            expires := (claims->>'exp')::BIGINT;
            now_epoch := extract(epoch FROM statement_timestamp())::BIGINT;
            IF issued>now_epoch+5 OR issued<now_epoch-300
               OR expires<=now_epoch OR expires<=issued OR expires-issued>300 THEN RETURN; END IF;
            tenant_id := claims->>'tenant_id';
            subject_id := claims->>'sub';
            RETURN NEXT;
        EXCEPTION WHEN OTHERS THEN
            RETURN;
        END
        $function$
        """,
        """
        CREATE OR REPLACE FUNCTION security.current_fiscal_owner_id()
        RETURNS TEXT
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,security
        AS $function$
            SELECT 'tenant:' || encode(
                security.digest(
                    convert_to(
                        'controlador-trading:tenant-fiscal-owner:v1:' ||
                        'tenant:' || claims.tenant_id || ':subject:' || claims.subject_id,
                        'UTF8'
                    ),
                    'sha256'
                ),
                'hex'
            )
            FROM security.current_tenant_claims() AS claims
        $function$
        """,
        "ALTER FUNCTION security.current_fiscal_owner_id() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_fiscal_owner_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_fiscal_owner_id() TO PUBLIC",
        "ALTER FUNCTION security.current_tenant_claims() OWNER TO controlador_rls_verifier",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_tenant_claims() FROM PUBLIC",
        "GRANT USAGE ON SCHEMA security TO PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_claims() TO PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA,BYTEA) TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA,BYTEA) FROM PUBLIC",
        """
        DO $rls$
        DECLARE
            target_schema TEXT := current_schema();
            table_name TEXT;
        BEGIN
            IF target_schema IS NULL THEN
                RAISE EXCEPTION 'tenant RLS migration requires an explicit current schema';
            END IF;

            FOREACH table_name IN ARRAY ARRAY[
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
            ] LOOP
                IF to_regclass(format('%I.%I',target_schema,table_name)) IS NULL THEN
                    RAISE EXCEPTION 'required tenant table %.% is missing', target_schema, table_name;
                END IF;
                EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY',target_schema,table_name);
                EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY',target_schema,table_name);
                EXECUTE format('REVOKE ALL ON TABLE %I.%I FROM PUBLIC',target_schema,table_name);
                EXECUTE format('DROP POLICY IF EXISTS controlador_tenant_subject_rls ON %I.%I',target_schema,table_name);
                EXECUTE format(
                    'CREATE POLICY controlador_tenant_subject_rls ON %I.%I FOR ALL '
                    'USING ((tenant_id,subject_id) = (SELECT c.tenant_id,c.subject_id FROM security.current_tenant_claims() AS c)) '
                    'WITH CHECK ((tenant_id,subject_id) = (SELECT c.tenant_id,c.subject_id FROM security.current_tenant_claims() AS c))',
                    target_schema,table_name
                );
            END LOOP;

            FOREACH table_name IN ARRAY ARRAY[
                'controlador_fiscal_reserve_settings',
                'controlador_fiscal_reserve_entries',
                'controlador_fiscal_reserve_pending_foreign',
                'controlador_fiscal_pending_reviews',
                'controlador_fiscal_reserve_pending_domestic',
                'controlador_fiscal_domestic_pending_reviews',
            ] LOOP
                IF to_regclass(format('%I.%I',target_schema,table_name)) IS NULL THEN
                    RAISE EXCEPTION 'required fiscal table %.% is missing', target_schema, table_name;
                END IF;
                EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY',target_schema,table_name);
                EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY',target_schema,table_name);
                EXECUTE format('REVOKE ALL ON TABLE %I.%I FROM PUBLIC',target_schema,table_name);
                EXECUTE format('DROP POLICY IF EXISTS controlador_fiscal_owner_rls ON %I.%I',target_schema,table_name);
                EXECUTE format(
                    'CREATE POLICY controlador_fiscal_owner_rls ON %I.%I FOR ALL '
                    'USING (owner_id = (SELECT security.current_fiscal_owner_id())) '
                    'WITH CHECK (owner_id = (SELECT security.current_fiscal_owner_id()))',
                    target_schema,table_name
                );
            END LOOP;

            FOREACH table_name IN ARRAY ARRAY[
                'controlador_tenant_connection_timeframe_processing_lease',
                'controlador_market_timeframe_processing_lease',
                'controlador_assistant_conversations',
                'controlador_assistant_messages',
                'controlador_fiscal_reserve_settings',
                'controlador_fiscal_reserve_entries',
                'controlador_fiscal_reserve_pending_foreign',
                'controlador_fiscal_pending_reviews',
                'controlador_fiscal_reserve_pending_domestic',
                'controlador_fiscal_domestic_pending_reviews'
            ] LOOP
                IF to_regclass(format('%I.%I',target_schema,table_name)) IS NULL THEN
                    RAISE EXCEPTION 'required protected table %.% is missing', target_schema, table_name;
                END IF;
                EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY',target_schema,table_name);
                EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY',target_schema,table_name);
                EXECUTE format('REVOKE ALL ON TABLE %I.%I FROM PUBLIC',target_schema,table_name);
                -- No policy: fail closed until tenant/subject ownership is modelled.
            END LOOP;

            FOREACH table_name IN ARRAY ARRAY[
                'controlador_tenant_directory',
                'controlador_tenant_memberships',
                'controlador_tenant_membership_audit'
            ] LOOP
                IF to_regclass(format('%I.%I',target_schema,table_name)) IS NULL THEN
                    RAISE EXCEPTION 'required identity table %.% is missing', target_schema, table_name;
                END IF;
                EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY',target_schema,table_name);
                EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY',target_schema,table_name);
                EXECUTE format('REVOKE ALL ON TABLE %I.%I FROM PUBLIC',target_schema,table_name);
            END LOOP;

            EXECUTE format('GRANT USAGE ON SCHEMA %I TO controlador_identity_reader, controlador_membership_admin, controlador_audit_reader',target_schema);
            EXECUTE format('GRANT SELECT (issuer,tenant_id,status) ON TABLE %I.controlador_tenant_directory TO controlador_identity_reader',target_schema);
            EXECUTE format('GRANT SELECT (issuer,tenant_id,subject_id,status) ON TABLE %I.controlador_tenant_memberships TO controlador_identity_reader',target_schema);
            EXECUTE format('GRANT SELECT,INSERT,UPDATE ON TABLE %I.controlador_tenant_directory, %I.controlador_tenant_memberships TO controlador_membership_admin',target_schema,target_schema);
            EXECUTE format('GRANT INSERT,SELECT ON TABLE %I.controlador_tenant_membership_audit TO controlador_membership_admin',target_schema);
            EXECUTE format('GRANT SELECT ON TABLE %I.controlador_tenant_membership_audit TO controlador_audit_reader',target_schema);

            EXECUTE format('DROP POLICY IF EXISTS controlador_tenant_directory_identity_read ON %I.controlador_tenant_directory',target_schema);
            EXECUTE format('CREATE POLICY controlador_tenant_directory_identity_read ON %I.controlador_tenant_directory FOR SELECT TO controlador_identity_reader, controlador_membership_admin USING (TRUE)',target_schema);
            EXECUTE format('DROP POLICY IF EXISTS controlador_tenant_directory_admin_insert ON %I.controlador_tenant_directory',target_schema);
            EXECUTE format('CREATE POLICY controlador_tenant_directory_admin_insert ON %I.controlador_tenant_directory FOR INSERT TO controlador_membership_admin WITH CHECK (TRUE)',target_schema);
            EXECUTE format('DROP POLICY IF EXISTS controlador_tenant_directory_admin_update ON %I.controlador_tenant_directory',target_schema);
            EXECUTE format('CREATE POLICY controlador_tenant_directory_admin_update ON %I.controlador_tenant_directory FOR UPDATE TO controlador_membership_admin USING (TRUE) WITH CHECK (TRUE)',target_schema);

            EXECUTE format('DROP POLICY IF EXISTS controlador_tenant_memberships_identity_read ON %I.controlador_tenant_memberships',target_schema);
            EXECUTE format('CREATE POLICY controlador_tenant_memberships_identity_read ON %I.controlador_tenant_memberships FOR SELECT TO controlador_identity_reader, controlador_membership_admin USING (TRUE)',target_schema);
            EXECUTE format('DROP POLICY IF EXISTS controlador_tenant_memberships_admin_insert ON %I.controlador_tenant_memberships',target_schema);
            EXECUTE format('CREATE POLICY controlador_tenant_memberships_admin_insert ON %I.controlador_tenant_memberships FOR INSERT TO controlador_membership_admin WITH CHECK (TRUE)',target_schema);
            EXECUTE format('DROP POLICY IF EXISTS controlador_tenant_memberships_admin_update ON %I.controlador_tenant_memberships',target_schema);
            EXECUTE format('CREATE POLICY controlador_tenant_memberships_admin_update ON %I.controlador_tenant_memberships FOR UPDATE TO controlador_membership_admin USING (TRUE) WITH CHECK (TRUE)',target_schema);

            EXECUTE format('DROP POLICY IF EXISTS controlador_tenant_membership_audit_admin_insert ON %I.controlador_tenant_membership_audit',target_schema);
            EXECUTE format('CREATE POLICY controlador_tenant_membership_audit_admin_insert ON %I.controlador_tenant_membership_audit FOR INSERT TO controlador_membership_admin WITH CHECK (TRUE)',target_schema);
            EXECUTE format('DROP POLICY IF EXISTS controlador_tenant_membership_audit_reader_select ON %I.controlador_tenant_membership_audit',target_schema);
            EXECUTE format('CREATE POLICY controlador_tenant_membership_audit_reader_select ON %I.controlador_tenant_membership_audit FOR SELECT TO controlador_audit_reader, controlador_membership_admin USING (TRUE)',target_schema);

            IF to_regclass(format('%I.%I',target_schema,'controlador_economic_calendar_observations')) IS NULL THEN
                RAISE EXCEPTION 'required shared calendar table %.% is missing',target_schema,'controlador_economic_calendar_observations';
            END IF;
            EXECUTE format('ALTER TABLE %I.controlador_economic_calendar_observations ENABLE ROW LEVEL SECURITY',target_schema);
            EXECUTE format('ALTER TABLE %I.controlador_economic_calendar_observations FORCE ROW LEVEL SECURITY',target_schema);
            EXECUTE format('REVOKE ALL ON TABLE %I.controlador_economic_calendar_observations FROM PUBLIC',target_schema);
            EXECUTE format('DROP POLICY IF EXISTS controlador_economic_calendar_read_shared ON %I.controlador_economic_calendar_observations',target_schema);
            EXECUTE format('CREATE POLICY controlador_economic_calendar_read_shared ON %I.controlador_economic_calendar_observations FOR SELECT USING (TRUE)',target_schema);
        END
        $rls$
        """,
    ]
    return (
        PostgresMigration(
            version=21,
            name="verified_tenant_subject_rls_and_deny_unmodelled",
            statements=tuple(statements),
        ),
    )
