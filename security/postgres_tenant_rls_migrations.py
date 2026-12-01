from __future__ import annotations

from security.postgres_schema_migrations import PostgresMigration


# Tables whose rows belong to exactly one authenticated tenant + subject.
_TENANT_SUBJECT_TABLES = (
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


def tenant_subject_rls_migration() -> PostgresMigration:
    """Install signed tenant+subject RLS for every tenant-owned PostgreSQL table.

    Run only as a dedicated schema/migration owner after the deployment has
    provisioned the application login and secret-manager-backed signing key.
    Legacy assistant/fiscal/lease rows remain inaccessible until explicitly
    mapped; this migration intentionally does not guess ownership.
    """
    statements: list[str] = [
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_app') THEN
                RAISE EXCEPTION 'required login role controlador_app is missing';
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_roles
                WHERE rolname = 'controlador_app'
                  AND (rolsuper OR rolbypassrls)
            ) THEN
                RAISE EXCEPTION 'controlador_app must be NOSUPERUSER and NOBYPASSRLS';
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_rls_verifier') THEN
                CREATE ROLE controlador_rls_verifier NOLOGIN NOSUPERUSER NOCREATEDB
                    NOCREATEROLE NOINHERIT NOBYPASSRLS;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_tenant_data') THEN
                CREATE ROLE controlador_tenant_data NOLOGIN NOSUPERUSER NOCREATEDB
                    NOCREATEROLE INHERIT NOBYPASSRLS;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_identity_reader') THEN
                CREATE ROLE controlador_identity_reader NOLOGIN NOSUPERUSER NOCREATEDB
                    NOCREATEROLE INHERIT NOBYPASSRLS;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_calendar_ingester') THEN
                CREATE ROLE controlador_calendar_ingester NOLOGIN NOSUPERUSER NOCREATEDB
                    NOCREATEROLE INHERIT NOBYPASSRLS;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_tenant_worker') THEN
                CREATE ROLE controlador_tenant_worker NOLOGIN NOSUPERUSER NOCREATEDB
                    NOCREATEROLE INHERIT NOBYPASSRLS;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_fiscal_owner_admin') THEN
                CREATE ROLE controlador_fiscal_owner_admin NOLOGIN NOSUPERUSER NOCREATEDB
                    NOCREATEROLE INHERIT NOBYPASSRLS;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_membership_admin') THEN
                CREATE ROLE controlador_membership_admin NOLOGIN NOSUPERUSER NOCREATEDB
                    NOCREATEROLE INHERIT NOBYPASSRLS;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_audit_reader') THEN
                CREATE ROLE controlador_audit_reader NOLOGIN NOSUPERUSER NOCREATEDB
                    NOCREATEROLE INHERIT NOBYPASSRLS;
            END IF;
        END
        $$
        """,
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        """
        CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security
        """,
        """
        DO $$
        DECLARE extension_schema TEXT;
        BEGIN
            SELECT n.nspname INTO extension_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF extension_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in locked security schema';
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
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_tenant_data, controlador_tenant_worker",
        "GRANT USAGE ON SCHEMA security TO controlador_rls_verifier",
        "GRANT SELECT ON security.rls_signing_keys TO controlador_rls_verifier",
        """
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
        $function$
        """,
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA,BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA,BYTEA) TO controlador_rls_verifier",
        """
        CREATE OR REPLACE FUNCTION security.current_tenant_claims()
        RETURNS JSONB LANGUAGE plpgsql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, security
        AS $function$
        DECLARE
            assertion TEXT; payload_part TEXT; signature_part TEXT;
            payload_bytes BYTEA; expected_signature BYTEA; supplied_signature BYTEA;
            claims JSONB; signing_secret BYTEA; trusted_issuer TEXT;
            now_epoch BIGINT;
        BEGIN
            assertion := current_setting('app.tenant_assertion', TRUE);
            IF assertion IS NULL OR length(assertion) > 8192
               OR length(assertion)-length(replace(assertion,'.','')) <> 1 THEN
                RETURN NULL;
            END IF;
            payload_part := split_part(assertion,'.',1);
            signature_part := split_part(assertion,'.',2);
            IF payload_part='' OR signature_part !~ '^[0-9a-f]{64}$' THEN RETURN NULL; END IF;
            payload_bytes := decode(
                translate(payload_part,'-_','+/') ||
                repeat('=',(4-length(payload_part)%4)%4), 'base64'
            );
            claims := convert_from(payload_bytes,'UTF8')::JSONB;
            SELECT secret, issuer INTO signing_secret, trusted_issuer
            FROM security.rls_signing_keys
            WHERE key_id=claims->>'kid' AND active=TRUE;
            IF signing_secret IS NULL THEN RETURN NULL; END IF;
            expected_signature := security.hmac(convert_to(payload_part,'UTF8'),signing_secret,'sha256');
            supplied_signature := decode(signature_part,'hex');
            IF NOT security.bytea_equal_full_scan(expected_signature,supplied_signature) THEN
                RETURN NULL;
            END IF;
            now_epoch := extract(epoch FROM statement_timestamp())::BIGINT;
            IF claims->>'aud' IS DISTINCT FROM 'controlador-postgres-rls'
               OR claims->>'iss' IS DISTINCT FROM trusted_issuer
               OR claims->>'sub' IS NULL OR claims->>'sub'=''
               OR claims->>'tenant_id' IS NULL OR claims->>'tenant_id'=''
               OR claims->>'exp' IS NULL
               OR claims->>'iat' IS NULL
               OR (claims->>'exp') !~ '^[0-9]{1,12}\\Z'
               OR (claims->>'iat') !~ '^[0-9]{1,12}\\Z'
               OR (claims->>'iat')::BIGINT > now_epoch+5
               OR (claims->>'iat')::BIGINT < now_epoch-300
               OR (claims->>'exp')::BIGINT <= (claims->>'iat')::BIGINT
               OR (claims->>'exp')::BIGINT-(claims->>'iat')::BIGINT > 300 THEN
                RETURN NULL;
            END IF;
            RETURN jsonb_build_object(
                'tenant_id', claims->>'tenant_id',
                'subject_id', claims->>'sub',
                'issuer', claims->>'iss'
            );
        EXCEPTION WHEN OTHERS THEN
            RETURN NULL;
        END
        $function$
        """,
        "ALTER FUNCTION security.current_tenant_claims() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_tenant_claims() FROM PUBLIC",
        "GRANT USAGE ON SCHEMA security TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_claims() TO controlador_tenant_data",
        """
        CREATE OR REPLACE FUNCTION security.current_tenant_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'tenant_id' $function$
        """,
        """
        CREATE OR REPLACE FUNCTION security.current_subject_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'subject_id' $function$
        """,
        "REVOKE ALL ON FUNCTION security.current_tenant_id() FROM PUBLIC",
        "REVOKE ALL ON FUNCTION security.current_subject_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_rls_verifier",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_rls_verifier",
        "GRANT USAGE ON SCHEMA security TO controlador_tenant_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_claims() TO controlador_tenant_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_tenant_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_tenant_worker",
        """
        CREATE TABLE IF NOT EXISTS controlador_fiscal_owner_bindings (
            tenant_id TEXT NOT NULL,
            subject_id TEXT NOT NULL,
            owner_id TEXT NOT NULL UNIQUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (tenant_id, subject_id)
        )
        """,
        "REVOKE ALL ON controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON controlador_fiscal_owner_bindings TO controlador_rls_verifier",
        "GRANT SELECT, INSERT, UPDATE ON controlador_fiscal_owner_bindings TO controlador_fiscal_owner_admin",
        """
        CREATE OR REPLACE FUNCTION security.current_fiscal_owner_id()
        RETURNS TEXT LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, security, public
        AS $function$
            SELECT binding.owner_id
            FROM public.controlador_fiscal_owner_bindings AS binding
            WHERE binding.tenant_id = security.current_tenant_id()
              AND binding.subject_id = security.current_subject_id()
        $function$
        """,
        "ALTER FUNCTION security.current_fiscal_owner_id() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_fiscal_owner_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_fiscal_owner_id() TO controlador_tenant_data",
        # Assistant ownership is explicit. Legacy rows remain NULL/inaccessible
        # until an operator performs a separately reviewed ownership backfill.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_owner
        ON controlador_assistant_conversations(id,tenant_id,subject_id)
        """,
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_owner'
                  AND conrelid='public.controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_owner
                FOREIGN KEY (conversation_id,tenant_id,subject_id)
                REFERENCES controlador_assistant_conversations(id,tenant_id,subject_id)
                NOT VALID;
            END IF;
        END
        $$
        """,
        # Tenant-aware leases: old unowned rows are invisible to all app users.
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "CREATE INDEX IF NOT EXISTS idx_controlador_tenant_tf_lease_owner ON controlador_tenant_connection_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        "CREATE INDEX IF NOT EXISTS idx_controlador_market_tf_lease_owner ON controlador_market_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        # Role membership is the only app path to the tenant data grants.
        "GRANT controlador_tenant_data TO controlador_app",
    ]

    # The app role must never own a protected table: FORCE RLS does not protect
    # against a role that can change table ownership or policies.
    protected = (*_TENANT_SUBJECT_TABLES,
                 "controlador_tenant_connection_timeframe_processing_lease",
                 "controlador_market_timeframe_processing_lease",
                 "controlador_assistant_conversations",
                 "controlador_assistant_messages",
                 "controlador_fiscal_reserve_settings",
                 "controlador_fiscal_reserve_entries",
                 "controlador_fiscal_reserve_pending_foreign",
                 "controlador_fiscal_pending_reviews",
                 "controlador_fiscal_reserve_pending_domestic",
                 "controlador_fiscal_domestic_pending_reviews")
    protected_array = ",".join("'" + table + "'" for table in protected)
    statements.append(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM pg_class c
                JOIN pg_namespace n ON n.oid=c.relnamespace
                JOIN pg_roles r ON r.oid=c.relowner
                WHERE n.nspname='public'
                  AND c.relname = ANY(ARRAY[{protected_array}]::TEXT[])
                  AND r.rolname IN ('controlador_app','controlador_tenant_data')
            ) THEN
                RAISE EXCEPTION 'application/data role must not own any RLS-protected table';
            END IF;
        END
        $$
        """
    )

    for table in protected:
        if table in _TENANT_SUBJECT_TABLES or table.endswith("_processing_lease"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        elif table.startswith("controlador_assistant_"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        else:
            predicate = "owner_id = security.current_fiscal_owner_id()"
        statements.extend((
            f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY",
            f"DROP POLICY IF EXISTS tenant_subject_isolation ON public.{table}",
            f"CREATE POLICY tenant_subject_isolation ON public.{table} "
            f"USING ({predicate}) WITH CHECK ({predicate})",
        ))
        if table.endswith("_processing_lease"):
            statements.append(
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_tenant_worker"
            )
        elif table.endswith("_notification_outbox"):
            statements.extend((
                f"GRANT SELECT, INSERT ON public.{table} TO controlador_tenant_data",
                f"GRANT SELECT, UPDATE, DELETE ON public.{table} TO controlador_tenant_worker",
            ))
        else:
            statements.append(
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_tenant_data"
            )
            if "timeframe_" in table:
                statements.append(
                    f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_tenant_worker"
                )

    statements.extend((
        "GRANT SELECT ON public.controlador_economic_calendar_observations TO controlador_tenant_data",
        "GRANT INSERT ON public.controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE ALL ON public.controlador_tenant_directory, public.controlador_tenant_memberships, public.controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON public.controlador_tenant_directory, public.controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT ON public.controlador_tenant_membership_audit TO controlador_audit_reader",
        "GRANT SELECT, INSERT, UPDATE ON public.controlador_tenant_directory, public.controlador_tenant_memberships TO controlador_membership_admin",
        "GRANT INSERT ON public.controlador_tenant_membership_audit TO controlador_membership_admin",
        "REVOKE ALL ON public.controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "REVOKE CREATE ON SCHEMA security FROM controlador_tenant_worker, controlador_fiscal_owner_admin",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC, controlador_app, controlador_tenant_data, controlador_rls_verifier",
    ))
    return PostgresMigration(
        version=20,
        name="signed_tenant_subject_rls_all_tenant_tables",
        statements=tuple(statements),
    )

               OR (claims->>'iat') !~ '^[0-9]{1,12}
               OR (claims->>'exp')::BIGINT <= now_epoch
               OR (claims->>'iat')::BIGINT > now_epoch+5
               OR (claims->>'iat')::BIGINT < now_epoch-300
               OR (claims->>'exp')::BIGINT <= (claims->>'iat')::BIGINT
               OR (claims->>'exp')::BIGINT-(claims->>'iat')::BIGINT > 300 THEN
                RETURN NULL;
            END IF;
            RETURN jsonb_build_object(
                'tenant_id', claims->>'tenant_id',
                'subject_id', claims->>'sub',
                'issuer', claims->>'iss'
            );
        EXCEPTION WHEN OTHERS THEN
            RETURN NULL;
        END
        $function$
        """,
        "ALTER FUNCTION security.current_tenant_claims() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_tenant_claims() FROM PUBLIC",
        "GRANT USAGE ON SCHEMA security TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_claims() TO controlador_tenant_data",
        """
        CREATE OR REPLACE FUNCTION security.current_tenant_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'tenant_id' $function$
        """,
        """
        CREATE OR REPLACE FUNCTION security.current_subject_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'subject_id' $function$
        """,
        "REVOKE ALL ON FUNCTION security.current_tenant_id() FROM PUBLIC",
        "REVOKE ALL ON FUNCTION security.current_subject_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_rls_verifier",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_rls_verifier",
        """
        CREATE TABLE IF NOT EXISTS controlador_fiscal_owner_bindings (
            tenant_id TEXT NOT NULL,
            subject_id TEXT NOT NULL,
            owner_id TEXT NOT NULL UNIQUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (tenant_id, subject_id)
        )
        """,
        "REVOKE ALL ON controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON controlador_fiscal_owner_bindings TO controlador_rls_verifier",
        """
        CREATE OR REPLACE FUNCTION security.current_fiscal_owner_id()
        RETURNS TEXT LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, security, public
        AS $function$
            SELECT binding.owner_id
            FROM public.controlador_fiscal_owner_bindings AS binding
            WHERE binding.tenant_id = security.current_tenant_id()
              AND binding.subject_id = security.current_subject_id()
        $function$
        """,
        "ALTER FUNCTION security.current_fiscal_owner_id() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_fiscal_owner_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_fiscal_owner_id() TO controlador_tenant_data",
        # Assistant ownership is explicit. Legacy rows remain NULL/inaccessible
        # until an operator performs a separately reviewed ownership backfill.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_owner
        ON controlador_assistant_conversations(id,tenant_id,subject_id)
        """,
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_owner'
                  AND conrelid='public.controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_owner
                FOREIGN KEY (conversation_id,tenant_id,subject_id)
                REFERENCES controlador_assistant_conversations(id,tenant_id,subject_id)
                NOT VALID;
            END IF;
        END
        $$
        """,
        # Tenant-aware leases: old unowned rows are invisible to all app users.
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "CREATE INDEX IF NOT EXISTS idx_controlador_tenant_tf_lease_owner ON controlador_tenant_connection_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        "CREATE INDEX IF NOT EXISTS idx_controlador_market_tf_lease_owner ON controlador_market_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        # Role membership is the only app path to the tenant data grants.
        "GRANT controlador_tenant_data TO controlador_app",
    ]

    # The app role must never own a protected table: FORCE RLS does not protect
    # against a role that can change table ownership or policies.
    protected = (*_TENANT_SUBJECT_TABLES,
                 "controlador_tenant_connection_timeframe_processing_lease",
                 "controlador_market_timeframe_processing_lease",
                 "controlador_assistant_conversations",
                 "controlador_assistant_messages",
                 "controlador_fiscal_reserve_settings",
                 "controlador_fiscal_reserve_entries",
                 "controlador_fiscal_reserve_pending_foreign",
                 "controlador_fiscal_pending_reviews",
                 "controlador_fiscal_reserve_pending_domestic",
                 "controlador_fiscal_domestic_pending_reviews")
    protected_array = ",".join("'" + table + "'" for table in protected)
    statements.append(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM pg_class c
                JOIN pg_namespace n ON n.oid=c.relnamespace
                JOIN pg_roles r ON r.oid=c.relowner
                WHERE n.nspname='public'
                  AND c.relname = ANY(ARRAY[{protected_array}]::TEXT[])
                  AND r.rolname IN ('controlador_app','controlador_tenant_data')
            ) THEN
                RAISE EXCEPTION 'application/data role must not own any RLS-protected table';
            END IF;
        END
        $$
        """
    )

    for table in protected:
        if table in _TENANT_SUBJECT_TABLES or table.endswith("_processing_lease"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        elif table.startswith("controlador_assistant_"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        else:
            predicate = "owner_id = security.current_fiscal_owner_id()"
        statements.extend((
            f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY",
            f"DROP POLICY IF EXISTS tenant_subject_isolation ON public.{table}",
            f"CREATE POLICY tenant_subject_isolation ON public.{table} "
            f"USING ({predicate}) WITH CHECK ({predicate})",
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_tenant_data",
        ))

    statements.extend((
        "GRANT SELECT ON public.controlador_economic_calendar_observations TO controlador_tenant_data",
        "GRANT INSERT ON public.controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE ALL ON public.controlador_tenant_directory, public.controlador_tenant_memberships, public.controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON public.controlador_tenant_directory, public.controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT ON public.controlador_tenant_membership_audit TO controlador_identity_reader",
        "REVOKE ALL ON public.controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC, controlador_app, controlador_tenant_data, controlador_rls_verifier",
    ))
    return PostgresMigration(
        version=20,
        name="signed_tenant_subject_rls_all_tenant_tables",
        statements=tuple(statements),
    )

               OR (claims->>'exp')::BIGINT <= now_epoch
               OR (claims->>'iat')::BIGINT > now_epoch+5
               OR (claims->>'iat')::BIGINT < now_epoch-300
               OR (claims->>'exp')::BIGINT <= (claims->>'iat')::BIGINT
               OR (claims->>'exp')::BIGINT-(claims->>'iat')::BIGINT > 300 THEN
                RETURN NULL;
            END IF;
            RETURN jsonb_build_object(
                'tenant_id', claims->>'tenant_id',
                'subject_id', claims->>'sub',
                'issuer', claims->>'iss'
            );
        EXCEPTION WHEN OTHERS THEN
            RETURN NULL;
        END
        $function$
        """,
        "ALTER FUNCTION security.current_tenant_claims() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_tenant_claims() FROM PUBLIC",
        "GRANT USAGE ON SCHEMA security TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_claims() TO controlador_tenant_data",
        """
        CREATE OR REPLACE FUNCTION security.current_tenant_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'tenant_id' $function$
        """,
        """
        CREATE OR REPLACE FUNCTION security.current_subject_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'subject_id' $function$
        """,
        "REVOKE ALL ON FUNCTION security.current_tenant_id() FROM PUBLIC",
        "REVOKE ALL ON FUNCTION security.current_subject_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_rls_verifier",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_rls_verifier",
        """
        CREATE TABLE IF NOT EXISTS controlador_fiscal_owner_bindings (
            tenant_id TEXT NOT NULL,
            subject_id TEXT NOT NULL,
            owner_id TEXT NOT NULL UNIQUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (tenant_id, subject_id)
        )
        """,
        "REVOKE ALL ON controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON controlador_fiscal_owner_bindings TO controlador_rls_verifier",
        """
        CREATE OR REPLACE FUNCTION security.current_fiscal_owner_id()
        RETURNS TEXT LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, security, public
        AS $function$
            SELECT binding.owner_id
            FROM public.controlador_fiscal_owner_bindings AS binding
            WHERE binding.tenant_id = security.current_tenant_id()
              AND binding.subject_id = security.current_subject_id()
        $function$
        """,
        "ALTER FUNCTION security.current_fiscal_owner_id() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_fiscal_owner_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_fiscal_owner_id() TO controlador_tenant_data",
        # Assistant ownership is explicit. Legacy rows remain NULL/inaccessible
        # until an operator performs a separately reviewed ownership backfill.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_owner
        ON controlador_assistant_conversations(id,tenant_id,subject_id)
        """,
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_owner'
                  AND conrelid='public.controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_owner
                FOREIGN KEY (conversation_id,tenant_id,subject_id)
                REFERENCES controlador_assistant_conversations(id,tenant_id,subject_id)
                NOT VALID;
            END IF;
        END
        $$
        """,
        # Tenant-aware leases: old unowned rows are invisible to all app users.
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "CREATE INDEX IF NOT EXISTS idx_controlador_tenant_tf_lease_owner ON controlador_tenant_connection_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        "CREATE INDEX IF NOT EXISTS idx_controlador_market_tf_lease_owner ON controlador_market_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        # Role membership is the only app path to the tenant data grants.
        "GRANT controlador_tenant_data TO controlador_app",
    ]

    # The app role must never own a protected table: FORCE RLS does not protect
    # against a role that can change table ownership or policies.
    protected = (*_TENANT_SUBJECT_TABLES,
                 "controlador_tenant_connection_timeframe_processing_lease",
                 "controlador_market_timeframe_processing_lease",
                 "controlador_assistant_conversations",
                 "controlador_assistant_messages",
                 "controlador_fiscal_reserve_settings",
                 "controlador_fiscal_reserve_entries",
                 "controlador_fiscal_reserve_pending_foreign",
                 "controlador_fiscal_pending_reviews",
                 "controlador_fiscal_reserve_pending_domestic",
                 "controlador_fiscal_domestic_pending_reviews")
    protected_array = ",".join("'" + table + "'" for table in protected)
    statements.append(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM pg_class c
                JOIN pg_namespace n ON n.oid=c.relnamespace
                JOIN pg_roles r ON r.oid=c.relowner
                WHERE n.nspname='public'
                  AND c.relname = ANY(ARRAY[{protected_array}]::TEXT[])
                  AND r.rolname IN ('controlador_app','controlador_tenant_data')
            ) THEN
                RAISE EXCEPTION 'application/data role must not own any RLS-protected table';
            END IF;
        END
        $$
        """
    )

    for table in protected:
        if table in _TENANT_SUBJECT_TABLES or table.endswith("_processing_lease"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        elif table.startswith("controlador_assistant_"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        else:
            predicate = "owner_id = security.current_fiscal_owner_id()"
        statements.extend((
            f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY",
            f"DROP POLICY IF EXISTS tenant_subject_isolation ON public.{table}",
            f"CREATE POLICY tenant_subject_isolation ON public.{table} "
            f"USING ({predicate}) WITH CHECK ({predicate})",
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_tenant_data",
        ))

    statements.extend((
        "GRANT SELECT ON public.controlador_economic_calendar_observations TO controlador_tenant_data",
        "GRANT INSERT ON public.controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE ALL ON public.controlador_tenant_directory, public.controlador_tenant_memberships, public.controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON public.controlador_tenant_directory, public.controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT ON public.controlador_tenant_membership_audit TO controlador_identity_reader",
        "REVOKE ALL ON public.controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC, controlador_app, controlador_tenant_data, controlador_rls_verifier",
    ))
    return PostgresMigration(
        version=20,
        name="signed_tenant_subject_rls_all_tenant_tables",
        statements=tuple(statements),
    )

               OR (claims->>'iat') !~ '^[0-9]{1,12}
               OR (claims->>'iat')::BIGINT > now_epoch+5
               OR (claims->>'iat')::BIGINT < now_epoch-300
               OR (claims->>'exp')::BIGINT <= (claims->>'iat')::BIGINT
               OR (claims->>'exp')::BIGINT-(claims->>'iat')::BIGINT > 300 THEN
                RETURN NULL;
            END IF;
            RETURN jsonb_build_object(
                'tenant_id', claims->>'tenant_id',
                'subject_id', claims->>'sub',
                'issuer', claims->>'iss'
            );
        EXCEPTION WHEN OTHERS THEN
            RETURN NULL;
        END
        $function$
        """,
        "ALTER FUNCTION security.current_tenant_claims() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_tenant_claims() FROM PUBLIC",
        "GRANT USAGE ON SCHEMA security TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_claims() TO controlador_tenant_data",
        """
        CREATE OR REPLACE FUNCTION security.current_tenant_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'tenant_id' $function$
        """,
        """
        CREATE OR REPLACE FUNCTION security.current_subject_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'subject_id' $function$
        """,
        "REVOKE ALL ON FUNCTION security.current_tenant_id() FROM PUBLIC",
        "REVOKE ALL ON FUNCTION security.current_subject_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_rls_verifier",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_rls_verifier",
        "GRANT USAGE ON SCHEMA security TO controlador_tenant_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_claims() TO controlador_tenant_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_tenant_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_tenant_worker",
        """
        CREATE TABLE IF NOT EXISTS controlador_fiscal_owner_bindings (
            tenant_id TEXT NOT NULL,
            subject_id TEXT NOT NULL,
            owner_id TEXT NOT NULL UNIQUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (tenant_id, subject_id)
        )
        """,
        "REVOKE ALL ON controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON controlador_fiscal_owner_bindings TO controlador_rls_verifier",
        "GRANT SELECT, INSERT, UPDATE ON controlador_fiscal_owner_bindings TO controlador_fiscal_owner_admin",
        """
        CREATE OR REPLACE FUNCTION security.current_fiscal_owner_id()
        RETURNS TEXT LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, security, public
        AS $function$
            SELECT binding.owner_id
            FROM public.controlador_fiscal_owner_bindings AS binding
            WHERE binding.tenant_id = security.current_tenant_id()
              AND binding.subject_id = security.current_subject_id()
        $function$
        """,
        "ALTER FUNCTION security.current_fiscal_owner_id() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_fiscal_owner_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_fiscal_owner_id() TO controlador_tenant_data",
        # Assistant ownership is explicit. Legacy rows remain NULL/inaccessible
        # until an operator performs a separately reviewed ownership backfill.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_owner
        ON controlador_assistant_conversations(id,tenant_id,subject_id)
        """,
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_owner'
                  AND conrelid='public.controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_owner
                FOREIGN KEY (conversation_id,tenant_id,subject_id)
                REFERENCES controlador_assistant_conversations(id,tenant_id,subject_id)
                NOT VALID;
            END IF;
        END
        $$
        """,
        # Tenant-aware leases: old unowned rows are invisible to all app users.
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "CREATE INDEX IF NOT EXISTS idx_controlador_tenant_tf_lease_owner ON controlador_tenant_connection_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        "CREATE INDEX IF NOT EXISTS idx_controlador_market_tf_lease_owner ON controlador_market_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        # Role membership is the only app path to the tenant data grants.
        "GRANT controlador_tenant_data TO controlador_app",
    ]

    # The app role must never own a protected table: FORCE RLS does not protect
    # against a role that can change table ownership or policies.
    protected = (*_TENANT_SUBJECT_TABLES,
                 "controlador_tenant_connection_timeframe_processing_lease",
                 "controlador_market_timeframe_processing_lease",
                 "controlador_assistant_conversations",
                 "controlador_assistant_messages",
                 "controlador_fiscal_reserve_settings",
                 "controlador_fiscal_reserve_entries",
                 "controlador_fiscal_reserve_pending_foreign",
                 "controlador_fiscal_pending_reviews",
                 "controlador_fiscal_reserve_pending_domestic",
                 "controlador_fiscal_domestic_pending_reviews")
    protected_array = ",".join("'" + table + "'" for table in protected)
    statements.append(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM pg_class c
                JOIN pg_namespace n ON n.oid=c.relnamespace
                JOIN pg_roles r ON r.oid=c.relowner
                WHERE n.nspname='public'
                  AND c.relname = ANY(ARRAY[{protected_array}]::TEXT[])
                  AND r.rolname IN ('controlador_app','controlador_tenant_data')
            ) THEN
                RAISE EXCEPTION 'application/data role must not own any RLS-protected table';
            END IF;
        END
        $$
        """
    )

    for table in protected:
        if table in _TENANT_SUBJECT_TABLES or table.endswith("_processing_lease"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        elif table.startswith("controlador_assistant_"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        else:
            predicate = "owner_id = security.current_fiscal_owner_id()"
        statements.extend((
            f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY",
            f"DROP POLICY IF EXISTS tenant_subject_isolation ON public.{table}",
            f"CREATE POLICY tenant_subject_isolation ON public.{table} "
            f"USING ({predicate}) WITH CHECK ({predicate})",
        ))
        if table.endswith("_processing_lease"):
            statements.append(
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_tenant_worker"
            )
        elif table.endswith("_notification_outbox"):
            statements.extend((
                f"GRANT SELECT, INSERT ON public.{table} TO controlador_tenant_data",
                f"GRANT SELECT, UPDATE, DELETE ON public.{table} TO controlador_tenant_worker",
            ))
        else:
            statements.append(
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_tenant_data"
            )
            if "timeframe_" in table:
                statements.append(
                    f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_tenant_worker"
                )

    statements.extend((
        "GRANT SELECT ON public.controlador_economic_calendar_observations TO controlador_tenant_data",
        "GRANT INSERT ON public.controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE ALL ON public.controlador_tenant_directory, public.controlador_tenant_memberships, public.controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON public.controlador_tenant_directory, public.controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT ON public.controlador_tenant_membership_audit TO controlador_audit_reader",
        "GRANT SELECT, INSERT, UPDATE ON public.controlador_tenant_directory, public.controlador_tenant_memberships TO controlador_membership_admin",
        "GRANT INSERT ON public.controlador_tenant_membership_audit TO controlador_membership_admin",
        "REVOKE ALL ON public.controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "REVOKE CREATE ON SCHEMA security FROM controlador_tenant_worker, controlador_fiscal_owner_admin",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC, controlador_app, controlador_tenant_data, controlador_rls_verifier",
    ))
    return PostgresMigration(
        version=20,
        name="signed_tenant_subject_rls_all_tenant_tables",
        statements=tuple(statements),
    )

               OR (claims->>'iat') !~ '^[0-9]{1,12}
               OR (claims->>'exp')::BIGINT <= now_epoch
               OR (claims->>'iat')::BIGINT > now_epoch+5
               OR (claims->>'iat')::BIGINT < now_epoch-300
               OR (claims->>'exp')::BIGINT <= (claims->>'iat')::BIGINT
               OR (claims->>'exp')::BIGINT-(claims->>'iat')::BIGINT > 300 THEN
                RETURN NULL;
            END IF;
            RETURN jsonb_build_object(
                'tenant_id', claims->>'tenant_id',
                'subject_id', claims->>'sub',
                'issuer', claims->>'iss'
            );
        EXCEPTION WHEN OTHERS THEN
            RETURN NULL;
        END
        $function$
        """,
        "ALTER FUNCTION security.current_tenant_claims() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_tenant_claims() FROM PUBLIC",
        "GRANT USAGE ON SCHEMA security TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_claims() TO controlador_tenant_data",
        """
        CREATE OR REPLACE FUNCTION security.current_tenant_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'tenant_id' $function$
        """,
        """
        CREATE OR REPLACE FUNCTION security.current_subject_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'subject_id' $function$
        """,
        "REVOKE ALL ON FUNCTION security.current_tenant_id() FROM PUBLIC",
        "REVOKE ALL ON FUNCTION security.current_subject_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_rls_verifier",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_rls_verifier",
        """
        CREATE TABLE IF NOT EXISTS controlador_fiscal_owner_bindings (
            tenant_id TEXT NOT NULL,
            subject_id TEXT NOT NULL,
            owner_id TEXT NOT NULL UNIQUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (tenant_id, subject_id)
        )
        """,
        "REVOKE ALL ON controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON controlador_fiscal_owner_bindings TO controlador_rls_verifier",
        """
        CREATE OR REPLACE FUNCTION security.current_fiscal_owner_id()
        RETURNS TEXT LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, security, public
        AS $function$
            SELECT binding.owner_id
            FROM public.controlador_fiscal_owner_bindings AS binding
            WHERE binding.tenant_id = security.current_tenant_id()
              AND binding.subject_id = security.current_subject_id()
        $function$
        """,
        "ALTER FUNCTION security.current_fiscal_owner_id() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_fiscal_owner_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_fiscal_owner_id() TO controlador_tenant_data",
        # Assistant ownership is explicit. Legacy rows remain NULL/inaccessible
        # until an operator performs a separately reviewed ownership backfill.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_owner
        ON controlador_assistant_conversations(id,tenant_id,subject_id)
        """,
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_owner'
                  AND conrelid='public.controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_owner
                FOREIGN KEY (conversation_id,tenant_id,subject_id)
                REFERENCES controlador_assistant_conversations(id,tenant_id,subject_id)
                NOT VALID;
            END IF;
        END
        $$
        """,
        # Tenant-aware leases: old unowned rows are invisible to all app users.
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "CREATE INDEX IF NOT EXISTS idx_controlador_tenant_tf_lease_owner ON controlador_tenant_connection_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        "CREATE INDEX IF NOT EXISTS idx_controlador_market_tf_lease_owner ON controlador_market_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        # Role membership is the only app path to the tenant data grants.
        "GRANT controlador_tenant_data TO controlador_app",
    ]

    # The app role must never own a protected table: FORCE RLS does not protect
    # against a role that can change table ownership or policies.
    protected = (*_TENANT_SUBJECT_TABLES,
                 "controlador_tenant_connection_timeframe_processing_lease",
                 "controlador_market_timeframe_processing_lease",
                 "controlador_assistant_conversations",
                 "controlador_assistant_messages",
                 "controlador_fiscal_reserve_settings",
                 "controlador_fiscal_reserve_entries",
                 "controlador_fiscal_reserve_pending_foreign",
                 "controlador_fiscal_pending_reviews",
                 "controlador_fiscal_reserve_pending_domestic",
                 "controlador_fiscal_domestic_pending_reviews")
    protected_array = ",".join("'" + table + "'" for table in protected)
    statements.append(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM pg_class c
                JOIN pg_namespace n ON n.oid=c.relnamespace
                JOIN pg_roles r ON r.oid=c.relowner
                WHERE n.nspname='public'
                  AND c.relname = ANY(ARRAY[{protected_array}]::TEXT[])
                  AND r.rolname IN ('controlador_app','controlador_tenant_data')
            ) THEN
                RAISE EXCEPTION 'application/data role must not own any RLS-protected table';
            END IF;
        END
        $$
        """
    )

    for table in protected:
        if table in _TENANT_SUBJECT_TABLES or table.endswith("_processing_lease"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        elif table.startswith("controlador_assistant_"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        else:
            predicate = "owner_id = security.current_fiscal_owner_id()"
        statements.extend((
            f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY",
            f"DROP POLICY IF EXISTS tenant_subject_isolation ON public.{table}",
            f"CREATE POLICY tenant_subject_isolation ON public.{table} "
            f"USING ({predicate}) WITH CHECK ({predicate})",
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_tenant_data",
        ))

    statements.extend((
        "GRANT SELECT ON public.controlador_economic_calendar_observations TO controlador_tenant_data",
        "GRANT INSERT ON public.controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE ALL ON public.controlador_tenant_directory, public.controlador_tenant_memberships, public.controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON public.controlador_tenant_directory, public.controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT ON public.controlador_tenant_membership_audit TO controlador_identity_reader",
        "REVOKE ALL ON public.controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC, controlador_app, controlador_tenant_data, controlador_rls_verifier",
    ))
    return PostgresMigration(
        version=20,
        name="signed_tenant_subject_rls_all_tenant_tables",
        statements=tuple(statements),
    )

               OR (claims->>'exp')::BIGINT <= now_epoch
               OR (claims->>'iat')::BIGINT > now_epoch+5
               OR (claims->>'iat')::BIGINT < now_epoch-300
               OR (claims->>'exp')::BIGINT <= (claims->>'iat')::BIGINT
               OR (claims->>'exp')::BIGINT-(claims->>'iat')::BIGINT > 300 THEN
                RETURN NULL;
            END IF;
            RETURN jsonb_build_object(
                'tenant_id', claims->>'tenant_id',
                'subject_id', claims->>'sub',
                'issuer', claims->>'iss'
            );
        EXCEPTION WHEN OTHERS THEN
            RETURN NULL;
        END
        $function$
        """,
        "ALTER FUNCTION security.current_tenant_claims() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_tenant_claims() FROM PUBLIC",
        "GRANT USAGE ON SCHEMA security TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_claims() TO controlador_tenant_data",
        """
        CREATE OR REPLACE FUNCTION security.current_tenant_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'tenant_id' $function$
        """,
        """
        CREATE OR REPLACE FUNCTION security.current_subject_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'subject_id' $function$
        """,
        "REVOKE ALL ON FUNCTION security.current_tenant_id() FROM PUBLIC",
        "REVOKE ALL ON FUNCTION security.current_subject_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_rls_verifier",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_rls_verifier",
        """
        CREATE TABLE IF NOT EXISTS controlador_fiscal_owner_bindings (
            tenant_id TEXT NOT NULL,
            subject_id TEXT NOT NULL,
            owner_id TEXT NOT NULL UNIQUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (tenant_id, subject_id)
        )
        """,
        "REVOKE ALL ON controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON controlador_fiscal_owner_bindings TO controlador_rls_verifier",
        """
        CREATE OR REPLACE FUNCTION security.current_fiscal_owner_id()
        RETURNS TEXT LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, security, public
        AS $function$
            SELECT binding.owner_id
            FROM public.controlador_fiscal_owner_bindings AS binding
            WHERE binding.tenant_id = security.current_tenant_id()
              AND binding.subject_id = security.current_subject_id()
        $function$
        """,
        "ALTER FUNCTION security.current_fiscal_owner_id() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_fiscal_owner_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_fiscal_owner_id() TO controlador_tenant_data",
        # Assistant ownership is explicit. Legacy rows remain NULL/inaccessible
        # until an operator performs a separately reviewed ownership backfill.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_owner
        ON controlador_assistant_conversations(id,tenant_id,subject_id)
        """,
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_owner'
                  AND conrelid='public.controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_owner
                FOREIGN KEY (conversation_id,tenant_id,subject_id)
                REFERENCES controlador_assistant_conversations(id,tenant_id,subject_id)
                NOT VALID;
            END IF;
        END
        $$
        """,
        # Tenant-aware leases: old unowned rows are invisible to all app users.
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "CREATE INDEX IF NOT EXISTS idx_controlador_tenant_tf_lease_owner ON controlador_tenant_connection_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        "CREATE INDEX IF NOT EXISTS idx_controlador_market_tf_lease_owner ON controlador_market_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        # Role membership is the only app path to the tenant data grants.
        "GRANT controlador_tenant_data TO controlador_app",
    ]

    # The app role must never own a protected table: FORCE RLS does not protect
    # against a role that can change table ownership or policies.
    protected = (*_TENANT_SUBJECT_TABLES,
                 "controlador_tenant_connection_timeframe_processing_lease",
                 "controlador_market_timeframe_processing_lease",
                 "controlador_assistant_conversations",
                 "controlador_assistant_messages",
                 "controlador_fiscal_reserve_settings",
                 "controlador_fiscal_reserve_entries",
                 "controlador_fiscal_reserve_pending_foreign",
                 "controlador_fiscal_pending_reviews",
                 "controlador_fiscal_reserve_pending_domestic",
                 "controlador_fiscal_domestic_pending_reviews")
    protected_array = ",".join("'" + table + "'" for table in protected)
    statements.append(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM pg_class c
                JOIN pg_namespace n ON n.oid=c.relnamespace
                JOIN pg_roles r ON r.oid=c.relowner
                WHERE n.nspname='public'
                  AND c.relname = ANY(ARRAY[{protected_array}]::TEXT[])
                  AND r.rolname IN ('controlador_app','controlador_tenant_data')
            ) THEN
                RAISE EXCEPTION 'application/data role must not own any RLS-protected table';
            END IF;
        END
        $$
        """
    )

    for table in protected:
        if table in _TENANT_SUBJECT_TABLES or table.endswith("_processing_lease"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        elif table.startswith("controlador_assistant_"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        else:
            predicate = "owner_id = security.current_fiscal_owner_id()"
        statements.extend((
            f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY",
            f"DROP POLICY IF EXISTS tenant_subject_isolation ON public.{table}",
            f"CREATE POLICY tenant_subject_isolation ON public.{table} "
            f"USING ({predicate}) WITH CHECK ({predicate})",
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_tenant_data",
        ))

    statements.extend((
        "GRANT SELECT ON public.controlador_economic_calendar_observations TO controlador_tenant_data",
        "GRANT INSERT ON public.controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE ALL ON public.controlador_tenant_directory, public.controlador_tenant_memberships, public.controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON public.controlador_tenant_directory, public.controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT ON public.controlador_tenant_membership_audit TO controlador_identity_reader",
        "REVOKE ALL ON public.controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC, controlador_app, controlador_tenant_data, controlador_rls_verifier",
    ))
    return PostgresMigration(
        version=20,
        name="signed_tenant_subject_rls_all_tenant_tables",
        statements=tuple(statements),
    )

               OR (claims->>'exp')::BIGINT <= now_epoch
               OR (claims->>'iat')::BIGINT > now_epoch+5
               OR (claims->>'iat')::BIGINT < now_epoch-300
               OR (claims->>'exp')::BIGINT <= (claims->>'iat')::BIGINT
               OR (claims->>'exp')::BIGINT-(claims->>'iat')::BIGINT > 300 THEN
                RETURN NULL;
            END IF;
            RETURN jsonb_build_object(
                'tenant_id', claims->>'tenant_id',
                'subject_id', claims->>'sub',
                'issuer', claims->>'iss'
            );
        EXCEPTION WHEN OTHERS THEN
            RETURN NULL;
        END
        $function$
        """,
        "ALTER FUNCTION security.current_tenant_claims() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_tenant_claims() FROM PUBLIC",
        "GRANT USAGE ON SCHEMA security TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_claims() TO controlador_tenant_data",
        """
        CREATE OR REPLACE FUNCTION security.current_tenant_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'tenant_id' $function$
        """,
        """
        CREATE OR REPLACE FUNCTION security.current_subject_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'subject_id' $function$
        """,
        "REVOKE ALL ON FUNCTION security.current_tenant_id() FROM PUBLIC",
        "REVOKE ALL ON FUNCTION security.current_subject_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_rls_verifier",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_rls_verifier",
        "GRANT USAGE ON SCHEMA security TO controlador_tenant_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_claims() TO controlador_tenant_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_tenant_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_tenant_worker",
        """
        CREATE TABLE IF NOT EXISTS controlador_fiscal_owner_bindings (
            tenant_id TEXT NOT NULL,
            subject_id TEXT NOT NULL,
            owner_id TEXT NOT NULL UNIQUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (tenant_id, subject_id)
        )
        """,
        "REVOKE ALL ON controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON controlador_fiscal_owner_bindings TO controlador_rls_verifier",
        "GRANT SELECT, INSERT, UPDATE ON controlador_fiscal_owner_bindings TO controlador_fiscal_owner_admin",
        """
        CREATE OR REPLACE FUNCTION security.current_fiscal_owner_id()
        RETURNS TEXT LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, security, public
        AS $function$
            SELECT binding.owner_id
            FROM public.controlador_fiscal_owner_bindings AS binding
            WHERE binding.tenant_id = security.current_tenant_id()
              AND binding.subject_id = security.current_subject_id()
        $function$
        """,
        "ALTER FUNCTION security.current_fiscal_owner_id() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_fiscal_owner_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_fiscal_owner_id() TO controlador_tenant_data",
        # Assistant ownership is explicit. Legacy rows remain NULL/inaccessible
        # until an operator performs a separately reviewed ownership backfill.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_owner
        ON controlador_assistant_conversations(id,tenant_id,subject_id)
        """,
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_owner'
                  AND conrelid='public.controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_owner
                FOREIGN KEY (conversation_id,tenant_id,subject_id)
                REFERENCES controlador_assistant_conversations(id,tenant_id,subject_id)
                NOT VALID;
            END IF;
        END
        $$
        """,
        # Tenant-aware leases: old unowned rows are invisible to all app users.
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "CREATE INDEX IF NOT EXISTS idx_controlador_tenant_tf_lease_owner ON controlador_tenant_connection_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        "CREATE INDEX IF NOT EXISTS idx_controlador_market_tf_lease_owner ON controlador_market_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        # Role membership is the only app path to the tenant data grants.
        "GRANT controlador_tenant_data TO controlador_app",
    ]

    # The app role must never own a protected table: FORCE RLS does not protect
    # against a role that can change table ownership or policies.
    protected = (*_TENANT_SUBJECT_TABLES,
                 "controlador_tenant_connection_timeframe_processing_lease",
                 "controlador_market_timeframe_processing_lease",
                 "controlador_assistant_conversations",
                 "controlador_assistant_messages",
                 "controlador_fiscal_reserve_settings",
                 "controlador_fiscal_reserve_entries",
                 "controlador_fiscal_reserve_pending_foreign",
                 "controlador_fiscal_pending_reviews",
                 "controlador_fiscal_reserve_pending_domestic",
                 "controlador_fiscal_domestic_pending_reviews")
    protected_array = ",".join("'" + table + "'" for table in protected)
    statements.append(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM pg_class c
                JOIN pg_namespace n ON n.oid=c.relnamespace
                JOIN pg_roles r ON r.oid=c.relowner
                WHERE n.nspname='public'
                  AND c.relname = ANY(ARRAY[{protected_array}]::TEXT[])
                  AND r.rolname IN ('controlador_app','controlador_tenant_data')
            ) THEN
                RAISE EXCEPTION 'application/data role must not own any RLS-protected table';
            END IF;
        END
        $$
        """
    )

    for table in protected:
        if table in _TENANT_SUBJECT_TABLES or table.endswith("_processing_lease"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        elif table.startswith("controlador_assistant_"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        else:
            predicate = "owner_id = security.current_fiscal_owner_id()"
        statements.extend((
            f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY",
            f"DROP POLICY IF EXISTS tenant_subject_isolation ON public.{table}",
            f"CREATE POLICY tenant_subject_isolation ON public.{table} "
            f"USING ({predicate}) WITH CHECK ({predicate})",
        ))
        if table.endswith("_processing_lease"):
            statements.append(
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_tenant_worker"
            )
        elif table.endswith("_notification_outbox"):
            statements.extend((
                f"GRANT SELECT, INSERT ON public.{table} TO controlador_tenant_data",
                f"GRANT SELECT, UPDATE, DELETE ON public.{table} TO controlador_tenant_worker",
            ))
        else:
            statements.append(
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_tenant_data"
            )
            if "timeframe_" in table:
                statements.append(
                    f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_tenant_worker"
                )

    statements.extend((
        "GRANT SELECT ON public.controlador_economic_calendar_observations TO controlador_tenant_data",
        "GRANT INSERT ON public.controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE ALL ON public.controlador_tenant_directory, public.controlador_tenant_memberships, public.controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON public.controlador_tenant_directory, public.controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT ON public.controlador_tenant_membership_audit TO controlador_audit_reader",
        "GRANT SELECT, INSERT, UPDATE ON public.controlador_tenant_directory, public.controlador_tenant_memberships TO controlador_membership_admin",
        "GRANT INSERT ON public.controlador_tenant_membership_audit TO controlador_membership_admin",
        "REVOKE ALL ON public.controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "REVOKE CREATE ON SCHEMA security FROM controlador_tenant_worker, controlador_fiscal_owner_admin",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC, controlador_app, controlador_tenant_data, controlador_rls_verifier",
    ))
    return PostgresMigration(
        version=20,
        name="signed_tenant_subject_rls_all_tenant_tables",
        statements=tuple(statements),
    )

               OR (claims->>'iat') !~ '^[0-9]{1,12}
               OR (claims->>'exp')::BIGINT <= now_epoch
               OR (claims->>'iat')::BIGINT > now_epoch+5
               OR (claims->>'iat')::BIGINT < now_epoch-300
               OR (claims->>'exp')::BIGINT <= (claims->>'iat')::BIGINT
               OR (claims->>'exp')::BIGINT-(claims->>'iat')::BIGINT > 300 THEN
                RETURN NULL;
            END IF;
            RETURN jsonb_build_object(
                'tenant_id', claims->>'tenant_id',
                'subject_id', claims->>'sub',
                'issuer', claims->>'iss'
            );
        EXCEPTION WHEN OTHERS THEN
            RETURN NULL;
        END
        $function$
        """,
        "ALTER FUNCTION security.current_tenant_claims() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_tenant_claims() FROM PUBLIC",
        "GRANT USAGE ON SCHEMA security TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_claims() TO controlador_tenant_data",
        """
        CREATE OR REPLACE FUNCTION security.current_tenant_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'tenant_id' $function$
        """,
        """
        CREATE OR REPLACE FUNCTION security.current_subject_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'subject_id' $function$
        """,
        "REVOKE ALL ON FUNCTION security.current_tenant_id() FROM PUBLIC",
        "REVOKE ALL ON FUNCTION security.current_subject_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_rls_verifier",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_rls_verifier",
        """
        CREATE TABLE IF NOT EXISTS controlador_fiscal_owner_bindings (
            tenant_id TEXT NOT NULL,
            subject_id TEXT NOT NULL,
            owner_id TEXT NOT NULL UNIQUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (tenant_id, subject_id)
        )
        """,
        "REVOKE ALL ON controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON controlador_fiscal_owner_bindings TO controlador_rls_verifier",
        """
        CREATE OR REPLACE FUNCTION security.current_fiscal_owner_id()
        RETURNS TEXT LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, security, public
        AS $function$
            SELECT binding.owner_id
            FROM public.controlador_fiscal_owner_bindings AS binding
            WHERE binding.tenant_id = security.current_tenant_id()
              AND binding.subject_id = security.current_subject_id()
        $function$
        """,
        "ALTER FUNCTION security.current_fiscal_owner_id() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_fiscal_owner_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_fiscal_owner_id() TO controlador_tenant_data",
        # Assistant ownership is explicit. Legacy rows remain NULL/inaccessible
        # until an operator performs a separately reviewed ownership backfill.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_owner
        ON controlador_assistant_conversations(id,tenant_id,subject_id)
        """,
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_owner'
                  AND conrelid='public.controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_owner
                FOREIGN KEY (conversation_id,tenant_id,subject_id)
                REFERENCES controlador_assistant_conversations(id,tenant_id,subject_id)
                NOT VALID;
            END IF;
        END
        $$
        """,
        # Tenant-aware leases: old unowned rows are invisible to all app users.
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "CREATE INDEX IF NOT EXISTS idx_controlador_tenant_tf_lease_owner ON controlador_tenant_connection_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        "CREATE INDEX IF NOT EXISTS idx_controlador_market_tf_lease_owner ON controlador_market_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        # Role membership is the only app path to the tenant data grants.
        "GRANT controlador_tenant_data TO controlador_app",
    ]

    # The app role must never own a protected table: FORCE RLS does not protect
    # against a role that can change table ownership or policies.
    protected = (*_TENANT_SUBJECT_TABLES,
                 "controlador_tenant_connection_timeframe_processing_lease",
                 "controlador_market_timeframe_processing_lease",
                 "controlador_assistant_conversations",
                 "controlador_assistant_messages",
                 "controlador_fiscal_reserve_settings",
                 "controlador_fiscal_reserve_entries",
                 "controlador_fiscal_reserve_pending_foreign",
                 "controlador_fiscal_pending_reviews",
                 "controlador_fiscal_reserve_pending_domestic",
                 "controlador_fiscal_domestic_pending_reviews")
    protected_array = ",".join("'" + table + "'" for table in protected)
    statements.append(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM pg_class c
                JOIN pg_namespace n ON n.oid=c.relnamespace
                JOIN pg_roles r ON r.oid=c.relowner
                WHERE n.nspname='public'
                  AND c.relname = ANY(ARRAY[{protected_array}]::TEXT[])
                  AND r.rolname IN ('controlador_app','controlador_tenant_data')
            ) THEN
                RAISE EXCEPTION 'application/data role must not own any RLS-protected table';
            END IF;
        END
        $$
        """
    )

    for table in protected:
        if table in _TENANT_SUBJECT_TABLES or table.endswith("_processing_lease"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        elif table.startswith("controlador_assistant_"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        else:
            predicate = "owner_id = security.current_fiscal_owner_id()"
        statements.extend((
            f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY",
            f"DROP POLICY IF EXISTS tenant_subject_isolation ON public.{table}",
            f"CREATE POLICY tenant_subject_isolation ON public.{table} "
            f"USING ({predicate}) WITH CHECK ({predicate})",
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_tenant_data",
        ))

    statements.extend((
        "GRANT SELECT ON public.controlador_economic_calendar_observations TO controlador_tenant_data",
        "GRANT INSERT ON public.controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE ALL ON public.controlador_tenant_directory, public.controlador_tenant_memberships, public.controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON public.controlador_tenant_directory, public.controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT ON public.controlador_tenant_membership_audit TO controlador_identity_reader",
        "REVOKE ALL ON public.controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC, controlador_app, controlador_tenant_data, controlador_rls_verifier",
    ))
    return PostgresMigration(
        version=20,
        name="signed_tenant_subject_rls_all_tenant_tables",
        statements=tuple(statements),
    )

               OR (claims->>'exp')::BIGINT <= now_epoch
               OR (claims->>'iat')::BIGINT > now_epoch+5
               OR (claims->>'iat')::BIGINT < now_epoch-300
               OR (claims->>'exp')::BIGINT <= (claims->>'iat')::BIGINT
               OR (claims->>'exp')::BIGINT-(claims->>'iat')::BIGINT > 300 THEN
                RETURN NULL;
            END IF;
            RETURN jsonb_build_object(
                'tenant_id', claims->>'tenant_id',
                'subject_id', claims->>'sub',
                'issuer', claims->>'iss'
            );
        EXCEPTION WHEN OTHERS THEN
            RETURN NULL;
        END
        $function$
        """,
        "ALTER FUNCTION security.current_tenant_claims() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_tenant_claims() FROM PUBLIC",
        "GRANT USAGE ON SCHEMA security TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_claims() TO controlador_tenant_data",
        """
        CREATE OR REPLACE FUNCTION security.current_tenant_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'tenant_id' $function$
        """,
        """
        CREATE OR REPLACE FUNCTION security.current_subject_id()
        RETURNS TEXT LANGUAGE sql STABLE
        SET search_path = pg_catalog, security
        AS $function$ SELECT security.current_tenant_claims()->>'subject_id' $function$
        """,
        "REVOKE ALL ON FUNCTION security.current_tenant_id() FROM PUBLIC",
        "REVOKE ALL ON FUNCTION security.current_subject_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_tenant_data",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_rls_verifier",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_rls_verifier",
        """
        CREATE TABLE IF NOT EXISTS controlador_fiscal_owner_bindings (
            tenant_id TEXT NOT NULL,
            subject_id TEXT NOT NULL,
            owner_id TEXT NOT NULL UNIQUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (tenant_id, subject_id)
        )
        """,
        "REVOKE ALL ON controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON controlador_fiscal_owner_bindings TO controlador_rls_verifier",
        """
        CREATE OR REPLACE FUNCTION security.current_fiscal_owner_id()
        RETURNS TEXT LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, security, public
        AS $function$
            SELECT binding.owner_id
            FROM public.controlador_fiscal_owner_bindings AS binding
            WHERE binding.tenant_id = security.current_tenant_id()
              AND binding.subject_id = security.current_subject_id()
        $function$
        """,
        "ALTER FUNCTION security.current_fiscal_owner_id() OWNER TO controlador_rls_verifier",
        "REVOKE ALL ON FUNCTION security.current_fiscal_owner_id() FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.current_fiscal_owner_id() TO controlador_tenant_data",
        # Assistant ownership is explicit. Legacy rows remain NULL/inaccessible
        # until an operator performs a separately reviewed ownership backfill.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_owner
        ON controlador_assistant_conversations(id,tenant_id,subject_id)
        """,
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_owner'
                  AND conrelid='public.controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_owner
                FOREIGN KEY (conversation_id,tenant_id,subject_id)
                REFERENCES controlador_assistant_conversations(id,tenant_id,subject_id)
                NOT VALID;
            END IF;
        END
        $$
        """,
        # Tenant-aware leases: old unowned rows are invisible to all app users.
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_tenant_connection_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_market_timeframe_processing_lease ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "CREATE INDEX IF NOT EXISTS idx_controlador_tenant_tf_lease_owner ON controlador_tenant_connection_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        "CREATE INDEX IF NOT EXISTS idx_controlador_market_tf_lease_owner ON controlador_market_timeframe_processing_lease(tenant_id,subject_id,lease_key)",
        # Role membership is the only app path to the tenant data grants.
        "GRANT controlador_tenant_data TO controlador_app",
    ]

    # The app role must never own a protected table: FORCE RLS does not protect
    # against a role that can change table ownership or policies.
    protected = (*_TENANT_SUBJECT_TABLES,
                 "controlador_tenant_connection_timeframe_processing_lease",
                 "controlador_market_timeframe_processing_lease",
                 "controlador_assistant_conversations",
                 "controlador_assistant_messages",
                 "controlador_fiscal_reserve_settings",
                 "controlador_fiscal_reserve_entries",
                 "controlador_fiscal_reserve_pending_foreign",
                 "controlador_fiscal_pending_reviews",
                 "controlador_fiscal_reserve_pending_domestic",
                 "controlador_fiscal_domestic_pending_reviews")
    protected_array = ",".join("'" + table + "'" for table in protected)
    statements.append(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM pg_class c
                JOIN pg_namespace n ON n.oid=c.relnamespace
                JOIN pg_roles r ON r.oid=c.relowner
                WHERE n.nspname='public'
                  AND c.relname = ANY(ARRAY[{protected_array}]::TEXT[])
                  AND r.rolname IN ('controlador_app','controlador_tenant_data')
            ) THEN
                RAISE EXCEPTION 'application/data role must not own any RLS-protected table';
            END IF;
        END
        $$
        """
    )

    for table in protected:
        if table in _TENANT_SUBJECT_TABLES or table.endswith("_processing_lease"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        elif table.startswith("controlador_assistant_"):
            predicate = (
                "tenant_id = security.current_tenant_id() "
                "AND subject_id = security.current_subject_id()"
            )
        else:
            predicate = "owner_id = security.current_fiscal_owner_id()"
        statements.extend((
            f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY",
            f"DROP POLICY IF EXISTS tenant_subject_isolation ON public.{table}",
            f"CREATE POLICY tenant_subject_isolation ON public.{table} "
            f"USING ({predicate}) WITH CHECK ({predicate})",
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.{table} TO controlador_tenant_data",
        ))

    statements.extend((
        "GRANT SELECT ON public.controlador_economic_calendar_observations TO controlador_tenant_data",
        "GRANT INSERT ON public.controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE ALL ON public.controlador_tenant_directory, public.controlador_tenant_memberships, public.controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_tenant_data",
        "GRANT SELECT ON public.controlador_tenant_directory, public.controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT ON public.controlador_tenant_membership_audit TO controlador_identity_reader",
        "REVOKE ALL ON public.controlador_fiscal_owner_bindings FROM PUBLIC, controlador_app, controlador_tenant_data",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC, controlador_app, controlador_tenant_data, controlador_rls_verifier",
    ))
    return PostgresMigration(
        version=20,
        name="signed_tenant_subject_rls_all_tenant_tables",
        statements=tuple(statements),
    )
