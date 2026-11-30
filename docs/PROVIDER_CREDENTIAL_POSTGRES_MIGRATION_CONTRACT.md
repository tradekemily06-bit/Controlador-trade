# Provider credential PostgreSQL migration contract

Date: 30 November 2026  
Branch: `fix/six-visible-areas-memory-capability`

## Scope and release rule

This contract covers the security-sensitive SQLite stores:

- `tenant-ctrader-oauth-state.sqlite3` — `TenantOAuthStateVault`.
- `tenant-ctrader-oauth-tokens.sqlite3` — `TenantOAuthTokenVault`.
- `tenant-mt5-relay-tokens.sqlite3` — `TenantMT5RelayTokenVault`.

It is a design and acceptance contract, not a claim that PostgreSQL adapters or a production migration already exist. SQLite remains the active runtime backend. No production credential export, cutover, or secret rotation is authorized by this document.

## Trust and cryptographic boundaries

1. Tenant and subject identifiers must come only from a verified `TenantContext`; never accept owner IDs from request payloads.
2. OAuth state is random, returned once, and stored only as a SHA-256 digest. It is short-lived, connection/provider-bound, and atomically consumable exactly once.
3. OAuth access/refresh tokens remain encrypted before persistence. PostgreSQL stores only ciphertext, opaque KMS key version, nonce/envelope metadata, expiry, scopes and revocation metadata. Never export plaintext tokens.
4. Token encryption AAD must remain byte-for-byte compatible with the current contract: canonical JSON containing tenant_id, subject_id, connection_id, provider_id and purpose `broker-oauth-token-v1`. Any AAD change requires an explicit decrypt/re-encrypt migration with both key versions available.
5. MT5 relay tokens are high-entropy bearer secrets. Persist only SHA-256 token hashes; reveal the raw token once at issue time. Never store or export raw relay tokens.
6. Secret values, authorization codes, OAuth state values, access/refresh tokens and relay tokens must never appear in logs, traces, exception messages, migration manifests or receipts.

## PostgreSQL relational schema

Use normalized relational tables; do not place the entire vault in a JSONB blob.

### `controlador_oauth_states`

- `state_hash TEXT PRIMARY KEY` (exactly 64 lowercase hexadecimal characters).
- `tenant_id TEXT NOT NULL`, `subject_id TEXT NOT NULL`.
- `connection_id TEXT NOT NULL`, `provider_id TEXT NOT NULL`.
- `expires_at TIMESTAMPTZ NOT NULL`, `consumed_at TIMESTAMPTZ NULL`.
- Index on `(tenant_id, subject_id, connection_id)` and an expiry cleanup index.
- Enforce provider/connection ownership in the application transaction using the trusted connection registry. Do not expose a broad SELECT policy to browser/runtime roles.

### `controlador_oauth_tokens`

- Owner and connection columns: `tenant_id`, `subject_id`, `connection_id`, `provider_id`, all NOT NULL.
- Envelope: `key_id TEXT NOT NULL`, `ciphertext BYTEA NOT NULL`.
- Metadata: `expires_at TIMESTAMPTZ NULL`, `scopes JSONB NOT NULL`, `updated_at TIMESTAMPTZ NOT NULL`, `revoked_at TIMESTAMPTZ NULL`.
- Composite primary key `(tenant_id, subject_id, connection_id)`.
- Check that ciphertext is non-empty and scopes is a JSON array of strings.
- Index for refresh candidates on `(tenant_id, subject_id, expires_at)` where `revoked_at IS NULL`; provider/owner index for bounded refresh-owner enumeration.

### `controlador_mt5_relay_tokens`

- `token_hash TEXT PRIMARY KEY` (64 lowercase hexadecimal characters).
- `tenant_id TEXT NOT NULL`, `subject_id TEXT NOT NULL`, `connection_id TEXT NOT NULL`, `source_id TEXT NOT NULL`.
- `created_at TIMESTAMPTZ NOT NULL`, `revoked_at TIMESTAMPTZ NULL`.
- Owner/connection index and unique active credential constraint for each `(tenant_id, subject_id, connection_id)`.
- Never persist the raw bearer token.

## Row-level security and database roles

