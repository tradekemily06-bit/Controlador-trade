# PostgreSQL tenant RLS deployment contract

Status: implementation contract for PR #601 (depends on PR #599). Not a production deployment approval.

## Required order

1. Provision a PostgreSQL database and a separately controlled schema-migration identity.
2. Apply `PostgresTenantStorage.initialize_schema()` using the trusted schema connection factory. This applies migrations 1–20 plus scoped worker-claim functions, including forced RLS.
3. Provision the HMAC verification row in `security.rls_signing_keys` out-of-band. The same key ID, secret and issuer must be supplied to the trusted OIDC boundary; never commit the secret or place it in client configuration.
4. Create separate login identities and grant each only its matching NOLOGIN group role:
   - `controlador_app`: tenant data requests; no key, identity, or membership administration.
   - `controlador_identity_reader`: read-only tenant directory/membership lookup.
   - `controlador_membership_admin`: operator-controlled membership provisioning/revocation and audit insertion.
   - `controlador_audit_reader`: read-only membership audit.
   - `controlador_tenant_provisioner`: explicit assistant/fiscal owner binding insert and revocation.
   - `controlador_calendar_ingester`: insert-only shared economic calendar ingestion.
   - `controlador_background_worker`: can execute only bounded timeframe/notification claim functions; no direct table or signing-key privileges.
   - `controlador_timeframe_worker_data`: tenant-scoped DML only on timeframe watches/results/leases/outbox and the minimum market-data/signal evidence tables; no Assistant, fiscal, identity, strategy, or signing-key access.
5. Configure runtime DSNs:
   - `CONTROLADOR_POSTGRES_DSN`: restricted data login, member of `controlador_app`.
   - `CONTROLADOR_POSTGRES_IDENTITY_DSN`: separate login, member of `controlador_identity_reader`.
   - `CONTROLADOR_POSTGRES_WORKER_DSN`: separate login, member of `controlador_background_worker`; claim functions only.
   - `CONTROLADOR_POSTGRES_WORKER_DATA_DSN`: separate login, member of `controlador_timeframe_worker_data`; signed tenant-scoped processing only.
   - `CONTROLADOR_POSTGRES_SHARED_DATABASE=1`.
   - `CONTROLADOR_REMOTE_ACCESS_REQUIRED=1`.
6. Configure OIDC `CONTROLADOR_OIDC_ISSUER`, `CONTROLADOR_OIDC_AUDIENCE`, `CONTROLADOR_OIDC_JWKS_URL`, and `CONTROLADOR_OIDC_TENANT_CLAIM`.
7. Supply `CONTROLADOR_POSTGRES_RLS_KEY_ID` and `CONTROLADOR_POSTGRES_RLS_SECRET_HEX` from a secret manager. The secret must be at least 32 random bytes and match the protected verification row.
8. Start the runtime only after the read-only schema verification succeeds under the actual restricted app and identity logins.

The runtime does not run DDL as an app or identity login. The read-only verifier discovers every regular or partitioned-parent table in the active application schema. Each discovered table must have an explicit classification; unknown tables fail startup until reviewed. All 35 required tenant/subject, owner-bound, identity-control, and shared-read-only tables must also retain their required forced-RLS and policy checks.

## Core tenant repository injection

When remote OIDC and PostgreSQL schema verification are enabled, the runtime can move these generic repositories from the local tenant-state SQLite file to the request-scoped PostgreSQL JSONB store, one by one:

- `CONTROLADOR_TENANT_STATE_POSTGRES_ENABLED=1`: ecosystem preferences and tenant notification state.
- `CONTROLADOR_PROVIDER_CONNECTIONS_POSTGRES_ENABLED=1`: broker/provider connection metadata.
- `CONTROLADOR_DECISION_MEMORY_POSTGRES_ENABLED=1`: tenant-scoped decision memory.
- `CONTROLADOR_TIMEFRAME_CYCLES_POSTGRES_ENABLED=1`: timeframe cycle history.

Each selected repository receives the same tenant/subject-scoped store, which injects the verified assertion transaction-locally. The flags are opt-in; unset flags preserve the existing SQLite path. The runtime's foundation report shows the active adapter per module. These injected generic adapters remain `INJECTED_UNVERIFIED` until independent backup/restore and durability evidence is supplied; selecting PostgreSQL does not certify production readiness.

