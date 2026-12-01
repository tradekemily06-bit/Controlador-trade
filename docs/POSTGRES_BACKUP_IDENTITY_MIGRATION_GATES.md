# PostgreSQL backup, identity and legacy migration gates

This document records the implementation contract for the remaining foundation work. It is not evidence that a provider, identity verifier, migration, KMS key, object store or production database has been configured.

## 1. PostgreSQL backup and restore

### Required provider boundary

The runtime must accept an explicitly injected provider implementing:

- backup_shared_database(): create a consistent PostgreSQL-native custom-format dump using a supported PostgreSQL client/server version pair.
- verify_artifact(artifact): verify archive readability, byte length, SHA-256 and immutable artifact metadata.
- restore_to_isolated_target(artifact, target): restore only to a separately provisioned, isolated scratch database; never overwrite the source or a live tenant database.
- run_restore_drill(artifact): execute the isolated restore and validate schema, extensions, constraints, row counts for critical tables and tenant/subject partition checks.
- readiness(): report provider identity, last successful backup, last successful restore drill, retention, encryption and off-host replication as separate facts.

A shared PostgreSQL database contains records for multiple tenants. A full database dump therefore has shared-database scope, not a single-tenant scope. The service must not label it as a tenant-only backup. Tenant-specific exports require a separate, explicitly filtered and reconciled export format.

### Artifact handling

- Use PostgreSQL-native pg_dump custom format and pg_restore; pin and record tool versions.
- Do not put a password-bearing DSN in process arguments or logs. Use a short-lived, permission-restricted libpq service/credential file or an approved secret-provider integration.
- Encrypt artifacts with an envelope key managed outside the application; record key ID and encryption metadata, never key material.
- Replicate off-host to versioned immutable storage with a documented retention policy.
- Write to a temporary artifact, fsync where supported, verify checksum/archive readability, then publish atomically.
- Never report BACKUP_VERIFIED based only on successful command exit. A restore drill is a separate required signal.
- Do not run pg_restore --clean, --create, or any command that can target the live database from the application request path.

### Acceptance tests

- PostgreSQL integration test creates a backup, checks checksum and archive listing, restores to an isolated scratch database, and validates critical tables and constraints.
- A second run is idempotent with a distinct artifact ID and no overwrite.
- Invalid/corrupt artifacts fail before restore; restore failures leave the source unchanged.
- Cross-tenant records remain present in a full shared backup and are still isolated after restore.
- Missing KMS/off-host/restore-drill capabilities produce an explicit not-ready status.
- Tests use disposable databases; production credentials are never used by CI.

## 2. OIDC identity on every API request

The repository already wires `OIDCIdentityMiddleware` in `create_application()` when remote access is required. It verifies JWT signatures using the configured JWKS client, issuer, audience and temporal claims, then checks the active `(issuer, tenant_id, subject_id)` membership before injecting trusted WSGI identity. The remaining gap is broad end-to-end coverage of the real application bootstrap and deployed configuration, not absence of a verifier.

Required behavior:

1. Extract only the bearer token from Authorization; ignore tenant, subject, issuer and role headers from the client.
2. Verify signature against the issuer's HTTPS JWKS, with an explicit algorithm allowlist (RS256/ES256 only), bounded key cache and safe key-rotation refresh.
3. Validate exact issuer, API audience, expiry, not-before and issued-at constraints; reject malformed, unsigned, wrong-algorithm and ambiguous tokens.
4. Resolve (issuer, subject) through the provisioned membership directory. Do not accept a client-selected tenant claim as authorization.
5. Check active tenant and active membership on every request, then create an immutable TenantContext.
6. Put that context in a private WSGI environ key and ensure direct access cannot bypass the verifier by forging proxy headers or WSGI values.
7. Reject remote requests when verifier, membership store or trusted transport configuration is unavailable.

The middleware must be tested through the actual `create_application()` / `StandaloneWSGIApplication` entry point, not only as a unit helper. Tests must cover two tenants with the same subject, two subjects in one tenant, revoked membership, suspended tenant, invalid signature, issuer/audience mismatch, expired token, JWKS rotation, and missing verifier. Roles must not be treated as authorization until route-level policy is implemented.

## 3. Controlled legacy migration

No legacy SQLite source is deleted, rewritten or reassigned automatically.

### Migration phases