- Enable and FORCE RLS on the OAuth token and relay tables. Policies must bind both `app.tenant_id` and `app.subject_id` for SELECT/INSERT/UPDATE/DELETE.
- Set owner context with transaction-local settings (`SET LOCAL` or parameterized `set_config(..., true)`) inside every transaction; never use session-global tenant settings on pooled connections.
- The OAuth state callback is intentionally resolved by a one-time opaque state digest before an authenticated browser session exists. Do not weaken tenant RLS with a permissive global policy. Implement a narrowly scoped SECURITY DEFINER consume function owned by a non-login migration role, with fixed search_path, minimal EXECUTE grants, atomic expiry/consumption checks, and only the minimum returned owner/connection/provider tuple. The application role must not have direct table-wide access to state rows.
- Runtime roles must not own tables, bypass RLS, or inherit migration-role privileges. Revoke PUBLIC privileges.
- Verify policies using a non-owner runtime role and two unrelated tenant/subject pairs.

## Transaction and API compatibility requirements

### OAuth state vault

- Preserve the current `issue(context, connection_id, provider_id)` and `consume(state)` behavior.
- Issue must verify that the trusted connection registry reports an owned PENDING connection for the allowlisted provider before inserting.
- Consume must hash the supplied state, reject malformed/unknown/expired/already-consumed values, and atomically mark one matching row consumed. Concurrent consumers must yield exactly one success.
- Expired and consumed rows may be cleaned up without changing observable callback semantics.

### OAuth token vault

- Preserve `store`, `resolve`, `list_refresh_owners`, `refresh_candidates` and `revoke`.
- Validate the connection/provider binding against the trusted registry before writes or resolution.
- Encrypt before opening the database transaction; persist the opaque key ID and ciphertext atomically. Upsert must not expose plaintext or reset revocation except through the explicit successful store path.
- Resolve must check owner, provider, connection status, revocation and expiry before decrypting. Expired access tokens remain unavailable except for the existing explicit refresh path.
- Refresh-owner enumeration must be bounded and fail rather than silently truncate; every returned owner must be revalidated against the registry.
- Revoke must be owner-scoped and erase ciphertext in the same transaction.

### MT5 relay token vault

- Preserve `issue`, `resolve`, `source_id` and `revoke`.
- Issue must verify an owned PENDING `mt5_relay` connection, revoke the previous active token and insert the new digest/source binding atomically.
- Resolve hashes the bearer token and returns only the trusted owner/connection tuple for a non-revoked record.
- Source lookup and revocation must be owner + subject + connection scoped.
- A token rotation must invalidate the previous bearer token immediately; concurrent issue attempts must serialize.

## Migration and reconciliation

1. Take an immutable, access-controlled SQLite snapshot and record its SHA-256, file size, schema version and source identity. Never include raw secret material in a manifest.
2. Export OAuth state digests and metadata only. Expired/consumed state rows may be excluded only under a documented deterministic cutoff and count reconciliation.
3. For OAuth token rows, copy ciphertext, key ID, expiry, scopes and revocation metadata byte-for-byte. Do not decrypt or re-encrypt during the first migration. Confirm the destination KMS can resolve every referenced key version before cutover.
4. For relay rows, copy token hashes and source/owner metadata only.
5. Reconcile per table and owner: row counts, primary-key uniqueness, metadata checksums, active/revoked counts, expiry buckets, foreign owner mapping and key-version inventory. Receipts must contain no credential material.
6. Run dry-run import, repeat-import idempotency, conflict detection, cross-owner access tests, concurrent consume/rotation tests, restart recovery, backup and restore against PostgreSQL.
7. Keep SQLite read-only and available for rollback until the cutover acceptance checklist passes. Define a write freeze or dual-write protocol; never allow uncoordinated dual writes.
8. After cutover, revoke/rotate any credential whose migration provenance or KMS key continuity cannot be proven.

## Required automated and operational acceptance

- Schema verification rejects missing columns, wrong types, missing constraints, missing RLS/FORCE RLS, permissive policies and unsafe role grants.
- Runtime-role tests prove tenant A cannot read, mutate, revoke or infer tenant B credentials.
- OAuth state tests prove exactly one winner under concurrent consume, correct expiry handling, provider/connection binding and no state-value persistence.
- Token tests prove authenticated encryption/AAD binding, wrong-owner/wrong-connection decrypt failure, key-version lookup, expired-token behavior, refresh candidate ordering, revoke semantics and no secret leakage.
- Relay tests prove one-time reveal, hash-only persistence, rotation invalidation, owner isolation and concurrent issue safety.
- Failure injection proves transaction rollback on KMS/database errors and that a pooled connection cannot retain another tenant's session context.
- Backup/restore drill proves encrypted token envelopes remain decryptable and relay hashes remain usable after restore.
- Multi-process tests must use the real shared PostgreSQL backend; process-local locks are not evidence of distributed correctness.

