# PostgreSQL tenant RLS deployment contract

Status: implementation contract for PR #599. Not a production deployment approval.

## Required order

1. Provision a PostgreSQL database and a separately controlled schema-migration identity.
2. Apply `PostgresTenantStorage.initialize_schema()` using the trusted schema connection factory. This applies migrations 1–20, including forced RLS.
3. Provision the HMAC verification row in `security.rls_signing_keys` out-of-band. The same key ID, secret and issuer must be supplied to the trusted OIDC boundary; never commit the secret or place it in client configuration.
4. Create separate login identities and grant each only its matching NOLOGIN group role:
   - `controlador_app`: tenant data requests; no key, identity, membership administration, or lease-table access.
   - `controlador_identity_reader`: read-only tenant directory/membership lookup.
   - `controlador_membership_admin`: operator-controlled membership provisioning/revocation and audit insertion.
   - `controlador_audit_reader`: read-only membership audit.
   - `controlador_tenant_provisioner`: explicit assistant/fiscal owner binding insert and revocation.
   - `controlador_calendar_ingester`: insert-only shared economic calendar ingestion.
   - `controlador_background_worker`: currently has no tenant-table or lease privileges.
5. Configure runtime DSNs:
   - `CONTROLADOR_POSTGRES_DSN`: restricted data login, member of `controlador_app`.
   - `CONTROLADOR_POSTGRES_IDENTITY_DSN`: separate login, member of `controlador_identity_reader`.
   - `CONTROLADOR_POSTGRES_SHARED_DATABASE=1`.
   - `CONTROLADOR_REMOTE_ACCESS_REQUIRED=1`.
6. Configure OIDC `CONTROLADOR_OIDC_ISSUER`, `CONTROLADOR_OIDC_AUDIENCE`, `CONTROLADOR_OIDC_JWKS_URL`, and `CONTROLADOR_OIDC_TENANT_CLAIM`.
7. Supply `CONTROLADOR_POSTGRES_RLS_KEY_ID` and `CONTROLADOR_POSTGRES_RLS_SECRET_HEX` from a secret manager. The secret must be at least 32 random bytes and match the protected verification row.
8. Start the runtime only after the read-only schema verification succeeds under the actual restricted app and identity logins.

The runtime does not run DDL as an app or identity login. If the 35-table forced-RLS catalog, policy expressions, role membership, or privilege checks do not match, startup fails closed.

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

The request runtime uses only the identity-reader connection for `is_active()`. The identity login has no direct `SELECT` privilege on the tenant directory or membership tables; it can call only `security.is_active_membership(issuer, tenant, subject)`, which returns a boolean. A separate NOLOGIN `controlador_identity_verifier` role owns that SECURITY DEFINER function and has narrowly scoped read access under its own RLS policy. Membership provisioning/revocation must run through a separate operator process using a login granted `controlador_membership_admin`. Do not give that credential to the HTTP runtime. The identity-reader role cannot enumerate membership records or access tenant data; the app role cannot access identity or audit tables.

## Timeframe leases and background workers — intentionally blocked

The two legacy shared lease tables are RLS-enabled and forced, but have no policy and no grants to the app or worker roles. This prevents one tenant's worker from claiming or releasing another tenant's lease through a shared key.

This also means the existing PostgreSQL timeframe worker lease path is not ready for production. The adapter's `ready_for_production` remains false. Do not enable account/generic timeframe PostgreSQL flags for production until a tenant+subject-scoped lease API, signed worker-task identity, fencing/lease ownership checks, retries and cross-tenant adversarial tests are implemented. A background process is not trusted merely because it is server-side.

## What the CI proves — and does not prove

The PostgreSQL 16 CI service uses restricted app and identity logins and tests tenant + subject isolation, invalid/expired signatures, mutable legacy GUC spoofing, assistant/fiscal owner binding, role separation, identity membership decisions without directory enumeration, lease denial, catalog coverage and request-scoped connection injection.

It does not prove live OIDC provider behavior, production key lifecycle, deployment IAM, backup/restore durability, pooler configuration, worker task identity, owner-binding completeness, or a production database deployment. Keep `production_durable` and production readiness false until those are independently verified.
