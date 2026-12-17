from __future__ import annotations

from security.postgres_backup_control_migrations import BackupControlMigration


def backup_control_attestation_version_migrations() -> tuple[BackupControlMigration, ...]:
    """Global migration v4 pins the exact S3 version of the signed manifest."""
    return (
        BackupControlMigration(
            version=4,
            name="backup_control_exact_attestation_object_version",
            statements=(
                """
                ALTER TABLE backup_control.backup_runs
                ADD COLUMN attestation_object_version TEXT
                    CHECK (
                        attestation_object_version IS NULL
                        OR (
                            length(attestation_object_version) BETWEEN 1 AND 512
                            AND attestation_object_version <> 'null'
                            AND attestation_object_version !~ '[[:space:]]'
                        )
                    )
                """,
                """
                DROP FUNCTION backup_control.complete_backup_run(
                    UUID, BYTEA, BIGINT, TEXT, TEXT, TEXT, TEXT, TEXT
                )
                """,
                """
                CREATE FUNCTION backup_control.complete_backup_run(
                    p_run_id UUID,
                    p_lease_token BYTEA,
                    p_fencing_token BIGINT,
                    p_artifact_sha256 TEXT,
                    p_object_ref TEXT,
                    p_object_version TEXT,
                    p_restore_evidence_sha256 TEXT,
                    p_attestation_ref TEXT,
                    p_attestation_object_version TEXT
                )
                RETURNS BOOLEAN
                LANGUAGE plpgsql
                SECURITY DEFINER
                SET search_path = pg_catalog, backup_control
                AS $function$
                DECLARE
                    v_rows INTEGER;
                BEGIN
                    IF NOT pg_has_role(
                        session_user,
                        'controlador_backup_attestation_verifier',
                        'MEMBER'
                    ) THEN
                        RAISE EXCEPTION 'backup attestation verifier identity required';
                    END IF;
                    IF p_run_id IS NULL
                       OR p_lease_token IS NULL
                       OR octet_length(p_lease_token) <> 32
                       OR p_fencing_token IS NULL
                       OR p_artifact_sha256 IS NULL
                       OR p_artifact_sha256 !~ '^[0-9a-f]{64}$'
                       OR p_restore_evidence_sha256 IS NULL
                       OR p_restore_evidence_sha256 !~ '^[0-9a-f]{64}$'
                       OR p_object_ref IS NULL
                       OR length(p_object_ref) NOT BETWEEN 1 AND 1024
                       OR p_object_ref !~ '^s3://[^/?#[:space:]]+/.+$'
                       OR p_object_version IS NULL
                       OR length(p_object_version) NOT BETWEEN 1 AND 512
                       OR p_object_version ~ '[?#[:space:]]'
                       OR p_attestation_ref IS NULL
                       OR length(p_attestation_ref) NOT BETWEEN 1 AND 200
                       OR p_attestation_ref ~ '[?#[:space:]]'
                       OR (
                           p_attestation_ref LIKE 's3://%'
                           AND (
                               p_attestation_object_version IS NULL
                               OR length(p_attestation_object_version) NOT BETWEEN 1 AND 512
                               OR p_attestation_object_version = 'null'
                               OR p_attestation_object_version ~ '[[:space:]]'
                           )
                       )
                       OR (
                           p_attestation_object_version IS NOT NULL
                           AND (
                               length(p_attestation_object_version) NOT BETWEEN 1 AND 512
                               OR p_attestation_object_version = 'null'
                               OR p_attestation_object_version ~ '[[:space:]]'
                           )
                       )
                    THEN
                        RAISE EXCEPTION 'backup completion evidence is invalid';
                    END IF;

                    UPDATE backup_control.backup_runs
                    SET status = 'COMPLETED',
                        finished_at = clock_timestamp(),
                        artifact_sha256 = p_artifact_sha256,
                        object_ref = p_object_ref,
                        object_version = p_object_version,
                        restore_verified_at = clock_timestamp(),
                        restore_evidence_sha256 = p_restore_evidence_sha256,
                        attestation_ref = p_attestation_ref,
                        attestation_object_version = p_attestation_object_version,
                        error_code = NULL,
                        lease_owner = NULL,
                        lease_token_hash = NULL,
                        lease_expires_at = NULL
                    WHERE run_id = p_run_id
                      AND status = 'RUNNING'
                      AND lease_token_hash = public.digest(p_lease_token, 'sha256')
                      AND fencing_token = p_fencing_token
                      AND lease_expires_at > clock_timestamp();
                    GET DIAGNOSTICS v_rows = ROW_COUNT;
                    RETURN v_rows = 1;
                END
                $function$
                """,
                """
                REVOKE ALL ON FUNCTION backup_control.complete_backup_run(
                    UUID, BYTEA, BIGINT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
                ) FROM PUBLIC
                """,
                """
                GRANT EXECUTE ON FUNCTION backup_control.complete_backup_run(
                    UUID, BYTEA, BIGINT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT
                ) TO controlador_backup_attestation_verifier
                """,
            ),
        ),
    )
