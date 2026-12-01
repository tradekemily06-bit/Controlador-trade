# PostgreSQL RLS trust-boundary finding

## Status

**NOT READY FOR MULTI-TENANT PRODUCTION.** Migration
`0001_tenant_scoped_ecosystem_records.sql` uses
`current_setting('app.tenant_id', true)` as the RLS predicate. The adapter sets
that value with `set_config()` on each transaction.

PostgreSQL documents `set_config()` as a function that sets a run-time
configuration parameter. A role able to execute ordinary SQL can therefore
change this custom setting unless a separate trust mechanism is added.

## Adversarial evidence

The workflow `.github/workflows/postgres-rls-adversarial.yml` starts a real
PostgreSQL 16 server, applies migration 0001, and provisions a runtime login
that is not a superuser, table owner, or BYPASSRLS role. The integration test
checks that:

- no tenant context returns no rows;
- the role cannot assume the postgres role;
- setting tenant A shows tenant A rows;
- the same role can change the custom setting to tenant B and read tenant B;
- the same spoofed context can update tenant B data.

The test is deliberately an exploit-reproduction test. A passing CI run means
the weakness was reproduced against PostgreSQL, not that RLS isolation passed.

## Required remediation before READY

Replace the freely selectable tenant GUC as the authorization source. The
tenant context must be verifiable independently of caller-controlled session
settings. A candidate design is a short-lived, audience-bound, signed tenant
assertion issued only after OIDC identity and tenant-membership validation,
then verified inside PostgreSQL by a tightly permissioned function whose
verification material cannot be read or changed by the runtime role.

The implementation must also:

1. revoke runtime access to migration/owner roles and all DDL privileges;
2. ensure the runtime role is not superuser, table owner, or BYPASSRLS;
3. ensure the runtime role cannot read signing/verification secrets or alter
   verifier functions, policies, or trusted tenant mappings;
4. reject missing, malformed, expired, wrong-audience, and invalid-signature
   tenant assertions (default deny);
5. test cross-tenant SELECT, INSERT, UPDATE, DELETE, worker claim/lease,
   execution-intent and event access using the real restricted role;
6. test concurrent requests and connection-pool reuse to detect tenant-context
   leakage between transactions;
7. test the real OIDC-to-tenant-membership-to-database-context path.

A signed assertion protects against a SQL session changing the tenant claim
without a valid signature; it does not protect against full compromise of the
trusted issuer or its signing key. Those remain separate security boundaries.

## Gate

Keep production storage NOT_CONFIGURED / NOT_DURABLE and SaaS tenant isolation
unverified until the remediation and adversarial tests pass. Do not migrate the
local SQLite databases or enable production operations based on the current
GUC-only policy.
