# OIDC to PostgreSQL tenant assertion boundary

## Purpose

This is an integration prototype for the signed tenant assertion introduced in
`storage/migrations/0002_signed_tenant_assertion_rls.sql`. It binds a validated
OIDC identity and an active, operator-provisioned tenant membership to
transaction-local PostgreSQL RLS context.

It is not a production deployment recipe and does not establish complete
tenant isolation across the application.

## Request path

1. The WSGI boundary accepts only a Bearer access token.
2. PyJWT verifies the signature using the configured JWKS client, an explicit
   RS256/ES256 allowlist, issuer, audience, expiry and issued-at claims.
3. The membership resolver checks the exact issuer + tenant + subject tuple.
   A missing, suspended or revoked membership rejects the request.
4. The server issues a short-lived HMAC assertion for that exact tenant and
   subject. The assertion is never copied to a response or client-controlled
   header.
5. A ContextVar scopes the assertion to the current request/task. It is reset
   after eager WSGI work and after lazy response iteration.
6. Tenant-owned storage uses
   `PostgresTenantAssertionConnectionFactory`. Each cursor statement first
   sets `app.tenant_assertion` transaction-locally. A commit or rollback
   therefore cannot leave the assertion active in a later transaction.

## Factory separation is mandatory

- Keep a raw, privileged connection factory only for migrations and the
  operator-controlled membership directory.
- The membership resolver must use that raw factory, otherwise authentication
  would recurse into itself.
- Wrap the connection factory used by tenant-owned application repositories
  with `PostgresTenantAssertionConnectionFactory`.
- The scoped factory fails closed when no authenticated request context exists.
  Background workers must use a separate explicit worker identity design; they
  must not borrow a previous HTTP request's context.
- Do not expose raw connections from the scoped wrapper or place the assertion
  in process-global variables, environment variables, logs, response headers,
  cookies or browser storage.

## Important limits

- The current SQL policy protects tenant scope on
  `public.ecosystem_records`; it does not yet enforce per-subject ownership.
  Tables with user-owned rows need a subject claim verifier and an explicit
  subject-level RLS policy, or an equivalent stronger data model.
- The current integration does not wire every repository in
  `StandaloneRuntime`; it is a reusable boundary and scoped connection
  adapter only.
- The live PostgreSQL workflow still needs a separate end-to-end test using
  the real OIDC middleware, real membership schema and restricted application
  role. The tests added here exercise JWT verification and connection scoping
  with isolated fakes.
- Key provisioning, key rotation/revocation, pool reset semantics, async
  server context propagation, worker identities, all tenant tables, role
  grants and production secret management remain open.
- Do not enable shared production storage or mark tenant isolation verified
  based on these tests alone.

## Safe rollout order

1. Review database roles and lock down the verifier schema and extension
   functions.
2. Provision a test signing key out-of-band and validate the real PostgreSQL
   verifier under a non-owner, non-superuser, non-BYPASSRLS role.
3. Run the OIDC + membership + scoped-factory integration test against that
   same database and role.
4. Inventory every repository and every table; add tenant and subject policies
   where required.
5. Test connection reuse, commit/rollback, parallel requests, request
   cancellation, revoked membership, key rotation and worker execution.
6. Only then consider deployment, with explicit operator approval and rollback.
