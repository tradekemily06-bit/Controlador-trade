from __future__ import annotations

from security.postgres_backup_control_migrations import BackupControlMigration
from security.postgres_backup_control_operations_v2 import backup_control_operation_migrations
from security.postgres_backup_control_attestation import backup_control_attestation_migrations
from security.postgres_backup_control_attestation_v4 import backup_control_attestation_version_migrations


def backup_control_migrations() -> tuple[BackupControlMigration, ...]:
    """Return the immutable global backup-control schema migration history.

    Role provisioning and login membership are operator-managed prerequisites.
    This migration verifies the pre-provisioned least-privilege group roles,
    creates the control-plane tables, and grants schema name-resolution access.
    It deliberately grants no direct table privileges to runtime roles.
    """
    return (
        BackupControlMigration(
            version=1,
            name="backup_control_schedules_and_runs",
            statements=(
                """
                DO $backup_roles$
                DECLARE
                    required_role TEXT;
                    role_is_safe BOOLEAN;
                BEGIN
                    FOREACH required_role IN ARRAY ARRAY[
                        'controlador_backup_scheduler_owner',
                        'controlador_backup_worker',
                        'controlador_backup_schedule_admin',
                        'controlador_backup_attestation_verifier'
                    ] LOOP
                        SELECT EXISTS (
                            SELECT 1
                            FROM pg_roles
                            WHERE rolname = required_role
                              AND NOT rolcanlogin
                              AND NOT rolsuper
                              AND NOT rolcreatedb
                              AND NOT rolcreaterole
                              AND NOT rolinherit
                              AND NOT rolbypassrls
                        ) INTO role_is_safe;
                        IF NOT role_is_safe THEN
                            RAISE EXCEPTION
                                'required backup-control group role is absent or has unsafe attributes: %',
                                required_role;
                        END IF;
                    END LOOP;
                END
                $backup_roles$
                """,
                """
                CREATE TABLE backup_control.backup_schedules (
                    schedule_id UUID PRIMARY KEY,
                    enabled BOOLEAN NOT NULL,
                    schedule_kind TEXT NOT NULL
                        CHECK (schedule_kind IN ('INTERVAL')),
                    interval_seconds BIGINT NOT NULL
                        CHECK (interval_seconds > 0),
                    next_run_at TIMESTAMPTZ NOT NULL,
                    last_materialized_at TIMESTAMPTZ,
                    policy_version TEXT NOT NULL
                        CHECK (length(policy_version) BETWEEN 1 AND 80),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    created_by TEXT NOT NULL
                        CHECK (length(created_by) BETWEEN 1 AND 200)
                )
                """,
                """
                CREATE TABLE backup_control.backup_runs (
                    run_id UUID PRIMARY KEY,
                    schedule_id UUID NOT NULL
                        REFERENCES backup_control.backup_schedules(schedule_id)
                        ON DELETE RESTRICT,
                    scheduled_for TIMESTAMPTZ NOT NULL,
                    status TEXT NOT NULL
                        CHECK (status IN ('PENDING', 'RUNNING', 'RETRY', 'COMPLETED', 'FAILED')),
                    attempt_count INTEGER NOT NULL DEFAULT 0
                        CHECK (attempt_count >= 0),
                    available_at TIMESTAMPTZ NOT NULL,
                    lease_owner TEXT,
                    lease_token_hash BYTEA,
                    lease_expires_at TIMESTAMPTZ,
                    fencing_token BIGINT NOT NULL DEFAULT 0
                        CHECK (fencing_token >= 0),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    started_at TIMESTAMPTZ,
                    finished_at TIMESTAMPTZ,
                    error_code TEXT
                        CHECK (error_code IS NULL OR length(error_code) BETWEEN 1 AND 80),
                    artifact_sha256 TEXT
                        CHECK (artifact_sha256 IS NULL OR artifact_sha256 ~ '^[0-9a-f]{64}$'),
                    object_ref TEXT,
                    object_version TEXT,
                    restore_verified_at TIMESTAMPTZ,
                    restore_evidence_sha256 TEXT
                        CHECK (
                            restore_evidence_sha256 IS NULL
                            OR restore_evidence_sha256 ~ '^[0-9a-f]{64}$'
                        ),
                    attestation_ref TEXT,
                    UNIQUE (schedule_id, scheduled_for),
                    CHECK (
                        (status = 'RUNNING'
                            AND lease_owner IS NOT NULL
                            AND lease_token_hash IS NOT NULL
                            AND octet_length(lease_token_hash) = 32
                            AND lease_expires_at IS NOT NULL)
                        OR
                        (status <> 'RUNNING'
                            AND lease_owner IS NULL
                            AND lease_token_hash IS NULL
                            AND lease_expires_at IS NULL)
                    ),
                    CHECK (
                        (status IN ('COMPLETED', 'FAILED') AND finished_at IS NOT NULL)
                        OR
                        (status NOT IN ('COMPLETED', 'FAILED') AND finished_at IS NULL)
                    ),
                    CHECK (
                        status <> 'COMPLETED'
                        OR (
                            artifact_sha256 IS NOT NULL
                            AND object_ref IS NOT NULL
                            AND object_version IS NOT NULL
                            AND restore_verified_at IS NOT NULL
                            AND restore_evidence_sha256 IS NOT NULL
                            AND attestation_ref IS NOT NULL
                        )
                    )
                )
                """,
                """
                CREATE INDEX backup_schedules_due_idx
                ON backup_control.backup_schedules (next_run_at, schedule_id)
                WHERE enabled
                """,
                """
                CREATE INDEX backup_runs_available_idx
                ON backup_control.backup_runs (available_at, created_at, run_id)
                WHERE status IN ('PENDING', 'RETRY')
                """,
                """
                CREATE INDEX backup_runs_expired_lease_idx
                ON backup_control.backup_runs (lease_expires_at, run_id)
                WHERE status = 'RUNNING'
                """,
                """
                REVOKE ALL ON TABLE
                    backup_control.backup_schedules,
                    backup_control.backup_runs
                FROM PUBLIC
                """,
                """
                GRANT USAGE ON SCHEMA backup_control TO
                    controlador_backup_worker,
                    controlador_backup_schedule_admin,
                    controlador_backup_attestation_verifier
                """,
            ),
        ),
        *backup_control_operation_migrations(),
        *backup_control_attestation_migrations(),
        *backup_control_attestation_version_migrations(),
    )