## Current implementation boundary

The source vaults are currently SQLite implementations in `integration/tenant_oauth_state_vault.py`, `integration/tenant_oauth_token_vault.py` and `integration/tenant_mt5_relay_onboarding.py`. The runtime inventory identifies these stores as P0. The repository has a provider-neutral secret-management boundary and PostgreSQL tenant-state/push primitives, but this does not constitute PostgreSQL adapters for these credential vaults.

No PostgreSQL migration, adapter, KMS-backed production key provider, production credential export, live provider handshake, or cutover is claimed here. The next code increment must implement and test the relational migration and repository adapters against PostgreSQL 16 before changing runtime selection.


## First PostgreSQL adapter implementation — 30 November 2026

Added `security/postgres_migrations/0002_provider_credential_vaults.sql` and `security/postgres_provider_credential_vaults.py`.

Implemented repository classes:
- `PostgresOAuthStateVault`: owner-scoped state issue; raw state is returned once and only its SHA-256 digest is stored; callback consumption calls a single atomic UPDATE-returning SECURITY DEFINER function, so concurrent callback attempts have one winner.
- `PostgresOAuthTokenVault`: injected KMS envelope encryption, byte-preserving ciphertext storage, exact existing AAD contract, owner-scoped RLS operations, expiry/scopes, bounded refresh-owner enumeration via a privileged function, refresh candidate listing, revocation and ciphertext tombstoning.
- `PostgresMT5RelayTokenVault`: hash-only token persistence, one-time raw token reveal, atomic rotation/revocation, owner-scoped source lookup and SECURITY DEFINER hash resolver for unauthenticated relay bootstrap. Rotation uses a transaction-scoped PostgreSQL advisory lock to serialize across workers.

Live PostgreSQL 16 tests are in `security/test_postgres_provider_credential_vaults.py`; CI is in `.github/workflows/postgres-provider-credentials.yml`.

### Mandatory deployment grants and remaining safety boundary

The migration intentionally revokes PUBLIC execution on the three SECURITY DEFINER functions. Deployment must grant EXECUTE only to the appropriate runtime/worker roles. These functions must be owned by a dedicated NOLOGIN function-owner role with BYPASSRLS, not by the application role; that role must have only the table privileges required by the functions. Runtime roles must not receive BYPASSRLS. The migration/test setup uses a privileged migration connection; production role ownership/grants are deployment-specific and still need an explicit reviewed provisioning script.

The runtime factory has not been switched. No production vault data was exported, no production KMS was configured, and no credential cutover occurred. SQLite remains active until live tests, role/grant verification, migration/reconciliation, backup/restore and rollback drills all pass.


## Role provisioning and CI correction — 30 November 2026

- Repaired the SQL migration ordering and function bodies. All three vault tables and their RLS policies are now created before the SECURITY DEFINER functions that reference them. The functions use the migration session's captured search_path; deployment must run migration 0002 with the dedicated, non-user-writable vault schema first in search_path and pg_catalog after it.
- Added `security/postgres_migrations/0003_provider_credential_role_grants.psql`. It requires pre-created role names and never creates passwords or roles. It fails closed unless the function owner is NOLOGIN+BYPASSRLS and the application/worker roles are not BYPASSRLS; it rejects those roles owning vault tables, transfers the three functions to the dedicated owner, grants that owner only state SELECT/UPDATE plus token/relay SELECT, grants the app its operational table privileges and only the callback/relay EXECUTE functions, grants the application RLS-scoped SELECT/INSERT/DELETE on OAuth state digests for its expiry/consumed-state cleanup, grants token/relay operations without DELETE, and grants the worker refresh-owner enumeration plus RLS-scoped OAuth-token SELECT/INSERT/UPDATE. It performs read-back assertions and exits non-zero on mismatch.
- Updated the PostgreSQL test fixture to use a distinct NOLOGIN+BYPASSRLS function owner and a normal LOGIN runtime role, then verify function ownership and role attributes before exercising tenant isolation/concurrency.
- The first provider-vault CI run failed at test collection because the workflow did not set PYTHONPATH to the repository root; no PostgreSQL test had run in that attempt. The workflow now sets `PYTHONPATH: .`.
- A new PostgreSQL run on the corrected migration/fixture is still required. Do not treat the earlier failed run as a product-level PostgreSQL test result.
- The provisioning script is committed but has not been executed against a deployment database or a production-like role set. KMS integration, SQLite export/import/reconciliation, backup/restore/rollback drills and runtime cutover remain open. SQLite remains active.