1. Inventory: identify exact source database, schema version, file size, SHA-256, integrity-check result and table counts. Open source read-only.
2. Ownership mapping: require an explicit, reviewed mapping from each legacy owner to exactly one (tenant_id, subject_id). Ambiguous or shared owners are quarantined; never guess.
3. Export: create a consistent SQLite snapshot and a versioned manifest with source checksum, schema version, counts and mapping reference.
4. Dry run: import into an isolated PostgreSQL staging namespace; validate required fields, foreign keys, uniqueness, dates, currency precision and owner scope.
5. Reconciliation: compare source and target row counts and canonical per-record hashes. Report inserted, already-present, rejected and unmatched records.
6. Commit: perform a tenant-scoped, idempotent import under a migration ID and transaction. Record the migration ledger and source manifest.
7. Verify: rerun the import and require zero new writes; compare hashes and ownership again.
8. Rollback: remove only rows tagged with the failed migration ID from the staging/target scope, under a separately tested transaction. Keep the source SQLite file unchanged.
9. Cutover: only after approval, switch the runtime to the verified target. Retain the source snapshot under the retention policy.

Fiscal records and assistant conversations require separate migration adapters and manifests. Assistant messages preserve ordering, role, timestamps and conversation ownership; idempotency keys must not collide across owners. Fiscal amounts must preserve decimal precision and currency/jurisdiction metadata.

### Acceptance tests

- Explicit owner mapping is mandatory; missing, duplicate or conflicting mappings quarantine the affected records.
- Dry-run mode has no writes to the target's live schema.
- Re-running the same migration ID creates no duplicates.
- Altering a source record after manifest creation invalidates the migration.
- A mid-import failure rolls back the transaction and leaves the original source unchanged.
- Reconciliation catches missing, extra, changed and cross-tenant rows.
- Fiscal and assistant histories are tested independently and then together in a disposable multi-tenant PostgreSQL environment.

## 4. Production durability attestation

production_durable=True must never be set by an environment flag or a caller-supplied boolean alone. A production provider may attest readiness only after it has verified, from live deployment evidence:

- shared PostgreSQL endpoint and TLS certificate verification;
- migration version and schema compatibility;
- backup provider, encryption, off-host retention and a recent successful isolated restore drill;
- tenant membership resolver and request identity verifier;
- every critical repository wired to the shared provider (no silent SQLite fallback);
- multi-tenant isolation, concurrency and restart recovery tests;
- operational monitoring, connection limits, timeouts and recovery procedures.

The attestation must be immutable for a specific provider/configuration fingerprint and expire or become invalid when that fingerprint changes. Any missing evidence keeps the runtime fail-closed.

## 5. Current status

The following are implementation facts, not production-readiness claims:

- PostgreSQL-native custom-format backup, protected libpq service/pass files,
  SHA-256 manifest and archive-list verification are implemented.
- PostgreSQL AES-256-GCM envelope encryption, AWS KMS wrapping, S3 offsite
  adapter with immutable Object Lock support, isolated restore into a
  pre-provisioned empty target, and an independent one-shot worker are
  implemented. Real AWS bucket/KMS/IAM provisioning, an actual offsite backup,
  an installed scheduler, and a successful isolated restore drill remain
  unverified.
- OIDC/JWKS middleware is wired through `create_application()` when remote
  access is required. It verifies token signature, issuer, audience and time
  claims; checks active tenant membership and role assignments; injects trusted
  identity only after verification; and the standalone API enforces route-level
  viewer/member/operator/admin permissions. Unit and live PostgreSQL membership
  tests exist. A real IdP deployment, provisioned tenant directory, production
  key rotation and deployed end-to-end rehearsal remain pending.
- Fiscal SQLite-to-PostgreSQL migration has a dedicated owner-scoped export,
  import, reconciliation and rollback implementation with live PostgreSQL
  integration tests.
- Tenant state and decision-memory migration has an owner-scoped migrator,
  runbook and live PostgreSQL integration coverage.
- Assistant conversation history and tenant notification inbox/outbox now have
  dedicated owner-scoped migration implementations and operator runbooks.
  Legacy conversation ownership is ambiguous unless the old SQLite database is
  proven single-user; the migrator refuses to imply that an unscoped legacy
  file belongs to multiple tenants.
- Signal evidence/outcomes, market snapshots, strategy trials/robustness and
  operation-learning journal now have a multi-source SQLite-to-PostgreSQL
  migrator, including source-specific database paths and hash-chain validation.
- New conversation, notification and research migration integration tests are
  registered in CI. Their result must be checked on the latest completed run;
  code addition alone is not test evidence.
- Remaining legacy consumers, including OAuth/webhook secrets, economic
  calendar history and global legacy decision history, still require their own
  inventory, migration/reconciliation and runtime-composition evidence.
- Production durability attestation based on a live provider/configuration
  fingerprint, real backup/restore evidence, and full post-restart runtime
  composition is not implemented. PostgreSQL flags remain fail-closed.
- The PR is not merged; no production migration has been executed. SIMULAÇÃO
  remains the default; REAL execution and broker order submission remain
  disabled.
