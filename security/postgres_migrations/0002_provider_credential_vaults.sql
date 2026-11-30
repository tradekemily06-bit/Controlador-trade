-- Provider credential vaults. Apply as a dedicated migration owner.
BEGIN;

CREATE TABLE IF NOT EXISTS controlador_oauth_states (
    state_hash TEXT PRIMARY KEY CHECK (state_hash ~ '^[0-9a-f]{64}$'),
    tenant_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    connection_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    consumed_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_controlador_oauth_states_scope
    ON controlador_oauth_states (tenant_id, subject_id, connection_id);
CREATE INDEX IF NOT EXISTS idx_controlador_oauth_states_expiry
    ON controlador_oauth_states (expires_at) WHERE consumed_at IS NULL;
ALTER TABLE controlador_oauth_states ENABLE ROW LEVEL SECURITY;
ALTER TABLE controlador_oauth_states FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS controlador_oauth_states_owner ON controlador_oauth_states;
CREATE POLICY controlador_oauth_states_owner ON controlador_oauth_states
    USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
       AND subject_id = NULLIF(current_setting('app.subject_id', true), ''))
    WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
       AND subject_id = NULLIF(current_setting('app.subject_id', true), ''));

CREATE OR REPLACE FUNCTION controlador_consume_oauth_state(p_state_hash TEXT)
RETURNS TABLE (tenant_id TEXT, subject_id TEXT, connection_id TEXT, provider_id TEXT)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path FROM CURRENT
AS $$
DECLARE
    consumed controlador_oauth_states%ROWTYPE;
BEGIN
    IF p_state_hash IS NULL OR p_state_hash !~ '^[0-9a-f]{64}$' THEN
        RETURN;
    END IF;
    UPDATE controlador_oauth_states AS s
       SET consumed_at = CURRENT_TIMESTAMP
     WHERE s.state_hash = p_state_hash
       AND s.consumed_at IS NULL
       AND s.expires_at > CURRENT_TIMESTAMP
    RETURNING s.* INTO consumed;
    IF NOT FOUND THEN
        RETURN;
    END IF;
    tenant_id := consumed.tenant_id;
    subject_id := consumed.subject_id;
    connection_id := consumed.connection_id;
    provider_id := consumed.provider_id;
    RETURN NEXT;
END;
$$;
REVOKE ALL ON FUNCTION controlador_consume_oauth_state(TEXT) FROM PUBLIC;

CREATE OR REPLACE FUNCTION controlador_resolve_mt5_relay_token(p_token_hash TEXT)
RETURNS TABLE (tenant_id TEXT, subject_id TEXT, connection_id TEXT)
LANGUAGE sql SECURITY DEFINER
SET search_path FROM CURRENT
AS $
    SELECT r.tenant_id, r.subject_id, r.connection_id
      FROM controlador_mt5_relay_tokens AS r
     WHERE r.token_hash = p_token_hash
       AND r.revoked_at IS NULL
       AND p_token_hash ~ '^[0-9a-f]{64}

CREATE TABLE IF NOT EXISTS controlador_oauth_tokens (
    tenant_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    connection_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    key_id TEXT NOT NULL CHECK (length(key_id) BETWEEN 1 AND 256),
    ciphertext BYTEA NOT NULL CHECK (octet_length(ciphertext) > 0),
    expires_at TIMESTAMPTZ,
    scopes JSONB NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(scopes) = 'array'),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    revoked_at TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, subject_id, connection_id)
);
CREATE INDEX IF NOT EXISTS idx_controlador_oauth_tokens_refresh
    ON controlador_oauth_tokens (tenant_id, subject_id, expires_at)
    WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_controlador_oauth_tokens_provider
    ON controlador_oauth_tokens (provider_id, tenant_id, subject_id)
    WHERE revoked_at IS NULL;
ALTER TABLE controlador_oauth_tokens ENABLE ROW LEVEL SECURITY;
ALTER TABLE controlador_oauth_tokens FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS controlador_oauth_tokens_owner ON controlador_oauth_tokens;
CREATE POLICY controlador_oauth_tokens_owner ON controlador_oauth_tokens
    USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
       AND subject_id = NULLIF(current_setting('app.subject_id', true), ''))
    WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
       AND subject_id = NULLIF(current_setting('app.subject_id', true), ''));