## Signed snapshot/import and restore-drill tooling — 30 November 2026

- Added `security/provider_credential_migration.py` to create immutable SQLite snapshots with SHA-256, byte size and SQLite `user_version`; the archive manifest includes per-table/per-owner row counts and payload checksums.
- Export policy is secret-safe: OAuth states export only unconsumed, unexpired SHA-256 digests; OAuth token rows preserve KMS `key_id` and ciphertext bytes without decrypting; MT5 relay exports only token hashes and metadata. The legacy relay SQLite schema stores a boolean revocation flag rather than a timestamp, so revoked rows are represented as revoked at the signed archive observation time; that limitation is explicit and must be accepted in reconciliation.
- Archives are HMAC-SHA256 signed with an externally supplied key (minimum 32 bytes). The signing key is not stored in the archive. Import requires the matching verification-key map, validates signature/checksums/counts/owner digests, applies owner GUCs and RLS, inserts without overwriting, and treats an existing row as idempotent only when its full contents match. Conflicts abort the whole transaction.
- Import defaults to dry-run and forces rollback after validation. Effective import requires a host-supplied KMS key-version validator for every referenced token key ID; ciphertext is copied byte-for-byte and never decrypted by the migration code.
- The dedicated import role is now a required deployment role. It must not BYPASSRLS or own vault tables; it receives only SELECT/INSERT, with per-owner RLS context. The app and worker remain non-BYPASSRLS; the worker receives the refresh-owner function plus owner-RLS-scoped SELECT/INSERT/UPDATE on OAuth token rows only (no state or relay access and no token DELETE). The function owner remains NOLOGIN+BYPASSRLS and receives only the table privileges required by the SECURITY DEFINER functions.
- Added tests for signed archive tamper detection, snapshot provenance, expired/consumed OAuth-state filtering, digest/ciphertext-only export, KMS key-version gate, PostgreSQL dry-run rollback, actual import, idempotent re-import, and pg_dump/pg_restore preservation of data, forced RLS and function ownership. CI installs PostgreSQL client tools and executes the role-provisioning and backup/restore drills.
- These are implementation/test additions, not yet evidence of a passing new CI run or a production restore. The provisioning script has not been executed against the deployment database; no live SQLite files have been exported; no production KMS key versions have been checked. Runtime remains on SQLite.


- Role-provisioning read-back also rejects superuser roles, inherited superuser/BYPASSRLS memberships, any membership on the four dedicated credential roles, and runtime ownership of the vault schema. The refresh worker has only the OAuth token access required by its repository methods, still constrained by tenant/subject RLS; it has no state or relay table access.


### Final least-privilege refinements before live validation

- Provisioning now rejects superuser roles, any inherited superuser/BYPASSRLS membership, any role membership on the four dedicated credential roles, and app/worker/import/function-owner ownership of either the vault schema or its tables.
- It resets existing direct grants before applying the allowlist. The application can issue/consume OAuth state and read/write/revoke tokens/relay records. It can SELECT only state digests belonging to its tenant/subject under forced RLS for cleanup; it cannot SELECT another owner’s state rows or DELETE token/relay rows. The refresh worker has owner-RLS-scoped SELECT/INSERT/UPDATE on OAuth token rows and the refresh-owner function only; it has no OAuth-state or relay-table access and no token DELETE. The importer has owner-RLS-scoped SELECT/INSERT only.
- Added explicit rollback-on-conflict coverage: an import that inserts earlier state/token rows and later encounters a relay metadata conflict must roll back all writes in that transaction.
- Added a real `pg_dump` / `pg_restore` integration drill that verifies all three vault datasets, forced RLS flags, and SECURITY DEFINER function ownership after restore.
- These tests and the deployment script are present in the branch; they remain pending execution in a fresh CI run and against the actual deployment roles/database.

 
## CI failure analysis and corrective changes — 30 November 2026