Assistant conversations, news evidence, OAuth state/tokens, tenant notification delivery, signal evidence, and economic-calendar ingestion have specialized adapters and stricter owner, worker, or durability requirements. Do not mark them PostgreSQL-connected merely because their tables exist. They remain separate integration gates until their own runtime injection and adversarial tests pass.

## Owner bindings: Assistant and Reserva Fiscal

The legacy Assistant `owner` and fiscal `owner_id` values do not inherently prove tenant ownership. Do not infer a mapping from a display name, email, username, or a guess that owner ID equals OIDC subject.

An operator must establish exact, independently verified mappings in:
- `security.assistant_owner_bindings(owner, issuer, tenant_id, subject_id)`
- `security.fiscal_owner_bindings(owner_id, issuer, tenant_id, subject_id)`

Example shape only (replace every value with a verified record; never run this example as-is):

```sql
INSERT INTO security.assistant_owner_bindings(owner, issuer, tenant_id, subject_id)
VALUES ('<legacy-owner-key>', '<verified-issuer>', '<verified-tenant>', '<verified-subject>');

INSERT INTO security.fiscal_owner_bindings(owner_id, issuer, tenant_id, subject_id)
VALUES ('<legacy-owner-id>', '<verified-issuer>', '<verified-tenant>', '<verified-subject>');
```

The application role cannot read or mutate these mappings. Identity fields are immutable; a mapping can only be revoked. Rows without an active exact mapping remain invisible and cannot be written by remote tenant sessions.

## Membership and identity administration

The request runtime uses only the identity-reader connection for `is_active()`. Membership provisioning/revocation must run through a separate operator process using a login granted `controlador_membership_admin`. Do not give that credential to the HTTP runtime. The identity-reader role cannot access tenant data; the app role cannot access identity or audit tables.

## Timeframe leases and background workers

The two timeframe lease tables carry `tenant_id` and `subject_id`, have forced RLS policies using both verified claims, and grant lease DML only to the tenant data role. Legacy lease rows with NULL ownership remain invisible; they are never assigned to a tenant by inference.

The claim-worker login cannot SELECT watch, outbox, lease, identity, or signing-key tables. It can execute only three bounded SECURITY DEFINER claim functions: account timeframe watches, market timeframe watches, and owners with pending timeframe notifications. Those functions run as a non-login verifier role with a fixed search path, read only designated dispatch tables under explicit verifier-only RLS policies, and return short-lived HMAC assertions for the exact tenant + subject. The worker then uses a separate `controlador_timeframe_worker_data` login under that assertion; each processing thread scopes both the signed assertion and the restricted worker-data connection. That data role cannot read Assistant or fiscal tables, even when it holds a valid tenant assertion.

The worker signing key is stored only in `security.rls_signing_keys` under key ID `controlador-worker-v1` and issuer `urn:controlador:worker`. Provision this row out-of-band with a secret generated and held by the database/security operator. The worker login and app role never receive the signing secret. The claim-worker runtime receives `CONTROLADOR_POSTGRES_WORKER_DSN`; the processing path separately receives `CONTROLADOR_POSTGRES_WORKER_DATA_DSN`. Neither login receives the worker signing secret.

If the worker key, worker role, claim function, or role membership is missing, the adapter leaves `worker_lease_isolation_verified=false` and the timeframe workers remain stopped. The adapter's `ready_for_production` also requires the separate production durability attestation. CI proves the restricted claim path in PostgreSQL 16, but not live deployment role provisioning, worker host hardening, backup/restore durability, or production operation.

## What the CI proves — and does not prove

The PostgreSQL 16 CI service uses a restricted app login and tests tenant + subject isolation, invalid/expired signatures, mutable legacy GUC spoofing, assistant/fiscal owner binding, role separation, scoped worker claims, tenant-owned leases, catalog coverage and request-scoped connection injection.

It does not prove live OIDC provider behavior, production key lifecycle, deployment IAM, backup/restore durability, pooler configuration, production worker key lifecycle, owner-binding completeness, or a production database deployment. Keep `production_durable` and production readiness false until those are independently verified.
