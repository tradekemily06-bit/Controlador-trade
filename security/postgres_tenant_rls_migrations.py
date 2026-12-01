from __future__ import annotations

from security.postgres_schema_migrations import PostgresMigration


_DIRECT_TENANT_SUBJECT_TABLES = (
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

_ASSISTANT_TABLES = (
    "controlador_assistant_conversations",
    "controlador_assistant_messages",
)
_FISCAL_TABLES = (
    "controlador_fiscal_reserve_settings",
    "controlador_fiscal_reserve_entries",
    "controlador_fiscal_reserve_pending_foreign",
    "controlador_fiscal_pending_reviews",
    "controlador_fiscal_reserve_pending_domestic",
    "controlador_fiscal_domestic_pending_reviews",
)
_LEASE_TABLES = (
    "controlador_tenant_connection_timeframe_processing_lease",
    "controlador_market_timeframe_processing_lease",
)

_ROLE_SETUP = r"""
DO $roles$
DECLARE
    role_name TEXT;
BEGIN
    FOREACH role_name IN ARRAY ARRAY[
        'controlador_app',
        'controlador_worker',
        'controlador_identity_reader',
        'controlador_tenant_admin',
        'controlador_audit_reader',
        'controlador_calendar_ingester',
        'controlador_rls_verifier'
    ] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            RAISE EXCEPTION 'required database role % must be provisioned by the DBA before migrations', role_name;
        END IF;
    END LOOP;

    IF EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname IN ('controlador_app', 'controlador_worker',
                          'controlador_identity_reader', 'controlador_tenant_admin',
                          'controlador_audit_reader', 'controlador_calendar_ingester',
                          'controlador_rls_verifier')
          AND (rolsuper OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'application, worker, identity, admin, audit, ingester and verifier roles must not be SUPERUSER or BYPASSRLS';
    END IF;

    IF (SELECT rolcanlogin FROM pg_roles WHERE rolname='controlador_rls_verifier') THEN
        RAISE EXCEPTION 'controlador_rls_verifier must be NOLOGIN';
    END IF;
END
$roles$;
"""

_CLAIMS_FUNCTION = r"""
CREATE OR REPLACE FUNCTION security.current_verified_claims()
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
    issued_epoch BIGINT;
    expires_epoch BIGINT;
BEGIN
    assertion := current_setting('app.tenant_assertion', TRUE);
    IF assertion IS NULL OR length(assertion) > 8192
       OR length(assertion) - length(replace(assertion, '.', '')) <> 1 THEN
        RETURN NULL;
    END IF;

    payload_part := split_part(assertion, '.', 1);
    signature_part := split_part(assertion, '.', 2);
    IF payload_part !~ '^[A-Za-z0-9_-]+$'
       OR signature_part !~ '^[0-9a-f]{64}$' THEN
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

    expected_signature := security.hmac(
        convert_to(payload_part, 'UTF8'), signing_secret, 'sha256'
    );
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
       OR length(claims->>'tenant_id') > 256
       OR claims->>'exp' IS NULL
       OR claims->>'iat' IS NULL
       OR (claims->>'exp') !~ '^[0-9]{1,12} := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || (claims->>'tenant_id') || ':subject:' || (claims->>'subject_id'),
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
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
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )

       OR (claims->>'iat') !~ '^[0-9]{1,12}
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )
 THEN
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )

       OR (claims->>'iat') !~ '^[0-9]{1,12}

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )

       OR (claims->>'iat') !~ '^[0-9]{1,12}
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )
 THEN
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )
 THEN
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )

       OR (claims->>'iat') !~ '^[0-9]{1,12}
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )
 THEN
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )

       OR (claims->>'iat') !~ '^[0-9]{1,12} := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || (claims->>'tenant_id') || ':subject:' || (claims->>'subject_id'),
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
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
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )

       OR (claims->>'iat') !~ '^[0-9]{1,12}
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )
 THEN
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )

       OR (claims->>'iat') !~ '^[0-9]{1,12}

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )

       OR (claims->>'iat') !~ '^[0-9]{1,12}
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )
 THEN
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )
 THEN
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )

       OR (claims->>'iat') !~ '^[0-9]{1,12}
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )
 THEN
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )
 THEN
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || (claims->>'tenant_id') || ':subject:' || (claims->>'subject_id'),
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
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
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )

       OR (claims->>'iat') !~ '^[0-9]{1,12}
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )
 THEN
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )

       OR (claims->>'iat') !~ '^[0-9]{1,12}

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )

       OR (claims->>'iat') !~ '^[0-9]{1,12}
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )
 THEN
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )
 THEN
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )

       OR (claims->>'iat') !~ '^[0-9]{1,12}
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )
 THEN
        RETURN NULL;
    END IF;

    issued_epoch := (claims->>'iat')::BIGINT;
    expires_epoch := (claims->>'exp')::BIGINT;
    IF expires_epoch <= now_epoch
       OR issued_epoch > now_epoch + 5
       OR issued_epoch < now_epoch - 300
       OR expires_epoch <= issued_epoch
       OR expires_epoch - issued_epoch > 300 THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'tenant_id', claims->>'tenant_id',
        'subject_id', claims->>'sub',
        'issuer', trusted_issuer,
        'key_id', claims->>'kid'
    );
EXCEPTION WHEN OTHERS THEN
    RETURN NULL;
END
$function$;
"""

_TENANT_ACCESSORS = r"""
CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'tenant_id'
$function$;

CREATE OR REPLACE FUNCTION security.current_subject_id()
RETURNS TEXT
LANGUAGE sql
STABLE
SET search_path = pg_catalog, security
AS $function$
    SELECT security.current_verified_claims()->>'subject_id'
$function$;
"""

_SCOPE_TRIGGER_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION security.assign_assistant_parent_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := encode(
        security.digest(
            convert_to(
                'tenant:' || claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'assistant owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_assistant_message_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_fiscal_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
    expected_owner TEXT;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;

    expected_owner := 'tenant:' || encode(
        security.digest(
            convert_to(
                'controlador-trading:tenant-fiscal-owner:v1:tenant:' ||
                claims->>'tenant_id' || ':subject:' || claims->>'subject_id',
                'UTF8'
            ),
            'sha256'
        ),
        'hex'
    );
    IF NEW.owner_id IS DISTINCT FROM expected_owner THEN
        RAISE EXCEPTION 'fiscal owner does not match verified tenant subject';
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;

CREATE OR REPLACE FUNCTION security.assign_processing_lease_scope()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, security
AS $function$
DECLARE
    claims JSONB;
BEGIN
    claims := security.current_verified_claims();
    IF claims IS NULL THEN
        NEW.tenant_id := NULL;
        NEW.subject_id := NULL;
        RETURN NEW;
    END IF;
    NEW.tenant_id := claims->>'tenant_id';
    NEW.subject_id := claims->>'subject_id';
    RETURN NEW;
END
$function$;
"""

def _rls_statement(table: str) -> str:
    policy = f"{table}_tenant_subject_isolation"
    return f"""
DO $rls$
DECLARE
    target_schema TEXT := current_schema();
    owner_name TEXT;
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required RLS table %.% is missing', target_schema, '{table}';
    END IF;
    SELECT c.relowner::regrole::TEXT INTO owner_name
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname = target_schema AND c.relname = '{table}';
    IF owner_name IN ('controlador_app', 'controlador_worker') THEN
        RAISE EXCEPTION 'application or worker role must not own %.%', target_schema, '{table}';
    END IF;
    EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', target_schema, '{table}');
    EXECUTE format('DROP POLICY IF EXISTS %I ON %I.%I', '{policy}', target_schema, '{table}');
    EXECUTE format(
        'CREATE POLICY %I ON %I.%I USING (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id()) WITH CHECK (tenant_id = security.current_tenant_id() AND subject_id = security.current_subject_id())',
        '{policy}', target_schema, '{table}'
    );
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO controlador_app', target_schema, '{table}');
END
$rls$;
"""


def _trigger_statement(table: str, function: str, trigger: str) -> str:
    return f"""
DO $trigger$
DECLARE
    target_schema TEXT := current_schema();
BEGIN
    IF to_regclass(format('%I.%I', target_schema, '{table}')) IS NULL THEN
        RAISE EXCEPTION 'required security table %.% is missing', target_schema, '{table}';
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', '{trigger}', target_schema, '{table}');
    EXECUTE format(
        'CREATE TRIGGER %I BEFORE INSERT OR UPDATE ON %I.%I FOR EACH ROW EXECUTE FUNCTION security.{function}()',
        '{trigger}', target_schema, '{table}'
    );
END
$trigger$;
"""


def tenant_rls_migrations() -> tuple[PostgresMigration, ...]:
    """Install signed tenant+subject RLS on all tenant-owned PostgreSQL records."""
    statements: list[str] = [
        "CREATE SCHEMA IF NOT EXISTS security",
        "REVOKE CREATE ON SCHEMA security FROM PUBLIC",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security",
        """
        DO $extension$
        DECLARE installed_schema TEXT;
        BEGIN
            SELECT n.nspname INTO installed_schema
            FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
            WHERE e.extname='pgcrypto';
            IF installed_schema IS DISTINCT FROM 'security' THEN
                RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema';
            END IF;
        END
        $extension$;
        """,
        _ROLE_SETUP,
        """
        CREATE TABLE IF NOT EXISTS security.rls_signing_keys (
            key_id TEXT PRIMARY KEY CHECK (length(key_id) BETWEEN 1 AND 64),
            secret BYTEA NOT NULL CHECK (octet_length(secret) >= 32),
            issuer TEXT NOT NULL CHECK (length(issuer) BETWEEN 1 AND 512),
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "REVOKE ALL ON security.rls_signing_keys FROM PUBLIC, controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier",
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
        "REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier",
        _CLAIMS_FUNCTION,
        "ALTER FUNCTION security.current_verified_claims() OWNER TO controlador_rls_verifier",
        _TENANT_ACCESSORS,
        _SCOPE_TRIGGER_FUNCTIONS,
        "GRANT EXECUTE ON FUNCTION security.current_verified_claims() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.current_subject_id() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_parent_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_assistant_message_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_fiscal_scope() TO controlador_app, controlador_worker",
        "GRANT EXECUTE ON FUNCTION security.assign_processing_lease_scope() TO controlador_app, controlador_worker",
        "REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier",
        """
        DO $schema_grants$
        DECLARE target_schema TEXT := current_schema();
        BEGIN
            EXECUTE format(
                'GRANT USAGE ON SCHEMA %I TO controlador_app, controlador_worker, controlador_identity_reader, controlador_tenant_admin, controlador_audit_reader, controlador_calendar_ingester',
                target_schema
            );
        END
        $schema_grants$;
        """,
        "GRANT USAGE ON SCHEMA security TO controlador_app, controlador_worker",
        # Assistant ownership becomes a database-enforced tenant+subject relation.
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
        "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_assistant_conversation_scope
        ON controlador_assistant_conversations (tenant_id, subject_id, id)
        """,
        """
        DO $fk$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname='fk_controlador_assistant_message_scope'
                  AND conrelid='controlador_assistant_messages'::regclass
            ) THEN
                ALTER TABLE controlador_assistant_messages
                ADD CONSTRAINT fk_controlador_assistant_message_scope
                FOREIGN KEY (tenant_id, subject_id, conversation_id)
                REFERENCES controlador_assistant_conversations(tenant_id, subject_id, id)
                ON DELETE CASCADE NOT VALID;
            END IF;
        END
        $fk$;
        """,
        "ALTER TABLE controlador_assistant_messages VALIDATE CONSTRAINT fk_controlador_assistant_message_scope",
        _trigger_statement("controlador_assistant_conversations", "assign_assistant_parent_scope", "trg_assistant_parent_scope"),
        _trigger_statement("controlador_assistant_messages", "assign_assistant_message_scope", "trg_assistant_message_scope"),
        # Fiscal owner_id is retained for compatibility, but is now cryptographically tied to the verified context.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _FISCAL_TABLES
        ],
        *[
            _trigger_statement(table, "assign_fiscal_scope", f"trg_{table}_scope")
            for table in _FISCAL_TABLES
        ],
        # Processing leases are private to the signed tenant+subject that owns the job.
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS tenant_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS subject_id TEXT"
            for table in _LEASE_TABLES
        ],
        *[
            _trigger_statement(table, "assign_processing_lease_scope", f"trg_{table}_scope")
            for table in _LEASE_TABLES
        ],
        # The 21 ordinary tenant records.
        *[_rls_statement(table) for table in _DIRECT_TENANT_SUBJECT_TABLES],
        # Assistant, fiscal and worker lease records use the same verified predicate.
        *[_rls_statement(table) for table in _ASSISTANT_TABLES],
        *[_rls_statement(table) for table in _FISCAL_TABLES],
        *[_rls_statement(table) for table in _LEASE_TABLES],
        # Workers receive only the queues, leases and evidence tables their handlers need.
        *[
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO controlador_worker"
            for table in (
                "controlador_tenant_notification_outbox",
                "controlador_tenant_oauth_tokens",
                "controlador_tenant_signal_evidence",
                "controlador_tenant_signal_outcomes",
                "controlador_tenant_connection_timeframe_watch",
                "controlador_tenant_connection_timeframe_results",
                "controlador_tenant_connection_timeframe_processing_lease",
                "controlador_tenant_connection_notification_outbox",
                "controlador_market_timeframe_watch_v2",
                "controlador_market_timeframe_results_v2",
                "controlador_market_timeframe_processing_lease",
                "controlador_tenant_news_evidence",
                "controlador_tenant_market_snapshots",
                "controlador_tenant_strategy_experiment_locks",
                "controlador_tenant_strategy_trials",
                "controlador_tenant_strategy_robustness_assessments",
                "controlador_tenant_operation_learning_locks",
                "controlador_tenant_operation_learning",
            )
        ],
        # Control-plane membership is never available to ordinary app/worker sessions.
        "REVOKE ALL ON controlador_tenant_directory, controlador_tenant_memberships, controlador_tenant_membership_audit FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_identity_reader",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON controlador_tenant_directory, controlador_tenant_memberships TO controlador_tenant_admin",
        "GRANT INSERT ON controlador_tenant_membership_audit TO controlador_tenant_admin",
        "GRANT SELECT ON controlador_tenant_membership_audit TO controlador_audit_reader",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_tenant_membership_audit FROM controlador_tenant_admin, controlador_audit_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_tenant_membership_audit_audit_id_seq TO controlador_tenant_admin",
        # Economic calendar is global reference evidence: app reads, ingester inserts, nobody updates/deletes.
        "REVOKE ALL ON controlador_economic_calendar_observations FROM PUBLIC, controlador_app, controlador_worker",
        "GRANT SELECT ON controlador_economic_calendar_observations TO controlador_app, controlador_worker",
        "GRANT INSERT ON controlador_economic_calendar_observations TO controlador_calendar_ingester",
        "REVOKE UPDATE, DELETE, TRUNCATE ON controlador_economic_calendar_observations FROM controlador_app, controlador_worker, controlador_calendar_ingester",
        # App and worker roles cannot administer role membership or access verifier secrets.
        "REVOKE controlador_tenant_admin, controlador_rls_verifier FROM controlador_app, controlador_worker, controlador_identity_reader",
        "GRANT USAGE, SELECT ON SEQUENCE controlador_assistant_messages_id_seq TO controlador_app, controlador_worker",
        """
        DO $guard$
        DECLARE target_schema TEXT := current_schema(); role_owner TEXT;
        BEGIN
            SELECT rolname INTO role_owner FROM pg_roles
            WHERE rolname='controlador_app' AND (rolsuper OR rolbypassrls);
            IF role_owner IS NOT NULL THEN
                RAISE EXCEPTION 'controlador_app must be neither SUPERUSER nor BYPASSRLS';
            END IF;
        END
        $guard$;
        """,
    ]
    return (
        PostgresMigration(
            version=20,
            name="signed_tenant_subject_rls_all_tenant_tables",
            statements=tuple(statements),
        ),
    )
