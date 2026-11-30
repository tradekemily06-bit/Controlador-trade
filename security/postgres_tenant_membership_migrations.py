from __future__ import annotations

from security.postgres_schema_migrations import PostgresMigration


def tenant_membership_migrations() -> tuple[PostgresMigration, ...]:
    return (
        PostgresMigration(
            version=19,
            name="oidc_tenant_directory_and_memberships",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS controlador_tenant_directory (
                    issuer TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('ACTIVE','SUSPENDED')),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (issuer, tenant_id)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS controlador_tenant_memberships (
                    issuer TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('ACTIVE','REVOKED')),
                    roles_json JSONB NOT NULL DEFAULT '["member"]'::jsonb,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (issuer, tenant_id, subject_id),
                    FOREIGN KEY (issuer, tenant_id)
                        REFERENCES controlador_tenant_directory(issuer, tenant_id)
                        ON DELETE RESTRICT
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_controlador_tenant_memberships_active
                ON controlador_tenant_memberships (issuer, tenant_id, status, subject_id)
                """,
                """
                CREATE TABLE IF NOT EXISTS controlador_tenant_membership_audit (
                    audit_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                    issuer TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    subject_id TEXT,
                    action TEXT NOT NULL,
                    actor_subject TEXT NOT NULL,
                    details_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_controlador_tenant_membership_audit_scope
                ON controlador_tenant_membership_audit (issuer, tenant_id, created_at DESC)
                """,
                """
                CREATE OR REPLACE FUNCTION controlador_reject_tenant_membership_audit_mutation()
                RETURNS trigger LANGUAGE plpgsql
                AS 'BEGIN RAISE EXCEPTION ''tenant membership audit is append-only''; END;'
                """,
                """
                DROP TRIGGER IF EXISTS trg_controlador_tenant_membership_audit_immutable
                ON controlador_tenant_membership_audit
                """,
                """
                CREATE TRIGGER trg_controlador_tenant_membership_audit_immutable
                BEFORE UPDATE OR DELETE ON controlador_tenant_membership_audit
                FOR EACH ROW EXECUTE FUNCTION controlador_reject_tenant_membership_audit_mutation()
                """,
            ),
        ),
    )
