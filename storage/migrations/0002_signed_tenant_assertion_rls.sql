-- Security hardening prototype. Apply only after reviewing role names and
-- provisioning a matching HMAC key in a secret manager and this protected table.
-- Run as a dedicated migration owner, never as the application role.

CREATE SCHEMA IF NOT EXISTS security;
REVOKE CREATE ON SCHEMA security FROM PUBLIC;
REVOKE CREATE ON SCHEMA security FROM controlador_app;
CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA security;
DO $$
DECLARE extension_schema TEXT;
BEGIN
    SELECT namespace.nspname INTO extension_schema
    FROM pg_extension AS extension
    JOIN pg_namespace AS namespace ON namespace.oid = extension.extnamespace
    WHERE extension.extname = 'pgcrypto';
    IF extension_schema IS DISTINCT FROM 'security' THEN
        RAISE EXCEPTION 'pgcrypto must be installed in the locked security schema; relocate it only after DBA review';
    END IF;
END
$$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'controlador_rls_verifier') THEN
        CREATE ROLE controlador_rls_verifier NOLOGIN NOSUPERUSER NOCREATEDB
            NOCREATEROLE NOINHERIT NOBYPASSRLS;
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

REVOKE ALL ON security.rls_signing_keys FROM PUBLIC;
REVOKE ALL ON security.rls_signing_keys FROM controlador_app;
GRANT USAGE, CREATE ON SCHEMA security TO controlador_rls_verifier;
GRANT SELECT ON security.rls_signing_keys TO controlador_rls_verifier;

-- Full-scan XOR comparison reduces data-dependent early exits; PostgreSQL/PLpgSQL
-- does not provide a formal constant-time execution guarantee. Treat this as
-- defense-in-depth, not as a substitute for a reviewed cryptographic primitive.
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
$function$;
REVOKE ALL ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION security.bytea_equal_full_scan(BYTEA, BYTEA) TO controlador_rls_verifier;

CREATE OR REPLACE FUNCTION security.current_tenant_id()
RETURNS TEXT
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, security, public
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

    IF signing_secret IS NULL THEN
        RETURN NULL;
    END IF;

    expected_signature := security.hmac(convert_to(payload_part, 'UTF8'), signing_secret, 'sha256');
    supplied_signature := decode(signature_part, 'hex');
    IF NOT security.bytea_equal_full_scan(expected_signature, supplied_signature) THEN
        RETURN NULL;
    END IF;

    IF claims->>'aud' IS DISTINCT FROM 'controlador-postgres-rls'
       OR claims->>'iss' IS DISTINCT FROM trusted_issuer
       OR claims->>'sub' IS NULL OR claims->>'sub' = ''
       OR claims->>'tenant_id' IS NULL OR claims->>'tenant_id' = ''
       OR (claims->>'exp') !~ '^[0-9]{1,12}$'
       OR (claims->>'exp')::BIGINT <= extract(epoch FROM statement_timestamp())::BIGINT
       OR (claims->>'iat') !~ '^[0-9]{1,12}$'
       OR (claims->>'iat')::BIGINT > extract(epoch FROM statement_timestamp())::BIGINT + 5
       OR (claims->>'iat')::BIGINT < extract(epoch FROM statement_timestamp())::BIGINT - 300
       OR (claims->>'exp')::BIGINT <= (claims->>'iat')::BIGINT
       OR (claims->>'exp')::BIGINT - (claims->>'iat')::BIGINT > 300 THEN
        RETURN NULL;
    END IF;

    token_tenant := claims->>'tenant_id';
    RETURN token_tenant;
EXCEPTION WHEN OTHERS THEN
    -- Fail closed for malformed tokens, decoding errors, missing keys, etc.
    RETURN NULL;
END
$function$;

ALTER FUNCTION security.current_tenant_id() OWNER TO controlador_rls_verifier;
REVOKE CREATE ON SCHEMA security FROM controlador_rls_verifier;
REVOKE ALL ON FUNCTION security.current_tenant_id() FROM PUBLIC;
GRANT USAGE ON SCHEMA security TO controlador_app;
GRANT EXECUTE ON FUNCTION security.current_tenant_id() TO controlador_app;

DROP POLICY IF EXISTS ecosystem_records_tenant_isolation ON public.ecosystem_records;
CREATE POLICY ecosystem_records_tenant_isolation
    ON public.ecosystem_records
    USING (tenant_id = security.current_tenant_id())
    WITH CHECK (tenant_id = security.current_tenant_id());

-- The deployment operator must insert the matching key out-of-band:
-- INSERT INTO security.rls_signing_keys(key_id, secret)
-- VALUES ('active-key-id', decode('<64+ hex chars>', 'hex'));
-- Never commit a real key. Keep the signing key in the application secret
-- manager and the verification copy in this table. The runtime role gets no
-- SELECT/INSERT/UPDATE/DELETE rights on the key table.
