-- Run once as a PostgreSQL DBA before applying tenant RLS migrations.
-- These are NOLOGIN privilege groups. Create separate LOGIN principals and
-- grant only the required group role to each deployment principal.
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
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname=role_name) THEN
            EXECUTE format(
                'CREATE ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',
                role_name
            );
        END IF;
    END LOOP;

    IF EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname IN (
            'controlador_app','controlador_worker','controlador_identity_reader',
            'controlador_tenant_admin','controlador_audit_reader',
            'controlador_calendar_ingester','controlador_rls_verifier'
        ) AND (rolsuper OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'security role must not be SUPERUSER or BYPASSRLS';
    END IF;

    IF (SELECT rolcanlogin FROM pg_roles WHERE rolname='controlador_rls_verifier') THEN
        RAISE EXCEPTION 'controlador_rls_verifier must remain NOLOGIN';
    END IF;
END
$roles$;

-- Example grants for separately-created LOGIN principals (replace role names):
-- GRANT controlador_app TO controlador_app_login;
-- GRANT controlador_worker TO controlador_worker_login;
-- GRANT controlador_identity_reader TO controlador_identity_login;
-- GRANT controlador_tenant_admin TO controlador_membership_admin_login;
-- GRANT controlador_audit_reader TO controlador_audit_reader_login;
-- GRANT controlador_calendar_ingester TO controlador_calendar_ingester_login;
-- Never grant controlador_tenant_admin or controlador_rls_verifier to app/worker logins.
-- Never grant BYPASSRLS, ownership, CREATEROLE, or SUPERUSER to runtime logins.