CREATE TABLE IF NOT EXISTS controlador_mt5_relay_tokens (
    token_hash TEXT PRIMARY KEY CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    tenant_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    connection_id TEXT NOT NULL,
    source_id TEXT NOT NULL CHECK (source_id ~ '^mt5_[a-f0-9]{32}$'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    revoked_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_controlador_mt5_relay_scope
    ON controlador_mt5_relay_tokens (tenant_id, subject_id, connection_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_mt5_relay_active
    ON controlador_mt5_relay_tokens (tenant_id, subject_id, connection_id)
    WHERE revoked_at IS NULL;
ALTER TABLE controlador_mt5_relay_tokens ENABLE ROW LEVEL SECURITY;
ALTER TABLE controlador_mt5_relay_tokens FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS controlador_mt5_relay_owner ON controlador_mt5_relay_tokens;
CREATE POLICY controlador_mt5_relay_owner ON controlador_mt5_relay_tokens
    USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
       AND subject_id = NULLIF(current_setting('app.subject_id', true), ''))
    WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
       AND subject_id = NULLIF(current_setting('app.subject_id', true), ''));

COMMIT;

     LIMIT 1
$;
REVOKE ALL ON FUNCTION controlador_resolve_mt5_relay_token(TEXT) FROM PUBLIC;

CREATE OR REPLACE FUNCTION controlador_list_oauth_refresh_owners(p_limit INTEGER)
RETURNS TABLE (tenant_id TEXT, subject_id TEXT)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path FROM CURRENT
AS $
BEGIN
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 1000 THEN
        RAISE EXCEPTION 'invalid owner enumeration limit' USING ERRCODE = '22023';
    END IF;
    RETURN QUERY
        SELECT DISTINCT t.tenant_id, t.subject_id
          FROM controlador_oauth_tokens AS t
         WHERE t.provider_id = 'ctrader_open_api'
           AND t.revoked_at IS NULL
         ORDER BY t.tenant_id, t.subject_id
         LIMIT p_limit + 1;
END;
$;
REVOKE ALL ON FUNCTION controlador_list_oauth_refresh_owners(INTEGER) FROM PUBLIC;

CREATE TABLE IF NOT EXISTS controlador_oauth_tokens (
    tenant_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    connection_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    key_id TEXT NOT NULL CHECK (length(key_id) BETWEEN 1 AND 256),
    ciphertext BYTEA NOT NULL CHECK (octet_length(ciphertext) > 0),
    expires_at TIMESTAMPTZ,
    scopes JSONB NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(scopes) = 'array'),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    revoked_at TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, subject_id, connection_id)
);
CREATE INDEX IF NOT EXISTS idx_controlador_oauth_tokens_refresh
    ON controlador_oauth_tokens (tenant_id, subject_id, expires_at)
    WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_controlador_oauth_tokens_provider
    ON controlador_oauth_tokens (provider_id, tenant_id, subject_id)
    WHERE revoked_at IS NULL;
ALTER TABLE controlador_oauth_tokens ENABLE ROW LEVEL SECURITY;
ALTER TABLE controlador_oauth_tokens FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS controlador_oauth_tokens_owner ON controlador_oauth_tokens;
CREATE POLICY controlador_oauth_tokens_owner ON controlador_oauth_tokens
    USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
       AND subject_id = NULLIF(current_setting('app.subject_id', true), ''))
    WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
       AND subject_id = NULLIF(current_setting('app.subject_id', true), ''));

CREATE TABLE IF NOT EXISTS controlador_mt5_relay_tokens (
    token_hash TEXT PRIMARY KEY CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    tenant_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    connection_id TEXT NOT NULL,
    source_id TEXT NOT NULL CHECK (source_id ~ '^mt5_[a-f0-9]{32}$'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    revoked_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_controlador_mt5_relay_scope
    ON controlador_mt5_relay_tokens (tenant_id, subject_id, connection_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_controlador_mt5_relay_active
    ON controlador_mt5_relay_tokens (tenant_id, subject_id, connection_id)
    WHERE revoked_at IS NULL;
ALTER TABLE controlador_mt5_relay_tokens ENABLE ROW LEVEL SECURITY;
ALTER TABLE controlador_mt5_relay_tokens FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS controlador_mt5_relay_owner ON controlador_mt5_relay_tokens;
CREATE POLICY controlador_mt5_relay_owner ON controlador_mt5_relay_tokens
    USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
       AND subject_id = NULLIF(current_setting('app.subject_id', true), ''))
    WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
       AND subject_id = NULLIF(current_setting('app.subject_id', true), ''));

COMMIT;