- Inspected failed PostgreSQL credential workflow run [46500570617](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46500570617) and general CI [46500570641](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46500570641).
- The three general-suite failures shared one export bug: the exporter queried generic table names, while the legacy SQLite databases use `tenant_oauth_states`, `tenant_oauth_tokens`, and `tenant_mt5_relay_tokens`. The exporter now maps logical archive names to the actual source tables.
- The PostgreSQL test fixture returned five values but two tests unpacked four; those tests now unpack the dedicated function-owner role as well. The fixture's OAuth state cleanup now has SELECT/INSERT/DELETE privileges, with SELECT constrained by forced tenant/subject RLS. The deployment role script grants the same scoped state-hash access; it does not expose plaintext OAuth state.
- The archive import integration test now revokes importer grants before dropping its temporary role, avoiding a teardown failure.
- The backup/restore test used a newer PostgreSQL client against PostgreSQL 16; the workflow now explicitly installs PostgreSQL 16 client utilities so `pg_restore` does not issue unsupported server settings.
- Added the missing standard-library `hmac` import to the archive signer/verifier.
- These corrections have been committed, but no subsequent CI result has yet been observed. They must not be described as passing until GitHub Actions executes the updated head.


## Runtime backend selection and live migration preparation — 30 November 2026

- Added `security/provider_credential_vault_factory.py` and wired it into `StandaloneRuntime`. The three provider credential vaults are selected atomically: SQLite remains the default; PostgreSQL requires one injected connection factory marked `shared_database=True` and `production_durable=True`. A PostgreSQL selection never creates the SQLite credential vault files and never silently falls back.
- The environment bootstrap now recognizes `CONTROLADOR_PROVIDER_CREDENTIAL_BACKEND=postgresql` with `CONTROLADOR_PROVIDER_CREDENTIAL_CONNECTION_FACTORY=module:callable` for the application role and, when cTrader OAuth is enabled, `CONTROLADOR_PROVIDER_CREDENTIAL_WORKER_CONNECTION_FACTORY=module:callable` for the distinct refresh-worker role. Both callables must satisfy the shared/durable factory attestations; the worker factory must be a different callable from the application factory. The worker factory is used for refresh-owner enumeration, whose SECURITY DEFINER function is not granted to the application role. These attestations are configuration guards, not live database health or role proof.
- cTrader state/token vaults are instantiated from the same backend only when cTrader OAuth is configured; the MT5 relay vault follows that same selected backend. The existing single-replica guard remains because many other runtime stores still use SQLite.
- Added factory tests for SQLite default behavior, atomic PostgreSQL selection, absence of SQLite fallback/files, KMS requirement, invalid backend rejection, shared/durable factory attestation, and runtime bootstrap injection.
- Added `docs/PROVIDER_CREDENTIAL_LIVE_MIGRATION_RUNBOOK.md` with the exact source filenames, role/KMS/HMAC prerequisites, export/dry-run/import/reconciliation steps, restore/rollback rehearsal and runtime cutover gates.
- PostgreSQL credential workflow on the latest code head passed: [run 46502788088](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46502788088). PostgreSQL fiscal/storage workflow passed: [run 46502787697](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46502787697). Full CI on that head has the full test suite passed; dependency audit and remaining build/smoke checks were still running at the time this entry was written.
- No production module:callable, database DSN, role set, KMS key, HMAC signing key or SQLite source files have been supplied to this session. Therefore the deployment plugin has not been loaded, no live source export/import has run, no production reconciliation or restore/rollback has been performed, and runtime remains on SQLite.


- The OAuth token repository now requires a distinct refresh-worker connection factory for `list_refresh_owners`. The app role does not receive EXECUTE on the cross-owner refresh enumeration function; the worker role receives only that function and no direct table privileges. The runtime factory rejects reusing the app factory for the worker role.


- Least-privilege refinement: the refresh-worker role now has EXECUTE only on `controlador_list_oauth_refresh_owners`; it receives no direct table privileges. The SECURITY DEFINER function owner performs the bounded token-owner read. The application role has no EXECUTE on this enumeration function.
