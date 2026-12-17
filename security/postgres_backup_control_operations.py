from __future__ import annotations

from security.postgres_backup_control_migrations import BackupControlMigration


def backup_control_operation_migrations() -> tuple[BackupControlMigration, ...]:
    """Global migration version 2: policy-gated schedule and worker transitions.

    No operational policy is seeded. Every mutating function fails closed until
    an authorized schedule administrator explicitly configures the policy row.
    """
    return (
        BackupControlMigration(
            version=2,
            name="backup_control_policy_and_worker_operations",
            statements=(
                """
                DO $crypto$
                BEGIN
                    IF to_regprocedure('public.gen_random_bytes(integer)') IS NULL
                       OR to_regprocedure('public.digest(bytea,text)') IS NULL
                    THEN
                        RAISE EXCEPTION
                            'pgcrypto gen_random_bytes and digest functions must be pre-provisioned in public';
                    END IF;
                END
                $crypto$
                """,
                """
                CREATE TABLE backup_control.backup_policy (
                    singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
                    max_materialize_batch INTEGER NOT NULL CHECK (max_materialize_batch > 0),
                    max_catchup_occurrences INTEGER NOT NULL CHECK (max_catchup_occurrences > 0),
                    max_schedule_interval_seconds BIGINT NOT NULL CHECK (max_schedule_interval_seconds > 0),
                    lease_duration_seconds BIGINT NOT NULL CHECK (lease_duration_seconds > 0),
                    max_attempts INTEGER NOT NULL CHECK (max_attempts > 0),
                    retry_base_seconds BIGINT NOT NULL CHECK (retry_base_seconds > 0),
                    retry_max_seconds BIGINT NOT NULL CHECK (retry_max_seconds >= retry_base_seconds),
                    retryable_error_codes TEXT[] NOT NULL
                        CHECK (
                            cardinality(retryable_error_codes) > 0
                            AND array_position(retryable_error_codes, NULL) IS NULL
                        ),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    updated_by TEXT NOT NULL CHECK (length(updated_by) BETWEEN 1 AND 200)
                )
                """,
                """
                CREATE TABLE backup_control.backup_schedule_audit (
                    audit_id UUID PRIMARY KEY,
                    schedule_id UUID NOT NULL
                        REFERENCES backup_control.backup_schedules(schedule_id)
                        ON DELETE RESTRICT,
                    action TEXT NOT NULL
                        CHECK (action IN ('CREATED', 'ENABLED', 'DISABLED')),
                    enabled BOOLEAN NOT NULL,
                    interval_seconds BIGINT NOT NULL CHECK (interval_seconds > 0),
                    policy_version TEXT NOT NULL
                        CHECK (length(policy_version) BETWEEN 1 AND 80),
                    changed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    changed_by TEXT NOT NULL
                        CHECK (length(changed_by) BETWEEN 1 AND 200)
                )
                """,
                """
                CREATE INDEX backup_schedule_audit_schedule_idx
                ON backup_control.backup_schedule_audit (schedule_id, changed_at DESC)
                """,
                """
                CREATE FUNCTION backup_control.configure_backup_policy(
                    p_max_materialize_batch INTEGER,
                    p_max_catchup_occurrences INTEGER,
                    p_max_schedule_interval_seconds BIGINT,
                    p_lease_duration_seconds BIGINT,
                    p_max_attempts INTEGER,
                    p_retry_base_seconds BIGINT,
                    p_retry_max_seconds BIGINT,
                    p_retryable_error_codes TEXT[]
                )
                RETURNS VOID
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog, backup_control
                AS $function$
                BEGIN
                    IF NOT pg_has_role(session_user, 'controlador_backup_schedule_admin', 'MEMBER') THEN
                        RAISE EXCEPTION 'schedule administrator identity required';
                    END IF;
                    IF p_max_materialize_batch IS NULL OR p_max_materialize_batch <= 0
                       OR p_max_catchup_occurrences IS NULL OR p_max_catchup_occurrences <= 0
                       OR p_max_schedule_interval_seconds IS NULL OR p_max_schedule_interval_seconds <= 0
                       OR p_lease_duration_seconds IS NULL OR p_lease_duration_seconds <= 0
                       OR p_max_attempts IS NULL OR p_max_attempts <= 0
                       OR p_retry_base_seconds IS NULL OR p_retry_base_seconds <= 0
                       OR p_retry_max_seconds IS NULL OR p_retry_max_seconds < p_retry_base_seconds
                       OR p_retryable_error_codes IS NULL
                       OR cardinality(p_retryable_error_codes) = 0
                       OR array_position(p_retryable_error_codes, NULL) IS NOT NULL
                       OR EXISTS (
                            SELECT 1
                            FROM unnest(p_retryable_error_codes) AS codes(code)
                            WHERE code !~ '^[A-Z0-9_]{1,80}
                        RAISE EXCEPTION 'backup policy values are invalid';
                    END IF;
                    INSERT INTO backup_control.backup_policy (
                        singleton, max_materialize_batch, max_catchup_occurrences,
                        max_schedule_interval_seconds, lease_duration_seconds,
                        max_attempts, retry_base_seconds, retry_max_seconds,
                        retryable_error_codes, updated_at, updated_by
                    ) VALUES (
                        TRUE, p_max_materialize_batch, p_max_catchup_occurrences,
                        p_max_schedule_interval_seconds, p_lease_duration_seconds,
                        p_max_attempts, p_retry_base_seconds, p_retry_max_seconds,
                        p_retryable_error_codes, clock_timestamp(), session_user
                    )
                    ON CONFLICT (singleton) DO UPDATE SET
                        max_materialize_batch = EXCLUDED.max_materialize_batch,
                        max_catchup_occurrences = EXCLUDED.max_catchup_occurrences,
                        max_schedule_interval_seconds = EXCLUDED.max_schedule_interval_seconds,
                        lease_duration_seconds = EXCLUDED.lease_duration_seconds,
                        max_attempts = EXCLUDED.max_attempts,
                        retry_base_seconds = EXCLUDED.retry_base_seconds,
                        retry_max_seconds = EXCLUDED.retry_max_seconds,
                        retryable_error_codes = EXCLUDED.retryable_error_codes,
                        updated_at = clock_timestamp(),
                        updated_by = session_user;
                END
                $function$
                """,
                """
                CREATE FUNCTION backup_control.create_backup_schedule(
                    p_interval_seconds BIGINT,
                    p_policy_version TEXT
                )
                RETURNS UUID
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog, backup_control
                AS $function$
                DECLARE
                    v_schedule_id UUID := gen_random_uuid();
                    v_policy backup_control.backup_policy%ROWTYPE;
                BEGIN
                    IF NOT pg_has_role(session_user, 'controlador_backup_schedule_admin', 'MEMBER') THEN
                        RAISE EXCEPTION 'schedule administrator identity required';
                    END IF;
                    SELECT * INTO v_policy
                    FROM backup_control.backup_policy
                    WHERE singleton = TRUE
                    FOR SHARE;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'backup policy must be explicitly configured before schedules are created';
                    END IF;
                    IF p_interval_seconds IS NULL OR p_interval_seconds <= 0
                       OR p_interval_seconds > v_policy.max_schedule_interval_seconds
                       OR p_policy_version IS NULL
                       OR length(p_policy_version) NOT BETWEEN 1 AND 80
                    THEN
                        RAISE EXCEPTION 'backup schedule parameters violate configured policy';
                    END IF;
                    INSERT INTO backup_control.backup_schedules (
                        schedule_id, enabled, schedule_kind, interval_seconds,
                        next_run_at, policy_version, created_by
                    ) VALUES (
                        v_schedule_id, TRUE, 'INTERVAL', p_interval_seconds,
                        clock_timestamp() + make_interval(secs => p_interval_seconds::DOUBLE PRECISION),
                        p_policy_version, session_user
                    );
                    INSERT INTO backup_control.backup_schedule_audit (
                        audit_id, schedule_id, action, enabled,
                        interval_seconds, policy_version, changed_by
                    ) VALUES (
                        gen_random_uuid(), v_schedule_id, 'CREATED', TRUE,
                        p_interval_seconds, p_policy_version, session_user
                    );
                    RETURN v_schedule_id;
                END
                $function$
                """,
                """
                CREATE FUNCTION backup_control.set_backup_schedule_enabled(
                    p_schedule_id UUID,
                    p_enabled BOOLEAN
                )
                RETURNS BOOLEAN
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog, backup_control
                AS $function$
                DECLARE
                    v_schedule backup_control.backup_schedules%ROWTYPE;
                BEGIN
                    IF NOT pg_has_role(session_user, 'controlador_backup_schedule_admin', 'MEMBER') THEN
                        RAISE EXCEPTION 'schedule administrator identity required';
                    END IF;
                    IF p_schedule_id IS NULL OR p_enabled IS NULL THEN
                        RAISE EXCEPTION 'schedule identifier and enabled state are required';
                    END IF;
                    UPDATE backup_control.backup_schedules
                    SET enabled = p_enabled, updated_at = clock_timestamp()
                    WHERE schedule_id = p_schedule_id
                    RETURNING * INTO v_schedule;
                    IF NOT FOUND THEN
                        RETURN FALSE;
                    END IF;
                    INSERT INTO backup_control.backup_schedule_audit (
                        audit_id, schedule_id, action, enabled,
                        interval_seconds, policy_version, changed_by
                    ) VALUES (
                        gen_random_uuid(), v_schedule.schedule_id,
                        CASE WHEN p_enabled THEN 'ENABLED' ELSE 'DISABLED' END,
                        v_schedule.enabled, v_schedule.interval_seconds,
                        v_schedule.policy_version, session_user
                    );
                    RETURN TRUE;
                END
                $function$
                """,
                """
                CREATE FUNCTION backup_control.materialize_due_occurrences()
                RETURNS INTEGER
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog, backup_control
                AS $function$
                DECLARE
                    v_policy backup_control.backup_policy%ROWTYPE;
                    v_inserted INTEGER := 0;
                BEGIN
                    IF NOT pg_has_role(session_user, 'controlador_backup_worker', 'MEMBER') THEN
                        RAISE EXCEPTION 'backup worker identity required';
                    END IF;
                    SELECT * INTO v_policy
                    FROM backup_control.backup_policy
                    WHERE singleton = TRUE
                    FOR SHARE;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'backup policy is not configured';
                    END IF;

                    WITH due AS (
                        SELECT s.schedule_id, s.next_run_at, s.interval_seconds,
                               LEAST(
                                   floor(extract(epoch FROM (clock_timestamp() - s.next_run_at))
                                       / s.interval_seconds) + 1,
                                   v_policy.max_catchup_occurrences
                               )::BIGINT AS occurrence_count
                        FROM backup_control.backup_schedules AS s
                        WHERE s.enabled AND s.next_run_at <= clock_timestamp()
                        ORDER BY s.next_run_at, s.schedule_id
                        LIMIT v_policy.max_materialize_batch
                        FOR UPDATE SKIP LOCKED
                    ),
                    inserted AS (
                        INSERT INTO backup_control.backup_runs (
                            run_id, schedule_id, scheduled_for, status,
                            attempt_count, available_at
                        )
                        SELECT
                            gen_random_uuid(),
                            due.schedule_id,
                            due.next_run_at + make_interval(
                                secs => occurrence_number::DOUBLE PRECISION * due.interval_seconds::DOUBLE PRECISION
                            ),
                            'PENDING',
                            0,
                            clock_timestamp()
                        FROM due
                        CROSS JOIN LATERAL generate_series(0, due.occurrence_count - 1) AS occurrences(occurrence_number)
                        ON CONFLICT (schedule_id, scheduled_for) DO NOTHING
                        RETURNING 1
                    ),
                    advanced AS (
                        UPDATE backup_control.backup_schedules AS s
                        SET next_run_at = due.next_run_at + make_interval(
                                secs => due.occurrence_count::DOUBLE PRECISION * due.interval_seconds::DOUBLE PRECISION
                            ),
                            last_materialized_at = clock_timestamp(),
                            updated_at = clock_timestamp()
                        FROM due
                        WHERE s.schedule_id = due.schedule_id
                        RETURNING 1
                    )
                    SELECT count(*)::INTEGER INTO v_inserted FROM inserted;
                    RETURN v_inserted;
                END
                $function$
                """,
                """
                CREATE FUNCTION backup_control.claim_backup_run()
                RETURNS TABLE (
                    run_id UUID,
                    schedule_id UUID,
                    scheduled_for TIMESTAMPTZ,
                    attempt_count INTEGER,
                    fencing_token BIGINT,
                    lease_token BYTEA,
                    lease_expires_at TIMESTAMPTZ
                )
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog, backup_control
                AS $function$
                DECLARE
                    v_policy backup_control.backup_policy%ROWTYPE;
                    v_run backup_control.backup_runs%ROWTYPE;
                    v_token BYTEA;
                BEGIN
                    IF NOT pg_has_role(session_user, 'controlador_backup_worker', 'MEMBER') THEN
                        RAISE EXCEPTION 'backup worker identity required';
                    END IF;
                    SELECT * INTO v_policy
                    FROM backup_control.backup_policy
                    WHERE singleton = TRUE
                    FOR SHARE;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'backup policy is not configured';
                    END IF;
                    WITH exhausted AS (
                        SELECT run_id
                        FROM backup_control.backup_runs
                        WHERE status = 'RUNNING'
                          AND lease_expires_at <= clock_timestamp()
                          AND attempt_count >= v_policy.max_attempts
                        ORDER BY lease_expires_at, run_id
                        LIMIT v_policy.max_materialize_batch
                        FOR UPDATE SKIP LOCKED
                    )
                    UPDATE backup_control.backup_runs AS r
                    SET status = 'FAILED',
                        finished_at = clock_timestamp(),
                        error_code = 'LEASE_EXHAUSTED',
                        lease_owner = NULL,
                        lease_token_hash = NULL,
                        lease_expires_at = NULL
                    FROM exhausted
                    WHERE r.run_id = exhausted.run_id;

                    SELECT * INTO v_run
                    FROM backup_control.backup_runs AS r
                    WHERE (
                        r.status IN ('PENDING', 'RETRY')
                        AND r.available_at <= clock_timestamp()
                    ) OR (
                        r.status = 'RUNNING'
                        AND r.lease_expires_at <= clock_timestamp()
                        AND r.attempt_count < v_policy.max_attempts
                    )
                    ORDER BY r.available_at, r.created_at, r.run_id
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED;
                    IF NOT FOUND THEN
                        RETURN;
                    END IF;
                    v_token := public.gen_random_bytes(32);
                    RETURN QUERY
                    UPDATE backup_control.backup_runs AS r
                    SET status = 'RUNNING',
                        attempt_count = r.attempt_count + 1,
                        lease_owner = session_user,
                        lease_token_hash = public.digest(v_token, 'sha256'),
                        lease_expires_at = clock_timestamp() + make_interval(
                            secs => v_policy.lease_duration_seconds::DOUBLE PRECISION
                        ),
                        fencing_token = r.fencing_token + 1,
                        started_at = COALESCE(r.started_at, clock_timestamp()),
                        finished_at = NULL,
                        error_code = NULL
                    WHERE r.run_id = v_run.run_id
                    RETURNING r.run_id, r.schedule_id, r.scheduled_for,
                              r.attempt_count, r.fencing_token, v_token, r.lease_expires_at;
                END
                $function$
                """,
                """
                CREATE FUNCTION backup_control.renew_backup_run_lease(
                    p_run_id UUID,
                    p_lease_token BYTEA,
                    p_fencing_token BIGINT
                )
                RETURNS BOOLEAN
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog, backup_control
                AS $function$
                DECLARE
                    v_policy backup_control.backup_policy%ROWTYPE;
                    v_rows INTEGER;
                BEGIN
                    IF NOT pg_has_role(session_user, 'controlador_backup_worker', 'MEMBER') THEN
                        RAISE EXCEPTION 'backup worker identity required';
                    END IF;
                    IF p_run_id IS NULL OR p_lease_token IS NULL
                       OR octet_length(p_lease_token) <> 32 OR p_fencing_token IS NULL
                    THEN
                        RAISE EXCEPTION 'lease credentials are invalid';
                    END IF;
                    SELECT * INTO v_policy
                    FROM backup_control.backup_policy
                    WHERE singleton = TRUE
                    FOR SHARE;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'backup policy is not configured';
                    END IF;
                    UPDATE backup_control.backup_runs
                    SET lease_expires_at = clock_timestamp() + make_interval(
                        secs => v_policy.lease_duration_seconds::DOUBLE PRECISION
                    )
                    WHERE run_id = p_run_id
                      AND status = 'RUNNING'
                      AND lease_owner = session_user
                      AND lease_token_hash = public.digest(p_lease_token, 'sha256')
                      AND fencing_token = p_fencing_token
                      AND lease_expires_at > clock_timestamp();
                    GET DIAGNOSTICS v_rows = ROW_COUNT;
                    RETURN v_rows = 1;
                END
                $function$
                """,
                """
                CREATE FUNCTION backup_control.fail_backup_run(
                    p_run_id UUID,
                    p_lease_token BYTEA,
                    p_fencing_token BIGINT,
                    p_error_code TEXT
                )
                RETURNS TEXT
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog, backup_control
                AS $function$
                DECLARE
                    v_policy backup_control.backup_policy%ROWTYPE;
                    v_run backup_control.backup_runs%ROWTYPE;
                    v_next_status TEXT;
                    v_delay BIGINT;
                BEGIN
                    IF NOT pg_has_role(session_user, 'controlador_backup_worker', 'MEMBER') THEN
                        RAISE EXCEPTION 'backup worker identity required';
                    END IF;
                    IF p_run_id IS NULL OR p_lease_token IS NULL
                       OR octet_length(p_lease_token) <> 32 OR p_fencing_token IS NULL
                       OR p_error_code IS NULL OR p_error_code !~ '^[A-Z0-9_]{1,80}$'
                    THEN
                        RAISE EXCEPTION 'failure transition parameters are invalid';
                    END IF;
                    SELECT * INTO v_policy
                    FROM backup_control.backup_policy
                    WHERE singleton = TRUE
                    FOR SHARE;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'backup policy is not configured';
                    END IF;
                    SELECT * INTO v_run
                    FROM backup_control.backup_runs
                    WHERE run_id = p_run_id
                      AND status = 'RUNNING'
                      AND lease_owner = session_user
                      AND lease_token_hash = public.digest(p_lease_token, 'sha256')
                      AND fencing_token = p_fencing_token
                      AND lease_expires_at > clock_timestamp()
                    FOR UPDATE;
                    IF NOT FOUND THEN
                        RETURN NULL;
                    END IF;
                    IF p_error_code = ANY(v_policy.retryable_error_codes)
                       AND v_run.attempt_count < v_policy.max_attempts
                    THEN
                        v_next_status := 'RETRY';
                        v_delay := LEAST(
                            v_policy.retry_max_seconds::NUMERIC,
                            v_policy.retry_base_seconds::NUMERIC
                                * power(2::NUMERIC, LEAST(v_run.attempt_count - 1, 30))
                        )::BIGINT;
                    ELSE
                        v_next_status := 'FAILED';
                        v_delay := 0;
                    END IF;
                    UPDATE backup_control.backup_runs
                    SET status = v_next_status,
                        available_at = CASE WHEN v_next_status = 'RETRY'
                            THEN clock_timestamp() + make_interval(secs => v_delay::DOUBLE PRECISION)
                            ELSE available_at END,
                        finished_at = CASE WHEN v_next_status = 'FAILED'
                            THEN clock_timestamp() ELSE NULL END,
                        error_code = p_error_code,
                        lease_owner = NULL,
                        lease_token_hash = NULL,
                        lease_expires_at = NULL
                    WHERE run_id = p_run_id;
                    RETURN v_next_status;
                END
                $function$
                """,
                """
                REVOKE ALL ON TABLE backup_control.backup_policy FROM PUBLIC
                """,
                """
                REVOKE ALL ON TABLE backup_control.backup_schedule_audit FROM PUBLIC
                """,
                """
                REVOKE ALL ON FUNCTION backup_control.configure_backup_policy(
                    INTEGER, INTEGER, BIGINT, BIGINT, INTEGER, BIGINT, BIGINT, TEXT[]
                ) FROM PUBLIC
                """,
                """
                REVOKE ALL ON FUNCTION backup_control.create_backup_schedule(BIGINT, TEXT) FROM PUBLIC
                """,
                """
                REVOKE ALL ON FUNCTION backup_control.set_backup_schedule_enabled(UUID, BOOLEAN) FROM PUBLIC
                """,
                """
                REVOKE ALL ON FUNCTION backup_control.materialize_due_occurrences() FROM PUBLIC
                """,
                """
                REVOKE ALL ON FUNCTION backup_control.claim_backup_run() FROM PUBLIC
                """,
                """
                REVOKE ALL ON FUNCTION backup_control.renew_backup_run_lease(UUID, BYTEA, BIGINT) FROM PUBLIC
                """,
                """
                REVOKE ALL ON FUNCTION backup_control.fail_backup_run(UUID, BYTEA, BIGINT, TEXT) FROM PUBLIC
                """,
                """
                GRANT EXECUTE ON FUNCTION backup_control.configure_backup_policy(
                    INTEGER, INTEGER, BIGINT, BIGINT, INTEGER, BIGINT, BIGINT, TEXT[]
                ) TO controlador_backup_schedule_admin
                """,
                """
                GRANT EXECUTE ON FUNCTION backup_control.create_backup_schedule(BIGINT, TEXT),
                    backup_control.set_backup_schedule_enabled(UUID, BOOLEAN)
                TO controlador_backup_schedule_admin
                """,
                """
                GRANT EXECUTE ON FUNCTION backup_control.materialize_due_occurrences(),
                    backup_control.claim_backup_run(),
                    backup_control.renew_backup_run_lease(UUID, BYTEA, BIGINT),
                    backup_control.fail_backup_run(UUID, BYTEA, BIGINT, TEXT)
                TO controlador_backup_worker
                """,
            ),
        ),
    )

                       )
                    THEN
                        RAISE EXCEPTION 'backup policy values are invalid';
                    END IF;
                    INSERT INTO backup_control.backup_policy (
                        singleton, max_materialize_batch, max_catchup_occurrences,
                        max_schedule_interval_seconds, lease_duration_seconds,
                        max_attempts, retry_base_seconds, retry_max_seconds,
                        retryable_error_codes, updated_at, updated_by
                    ) VALUES (
                        TRUE, p_max_materialize_batch, p_max_catchup_occurrences,
                        p_max_schedule_interval_seconds, p_lease_duration_seconds,
                        p_max_attempts, p_retry_base_seconds, p_retry_max_seconds,
                        p_retryable_error_codes, clock_timestamp(), session_user
                    )
                    ON CONFLICT (singleton) DO UPDATE SET
                        max_materialize_batch = EXCLUDED.max_materialize_batch,
                        max_catchup_occurrences = EXCLUDED.max_catchup_occurrences,
                        max_schedule_interval_seconds = EXCLUDED.max_schedule_interval_seconds,
                        lease_duration_seconds = EXCLUDED.lease_duration_seconds,
                        max_attempts = EXCLUDED.max_attempts,
                        retry_base_seconds = EXCLUDED.retry_base_seconds,
                        retry_max_seconds = EXCLUDED.retry_max_seconds,
                        retryable_error_codes = EXCLUDED.retryable_error_codes,
                        updated_at = clock_timestamp(),
                        updated_by = session_user;
                END
                $function$
                """,
                """
                CREATE FUNCTION backup_control.create_backup_schedule(
                    p_interval_seconds BIGINT,
                    p_policy_version TEXT
                )
                RETURNS UUID
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog, backup_control
                AS $function$
                DECLARE
                    v_schedule_id UUID := gen_random_uuid();
                    v_policy backup_control.backup_policy%ROWTYPE;
                BEGIN
                    IF NOT pg_has_role(session_user, 'controlador_backup_schedule_admin', 'MEMBER') THEN
                        RAISE EXCEPTION 'schedule administrator identity required';
                    END IF;
                    SELECT * INTO v_policy
                    FROM backup_control.backup_policy
                    WHERE singleton = TRUE
                    FOR SHARE;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'backup policy must be explicitly configured before schedules are created';
                    END IF;
                    IF p_interval_seconds IS NULL OR p_interval_seconds <= 0
                       OR p_interval_seconds > v_policy.max_schedule_interval_seconds
                       OR p_policy_version IS NULL
                       OR length(p_policy_version) NOT BETWEEN 1 AND 80
                    THEN
                        RAISE EXCEPTION 'backup schedule parameters violate configured policy';
                    END IF;
                    INSERT INTO backup_control.backup_schedules (
                        schedule_id, enabled, schedule_kind, interval_seconds,
                        next_run_at, policy_version, created_by
                    ) VALUES (
                        v_schedule_id, TRUE, 'INTERVAL', p_interval_seconds,
                        clock_timestamp() + make_interval(secs => p_interval_seconds::DOUBLE PRECISION),
                        p_policy_version, session_user
                    );
                    INSERT INTO backup_control.backup_schedule_audit (
                        audit_id, schedule_id, action, enabled,
                        interval_seconds, policy_version, changed_by
                    ) VALUES (
                        gen_random_uuid(), v_schedule_id, 'CREATED', TRUE,
                        p_interval_seconds, p_policy_version, session_user
                    );
                    RETURN v_schedule_id;
                END
                $function$
                """,
                """
                CREATE FUNCTION backup_control.set_backup_schedule_enabled(
                    p_schedule_id UUID,
                    p_enabled BOOLEAN
                )
                RETURNS BOOLEAN
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog, backup_control
                AS $function$
                DECLARE
                    v_schedule backup_control.backup_schedules%ROWTYPE;
                BEGIN
                    IF NOT pg_has_role(session_user, 'controlador_backup_schedule_admin', 'MEMBER') THEN
                        RAISE EXCEPTION 'schedule administrator identity required';
                    END IF;
                    IF p_schedule_id IS NULL OR p_enabled IS NULL THEN
                        RAISE EXCEPTION 'schedule identifier and enabled state are required';
                    END IF;
                    UPDATE backup_control.backup_schedules
                    SET enabled = p_enabled, updated_at = clock_timestamp()
                    WHERE schedule_id = p_schedule_id
                    RETURNING * INTO v_schedule;
                    IF NOT FOUND THEN
                        RETURN FALSE;
                    END IF;
                    INSERT INTO backup_control.backup_schedule_audit (
                        audit_id, schedule_id, action, enabled,
                        interval_seconds, policy_version, changed_by
                    ) VALUES (
                        gen_random_uuid(), v_schedule.schedule_id,
                        CASE WHEN p_enabled THEN 'ENABLED' ELSE 'DISABLED' END,
                        v_schedule.enabled, v_schedule.interval_seconds,
                        v_schedule.policy_version, session_user
                    );
                    RETURN TRUE;
                END
                $function$
                """,
                """
                CREATE FUNCTION backup_control.materialize_due_occurrences()
                RETURNS INTEGER
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog, backup_control
                AS $function$
                DECLARE
                    v_policy backup_control.backup_policy%ROWTYPE;
                    v_inserted INTEGER := 0;
                BEGIN
                    IF NOT pg_has_role(session_user, 'controlador_backup_worker', 'MEMBER') THEN
                        RAISE EXCEPTION 'backup worker identity required';
                    END IF;
                    SELECT * INTO v_policy
                    FROM backup_control.backup_policy
                    WHERE singleton = TRUE
                    FOR SHARE;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'backup policy is not configured';
                    END IF;

                    WITH due AS (
                        SELECT s.schedule_id, s.next_run_at, s.interval_seconds,
                               LEAST(
                                   floor(extract(epoch FROM (clock_timestamp() - s.next_run_at))
                                       / s.interval_seconds) + 1,
                                   v_policy.max_catchup_occurrences
                               )::BIGINT AS occurrence_count
                        FROM backup_control.backup_schedules AS s
                        WHERE s.enabled AND s.next_run_at <= clock_timestamp()
                        ORDER BY s.next_run_at, s.schedule_id
                        LIMIT v_policy.max_materialize_batch
                        FOR UPDATE SKIP LOCKED
                    ),
                    inserted AS (
                        INSERT INTO backup_control.backup_runs (
                            run_id, schedule_id, scheduled_for, status,
                            attempt_count, available_at
                        )
                        SELECT
                            gen_random_uuid(),
                            due.schedule_id,
                            due.next_run_at + make_interval(
                                secs => occurrence_number::DOUBLE PRECISION * due.interval_seconds::DOUBLE PRECISION
                            ),
                            'PENDING',
                            0,
                            clock_timestamp()
                        FROM due
                        CROSS JOIN LATERAL generate_series(0, due.occurrence_count - 1) AS occurrences(occurrence_number)
                        ON CONFLICT (schedule_id, scheduled_for) DO NOTHING
                        RETURNING 1
                    ),
                    advanced AS (
                        UPDATE backup_control.backup_schedules AS s
                        SET next_run_at = due.next_run_at + make_interval(
                                secs => due.occurrence_count::DOUBLE PRECISION * due.interval_seconds::DOUBLE PRECISION
                            ),
                            last_materialized_at = clock_timestamp(),
                            updated_at = clock_timestamp()
                        FROM due
                        WHERE s.schedule_id = due.schedule_id
                        RETURNING 1
                    )
                    SELECT count(*)::INTEGER INTO v_inserted FROM inserted;
                    RETURN v_inserted;
                END
                $function$
                """,
                """
                CREATE FUNCTION backup_control.claim_backup_run()
                RETURNS TABLE (
                    run_id UUID,
                    schedule_id UUID,
                    scheduled_for TIMESTAMPTZ,
                    attempt_count INTEGER,
                    fencing_token BIGINT,
                    lease_token BYTEA,
                    lease_expires_at TIMESTAMPTZ
                )
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog, backup_control
                AS $function$
                DECLARE
                    v_policy backup_control.backup_policy%ROWTYPE;
                    v_run backup_control.backup_runs%ROWTYPE;
                    v_token BYTEA;
                BEGIN
                    IF NOT pg_has_role(session_user, 'controlador_backup_worker', 'MEMBER') THEN
                        RAISE EXCEPTION 'backup worker identity required';
                    END IF;
                    SELECT * INTO v_policy
                    FROM backup_control.backup_policy
                    WHERE singleton = TRUE
                    FOR SHARE;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'backup policy is not configured';
                    END IF;
                    WITH exhausted AS (
                        SELECT run_id
                        FROM backup_control.backup_runs
                        WHERE status = 'RUNNING'
                          AND lease_expires_at <= clock_timestamp()
                          AND attempt_count >= v_policy.max_attempts
                        ORDER BY lease_expires_at, run_id
                        LIMIT v_policy.max_materialize_batch
                        FOR UPDATE SKIP LOCKED
                    )
                    UPDATE backup_control.backup_runs AS r
                    SET status = 'FAILED',
                        finished_at = clock_timestamp(),
                        error_code = 'LEASE_EXHAUSTED',
                        lease_owner = NULL,
                        lease_token_hash = NULL,
                        lease_expires_at = NULL
                    FROM exhausted
                    WHERE r.run_id = exhausted.run_id;

                    SELECT * INTO v_run
                    FROM backup_control.backup_runs AS r
                    WHERE (
                        r.status IN ('PENDING', 'RETRY')
                        AND r.available_at <= clock_timestamp()
                    ) OR (
                        r.status = 'RUNNING'
                        AND r.lease_expires_at <= clock_timestamp()
                        AND r.attempt_count < v_policy.max_attempts
                    )
                    ORDER BY r.available_at, r.created_at, r.run_id
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED;
                    IF NOT FOUND THEN
                        RETURN;
                    END IF;
                    v_token := public.gen_random_bytes(32);
                    RETURN QUERY
                    UPDATE backup_control.backup_runs AS r
                    SET status = 'RUNNING',
                        attempt_count = r.attempt_count + 1,
                        lease_owner = session_user,
                        lease_token_hash = public.digest(v_token, 'sha256'),
                        lease_expires_at = clock_timestamp() + make_interval(
                            secs => v_policy.lease_duration_seconds::DOUBLE PRECISION
                        ),
                        fencing_token = r.fencing_token + 1,
                        started_at = COALESCE(r.started_at, clock_timestamp()),
                        finished_at = NULL,
                        error_code = NULL
                    WHERE r.run_id = v_run.run_id
                    RETURNING r.run_id, r.schedule_id, r.scheduled_for,
                              r.attempt_count, r.fencing_token, v_token, r.lease_expires_at;
                END
                $function$
                """,
                """
                CREATE FUNCTION backup_control.renew_backup_run_lease(
                    p_run_id UUID,
                    p_lease_token BYTEA,
                    p_fencing_token BIGINT
                )
                RETURNS BOOLEAN
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog, backup_control
                AS $function$
                DECLARE
                    v_policy backup_control.backup_policy%ROWTYPE;
                    v_rows INTEGER;
                BEGIN
                    IF NOT pg_has_role(session_user, 'controlador_backup_worker', 'MEMBER') THEN
                        RAISE EXCEPTION 'backup worker identity required';
                    END IF;
                    IF p_run_id IS NULL OR p_lease_token IS NULL
                       OR octet_length(p_lease_token) <> 32 OR p_fencing_token IS NULL
                    THEN
                        RAISE EXCEPTION 'lease credentials are invalid';
                    END IF;
                    SELECT * INTO v_policy
                    FROM backup_control.backup_policy
                    WHERE singleton = TRUE
                    FOR SHARE;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'backup policy is not configured';
                    END IF;
                    UPDATE backup_control.backup_runs
                    SET lease_expires_at = clock_timestamp() + make_interval(
                        secs => v_policy.lease_duration_seconds::DOUBLE PRECISION
                    )
                    WHERE run_id = p_run_id
                      AND status = 'RUNNING'
                      AND lease_owner = session_user
                      AND lease_token_hash = public.digest(p_lease_token, 'sha256')
                      AND fencing_token = p_fencing_token
                      AND lease_expires_at > clock_timestamp();
                    GET DIAGNOSTICS v_rows = ROW_COUNT;
                    RETURN v_rows = 1;
                END
                $function$
                """,
                """
                CREATE FUNCTION backup_control.fail_backup_run(
                    p_run_id UUID,
                    p_lease_token BYTEA,
                    p_fencing_token BIGINT,
                    p_error_code TEXT
                )
                RETURNS TEXT
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog, backup_control
                AS $function$
                DECLARE
                    v_policy backup_control.backup_policy%ROWTYPE;
                    v_run backup_control.backup_runs%ROWTYPE;
                    v_next_status TEXT;
                    v_delay BIGINT;
                BEGIN
                    IF NOT pg_has_role(session_user, 'controlador_backup_worker', 'MEMBER') THEN
                        RAISE EXCEPTION 'backup worker identity required';
                    END IF;
                    IF p_run_id IS NULL OR p_lease_token IS NULL
                       OR octet_length(p_lease_token) <> 32 OR p_fencing_token IS NULL
                       OR p_error_code IS NULL OR p_error_code !~ '^[A-Z0-9_]{1,80}$'
                    THEN
                        RAISE EXCEPTION 'failure transition parameters are invalid';
                    END IF;
                    SELECT * INTO v_policy
                    FROM backup_control.backup_policy
                    WHERE singleton = TRUE
                    FOR SHARE;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION 'backup policy is not configured';
                    END IF;
                    SELECT * INTO v_run
                    FROM backup_control.backup_runs
                    WHERE run_id = p_run_id
                      AND status = 'RUNNING'
                      AND lease_owner = session_user
                      AND lease_token_hash = public.digest(p_lease_token, 'sha256')
                      AND fencing_token = p_fencing_token
                      AND lease_expires_at > clock_timestamp()
                    FOR UPDATE;
                    IF NOT FOUND THEN
                        RETURN NULL;
                    END IF;
                    IF p_error_code = ANY(v_policy.retryable_error_codes)
                       AND v_run.attempt_count < v_policy.max_attempts
                    THEN
                        v_next_status := 'RETRY';
                        v_delay := LEAST(
                            v_policy.retry_max_seconds::NUMERIC,
                            v_policy.retry_base_seconds::NUMERIC
                                * power(2::NUMERIC, LEAST(v_run.attempt_count - 1, 30))
                        )::BIGINT;
                    ELSE
                        v_next_status := 'FAILED';
                        v_delay := 0;
                    END IF;
                    UPDATE backup_control.backup_runs
                    SET status = v_next_status,
                        available_at = CASE WHEN v_next_status = 'RETRY'
                            THEN clock_timestamp() + make_interval(secs => v_delay::DOUBLE PRECISION)
                            ELSE available_at END,
                        finished_at = CASE WHEN v_next_status = 'FAILED'
                            THEN clock_timestamp() ELSE NULL END,
                        error_code = p_error_code,
                        lease_owner = NULL,
                        lease_token_hash = NULL,
                        lease_expires_at = NULL
                    WHERE run_id = p_run_id;
                    RETURN v_next_status;
                END
                $function$
                """,
                """
                REVOKE ALL ON TABLE backup_control.backup_policy FROM PUBLIC
                """,
                """
                REVOKE ALL ON TABLE backup_control.backup_schedule_audit FROM PUBLIC
                """,
                """
                REVOKE ALL ON FUNCTION backup_control.configure_backup_policy(
                    INTEGER, INTEGER, BIGINT, BIGINT, INTEGER, BIGINT, BIGINT, TEXT[]
                ) FROM PUBLIC
                """,
                """
                REVOKE ALL ON FUNCTION backup_control.create_backup_schedule(BIGINT, TEXT) FROM PUBLIC
                """,
                """
                REVOKE ALL ON FUNCTION backup_control.set_backup_schedule_enabled(UUID, BOOLEAN) FROM PUBLIC
                """,
                """
                REVOKE ALL ON FUNCTION backup_control.materialize_due_occurrences() FROM PUBLIC
                """,
                """
                REVOKE ALL ON FUNCTION backup_control.claim_backup_run() FROM PUBLIC
                """,
                """
                REVOKE ALL ON FUNCTION backup_control.renew_backup_run_lease(UUID, BYTEA, BIGINT) FROM PUBLIC
                """,
                """
                REVOKE ALL ON FUNCTION backup_control.fail_backup_run(UUID, BYTEA, BIGINT, TEXT) FROM PUBLIC
                """,
                """
                GRANT EXECUTE ON FUNCTION backup_control.configure_backup_policy(
                    INTEGER, INTEGER, BIGINT, BIGINT, INTEGER, BIGINT, BIGINT, TEXT[]
                ) TO controlador_backup_schedule_admin
                """,
                """
                GRANT EXECUTE ON FUNCTION backup_control.create_backup_schedule(BIGINT, TEXT),
                    backup_control.set_backup_schedule_enabled(UUID, BOOLEAN)
                TO controlador_backup_schedule_admin
                """,
                """
                GRANT EXECUTE ON FUNCTION backup_control.materialize_due_occurrences(),
                    backup_control.claim_backup_run(),
                    backup_control.renew_backup_run_lease(UUID, BYTEA, BIGINT),
                    backup_control.fail_backup_run(UUID, BYTEA, BIGINT, TEXT)
                TO controlador_backup_worker
                """,
            ),
        ),
    )
