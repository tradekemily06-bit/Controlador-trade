# Deploying the signed PostgreSQL tenant boundary

This guide describes the deployment boundary added with migration 20. It is not a production-readiness certificate. Remote PostgreSQL access remains blocked until the restricted-role PostgreSQL 16 workflow passes on the final branch head and each deployment supplies the separate backup/restore, key-management and identity attestations.

## 1. Provision privilege groups as a DBA

Run `storage/roles/0001_tenant_rls_roles.sql` as a database administrator before applying the tenant storage migrations.

The script creates NOLOGIN groups:
- `controlador_app`: tenant-owned application data.
- `controlador_worker`: only background queue, lease and evidence tables.
- `controlador_identity_reader`: SELECT-only OIDC tenant/membership lookup.
- `controlador_tenant_admin`: operator-controlled tenant/membership writes.
- `controlador_audit_reader`: read-only membership audit access.
- `controlador_calendar_ingester`: INSERT-only global economic calendar ingestion.
- `controlador_rls_verifier`: NOLOGIN SECURITY DEFINER function owner; reads only protected HMAC verification keys.

Create separate LOGIN principals in the deployment's secret/identity management system and grant each only its corresponding group role. Do not use a table owner, superuser, CREATEROLE or BYPASSRLS principal for HTTP requests or workers. Never grant `controlador_tenant_admin` or `controlador_rls_verifier` to app/worker logins.

The migration deliberately does not CREATE ROLE. Role provisioning is a DBA operation, not something an application migration should require CREATEROLE privileges to perform.

## 2. Apply schema migrations with the schema owner

Use the separately controlled schema/migration connection to initialize the PostgreSQL schema. Migration execution now requires an attested shared database but does not claim that backups, restore or disaster recovery are proven. The storage adapter's `ready_for_production` remains false until the deployment separately attests durability.

Migration 20:
- installs the HMAC assertion verifier and exposes both verified `tenant_id` and `subject_id`;
- enables and forces RLS on all 21 direct tenant+subject tables;
- adds tenant+subject ownership columns and scope triggers to assistant conversations/messages, fiscal tables and the two processing lease tables;
- gives workers only the processing/queue/evidence table grants they need;
- isolates identity/membership, audit and global calendar privileges.

The verifier rejects missing/forged/expired assertions, wrong issuer/audience, inactive or unknown signing keys, malformed claims and legacy unsigned tenant GUCs. The HMAC full-scan comparison is defense-in-depth; PostgreSQL/PLpgSQL does not provide a formal constant-time execution guarantee.

## 3. Provision the signing key out of band

Generate a random HMAC key of at least 32 bytes using a secret manager/KMS-backed provisioning process. Store the same secret in:
1. the application's secret manager as `CONTROLADOR_POSTGRES_RLS_SIGNING_KEY_HEX`;
2. `security.rls_signing_keys.secret`, inserted by the DBA/security provisioning process.

Also configure:
- `CONTROLADOR_POSTGRES_RLS_KEY_ID`: the matching key identifier;
- `CONTROLADOR_OIDC_ISSUER`: exactly the issuer stored with the key;
- `CONTROLADOR_OIDC_AUDIENCE`: the audience expected by the OIDC access token;
- `CONTROLADOR_OIDC_JWKS_URL`: HTTPS JWKS endpoint;
- `CONTROLADOR_POSTGRES_TENANT_RLS_REQUIRED=1`.

Do not put the HMAC key in source control, SQL migration files, logs, a client bundle, a database URL or a user-visible response. Key rotation must provision the next verification key, deploy signers using the new key id, verify traffic, then deactivate the old key. Revocation must set the relevant key inactive. The current schema stores verification copies in a protected table; production key lifecycle and KMS integration still require independent review.

## 4. Configure separate connection factories

The trusted deployment factory selected by `CONTROLADOR_STANDALONE_RUNTIME_FACTORY` must build and keep separate:
- schema/migration connection: DDL only, used during controlled startup/deployment;
- identity resolver connection: `controlador_identity_reader`, SELECT only;
- membership administration connection: `controlador_tenant_admin`, operator path only;
- tenant data connection: login granted `controlador_app`, wrapped in `PostgresTenantAssertionConnectionFactory`;
- worker connection: login granted `controlador_worker`, wrapped and scoped to each tenant+subject task;
- global calendar ingestion connection: `controlador_calendar_ingester`, INSERT only.

The app/worker wrapper injects the short-lived signed assertion transaction-locally before each SQL statement. It rejects autocommit and fails closed when called outside a verified request/task context. It also checks the actual LOGIN principal on every new connection: it must inherit only the requested app or worker group, must not be superuser/BYPASSRLS/CREATEDB/CREATEROLE/REPLICATION, must not inherit control-plane or PostgreSQL broad-data/file-execution roles, must not own protected tables or the security/data schemas, and must not have schema CREATE. Use `PostgresTenantAssertionConnectionFactory(raw_factory, required_group="controlador_worker")` for worker connections; the default group is `controlador_app`. Do not pass the unwrapped app or worker factory to tenant-owned repositories.

`PostgresTenantMembershipStore` now accepts distinct `schema_connection_factory`, `connection_factory` (identity reader) and `admin_connection_factory` arguments. Its `is_active` lookup uses the identity reader; provisioning/revocation methods use the admin factory; schema initialization uses the schema factory.

A custom runtime factory is mandatory when `CONTROLADOR_POSTGRES_TENANT_RLS_REQUIRED=1`. The WSGI boundary verifies OIDC, active membership and issues the signed assertion. The custom runtime factory must actually inject the scoped connection wrapper into every tenant-owned PostgreSQL repository; merely enabling the middleware is not enough.

## 5. Legacy rows and cutover

The migration is intentionally fail-closed:
- existing assistant conversation/message rows receive NULL tenant/subject columns and remain invisible to the app/worker roles until a separately verified owner backfill is performed;
- existing fiscal rows remain invisible until their owner mapping is proven and backfilled;
- existing unscoped lease rows remain invisible; pause workers and let leases expire or clean them under a reviewed maintenance procedure before resuming;
- existing direct tenant tables retain their stored tenant/subject values and are protected by the new policies.

Never guess a legacy `owner_id` mapping from a display name or email. A backfill must use a trusted, auditable mapping source and reject ambiguous ownership. The assistant owner hash for new tenant-scoped conversations is derived from the exact canonical `TenantContext.key`; legacy records are not silently reassigned.

## 6. Required proof before production

The PostgreSQL 16 adversarial workflow must demonstrate, using actual non-owner, non-superuser, non-BYPASSRLS login roles:
- all 31 tenant-owned tables have RLS enabled and forced;
- same-tenant cross-subject and cross-tenant reads are invisible;
- cross-scope inserts/updates/deletes are rejected;
- forged/missing/expired assertions and legacy `app.tenant_id` spoofing fail closed;
- assistant, fiscal and lease triggers bind ownership to verified claims;
- app cannot read signing keys or identity membership tables;
- worker has only its explicit table grants and requires a signed tenant+subject task assertion;
- identity, admin, audit and global ingester privileges are separated.

This CI test does not prove a live OIDC provider, production database grants, production key rotation, background task assertion propagation, backup/restore, disaster recovery, TLS deployment, pool lifecycle or runtime wiring. Those remain deployment gates. Do not enable remote PostgreSQL tenant access until they are independently verified.
