from __future__ import annotations

from security.postgres_schema_migrations import PostgresMigration


def tenant_worker_migrations() -> tuple[PostgresMigration, ...]:
    """Create a subject-scoped queue whose lease mutations require signed RLS."""
    return (
        PostgresMigration(
            version=22,
            name="tenant_subject_worker_jobs_and_fencing",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS worker_jobs (
                    job_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                    tenant_id TEXT NOT NULL CHECK (length(tenant_id) BETWEEN 1 AND 255),
                    subject_id TEXT NOT NULL CHECK (length(subject_id) BETWEEN 1 AND 512),
                    idempotency_key TEXT NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 255),
                    job_type TEXT NOT NULL CHECK (length(job_type) BETWEEN 1 AND 128),
                    payload JSONB NOT NULL CHECK (jsonb_typeof(payload)='object'),
                    result JSONB CHECK (result IS NULL OR jsonb_typeof(result)='object'),
                    status TEXT NOT NULL DEFAULT 'QUEUED'
                        CHECK (status IN ('QUEUED','RUNNING','RETRY','SUCCEEDED','DEAD')),
                    priority INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                    max_attempts INTEGER NOT NULL DEFAULT 5 CHECK (max_attempts BETWEEN 1 AND 100),
                    available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    lease_owner TEXT,
                    lease_expires_at TIMESTAMPTZ,
                    heartbeat_at TIMESTAMPTZ,
                    fencing_token BIGINT NOT NULL DEFAULT 0 CHECK (fencing_token >= 0),
                    last_error_code TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    UNIQUE (tenant_id,subject_id,idempotency_key),
                    CHECK (
                        (status='RUNNING' AND lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL)
                        OR
                        (status<>'RUNNING' AND lease_owner IS NULL AND lease_expires_at IS NULL)
                    )
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_worker_jobs_claim
                ON worker_jobs (tenant_id,subject_id,status,available_at,priority DESC,created_at)
                """,
                "ALTER TABLE worker_jobs ENABLE ROW LEVEL SECURITY",
                "ALTER TABLE worker_jobs FORCE ROW LEVEL SECURITY",
                "REVOKE ALL ON TABLE worker_jobs FROM PUBLIC",
                "GRANT SELECT,INSERT,UPDATE ON TABLE worker_jobs TO controlador_tenant_worker",
                "DROP POLICY IF EXISTS worker_jobs_tenant_subject_isolation ON worker_jobs",
                """
                CREATE POLICY worker_jobs_tenant_subject_isolation ON worker_jobs
                FOR ALL TO controlador_tenant_worker
                USING ((tenant_id,subject_id) = (
                    SELECT claims.tenant_id,claims.subject_id
                    FROM security.current_tenant_claims() AS claims
                ))
                WITH CHECK ((tenant_id,subject_id) = (
                    SELECT claims.tenant_id,claims.subject_id
                    FROM security.current_tenant_claims() AS claims
                ))
                """,
            ),
        ),
    )
