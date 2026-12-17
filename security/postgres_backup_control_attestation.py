from __future__ import annotations

from security.postgres_backup_control_migrations import BackupControlMigration


def backup_control_attestation_migrations() -> tuple[BackupControlMigration, ...]:
    """Global migration version 3: verifier-only completion transition.

    Signature validation, source identity, immutable object-version verification,
    and isolated restore validation remain duties of the independent verifier
    service. This function enforces the separate database identity and the
    current lease/fencing boundary; it does not trust a worker success flag.
    """
    return (
        BackupControlMigration(
            version=3,
            name="backup_control_verifier_only_completion",
            statements=(
                """
                CREATE FUNCTION backup_control.complete_backup_run(
                    p_run_id UUID,
                    p_lease_token BYTEA,
                    p_fencing_token BIGINT,
                    p_artifact_sha256 TEXT,
                    p_object_ref TEXT,
                    p_object_version TEXT,
                    p_restore_evidence_sha256 TEXT,
                    p_attestation_ref TEXT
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
                    UUID, BYTEA, BIGINT, TEXT, TEXT, TEXT, TEXT, TEXT
                ) FROM PUBLIC
                """,
                """
                GRANT EXECUTE ON FUNCTION backup_control.complete_backup_run(
                    UUID, BYTEA, BIGINT, TEXT, TEXT, TEXT, TEXT, TEXT
                ) TO controlador_backup_attestation_verifier
                """,
            ),
        ),
    )
