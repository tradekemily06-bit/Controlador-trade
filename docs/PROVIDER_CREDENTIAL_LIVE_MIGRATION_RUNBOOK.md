# Provider credential vault — live migration runbook

Date: 30 November 2026  
Branch: `fix/six-visible-areas-memory-capability`  
Status: preparation only; no production migration is authorized or performed by this runbook.

## Scope and exact source files

The standalone runtime creates these SQLite files under `CONTROLADOR_RUNTIME_DIR`:

| Vault | Source file | SQLite table |
|---|---|---|
| cTrader OAuth state | `tenant-ctrader-oauth-state.sqlite3` | `tenant_oauth_states` |
| cTrader OAuth token envelope | `tenant-ctrader-oauth-tokens.sqlite3` | `tenant_oauth_tokens` |
| MT5 relay token | `tenant-mt5-relay-tokens.sqlite3` | `tenant_mt5_relay_tokens` |

The export utility maps these physical table names to the three logical PostgreSQL vault tables. It never exports raw OAuth state, access/refresh tokens, or raw relay bearer tokens.

## Mandatory deployment inputs

Before scheduling a maintenance window, the deployment owner must provide and verify:

- The actual `CONTROLADOR_RUNTIME_DIR` and a stable, exclusive snapshot of all three source files.
- A dedicated PostgreSQL database and non-user-writable schema. Migration owner, application role, refresh-worker role, and one-time importer role must be separately provisioned.
- The function owner must be `NOLOGIN BYPASSRLS`, not a superuser, and must not own the schema or vault tables. Application, worker and importer roles must not be superusers, must not have `BYPASSRLS`, must not inherit privileged roles, and must not be members of other roles.
- A production KMS provider that can decrypt every existing OAuth ciphertext using the original `key_id` and unchanged AAD. No test cipher is acceptable.
- A separate HMAC signing key of at least 32 random bytes, stored in the deployment secret manager and not in the archive, repository, shell history or logs.
- A reviewed database connection path for the app, worker and importer roles, using TLS and secrets from the secret manager.

If any input is missing, stop. Do not substitute local SQLite, a test cipher, a superuser application role, or a new KMS key that cannot decrypt the existing envelopes.

## Phase 1 — preflight and role provisioning

1. Put the application and all OAuth/relay writers into a maintenance/read-only state. Confirm no OAuth callback is in flight and no relay token is being rotated.
2. Take a separate encrypted, access-controlled backup of the three SQLite files. Record the backup identity, file sizes, timestamps and SHA-256 digests.
3. Create the dedicated schema and pre-provision the four database roles through the deployment's approved identity/authentication mechanism. The migration owner must retain schema/table ownership; the function owner must not own the schema or tables.
4. Apply `0002_provider_credential_vaults.sql` with the dedicated schema first in `search_path`, followed by `pg_catalog`. This is important because the SECURITY DEFINER functions capture the migration session's controlled search path.
5. Run `0003_provider_credential_role_grants.psql` with the exact schema and role names. It must complete its read-back assertions. Do not bypass a failed assertion or manually grant broad privileges to make startup succeed.
6. Verify with the application, worker and importer identities—not the migration owner—that RLS is forced, cross-owner reads return no rows, and the exact least-privilege grants work. A superuser-based test is not acceptance evidence.

## Phase 2 — signed source export

1. Keep all writers stopped. Export from the exact three files above using `export_provider_credential_vaults`.
2. Supply the HMAC key and key identifier through the secret manager at runtime. Never put the key in command-line arguments or logs.
3. Preserve the archive and its SHA-256 digest in encrypted, access-controlled storage. Do not email or upload it to a public artifact store.
4. Review the manifest: source snapshot hashes/sizes/schema versions, table counts, skipped expired/consumed OAuth states, owner counts/checksums, and the explicit no-plaintext secret policy.
5. If any source file is missing, corrupt, has an unexpected schema, or contains malformed ownership/key metadata, stop and keep SQLite as the active backend.

## Phase 3 — dry-run, KMS validation and effective import

1. Import with `dry_run=True` using the dedicated importer role and the matching HMAC verification key. The dry-run must validate the entire archive and roll back all database writes.
2. Run the production KMS key-version validator for every OAuth token `key_id`. It must confirm that the exact existing envelope is decryptable with the original tenant/subject/connection/provider/purpose AAD. The migration code itself must not decrypt the tokens.
3. Review the dry-run receipt and compare table and per-owner counts, checksums, active/revoked counts, expiry buckets, and skipped state counts against the signed manifest.
4. Only after written approval, repeat import with `dry_run=False`. Import must be one transaction. Any conflict must roll back all writes; exact matching rows may be accepted idempotently.
5. Re-run the import once to prove idempotency. The second import must insert zero rows and report every existing row as byte/metadata-identical.

## Phase 4 — backup, restore and rollback evidence

1. Take an encrypted PostgreSQL backup after import and preserve its digest, timestamp, database/schema identity and retention metadata.
2. Restore that backup into a separate isolated staging database. Never test restore by dropping or overwriting the production schema.
3. Re-run forced-RLS, function-owner, role-grant, row-count, owner-checksum and KMS decryptability checks against the restored staging database.
4. Record a rollback rehearsal: restore the pre-migration SQLite snapshots, prove the existing SQLite vault classes can reopen them, and confirm no token/state/relay credential was exposed in logs or receipts.
5. If backup restore, KMS decryptability, reconciliation or rollback fails, abort cutover. Retain PostgreSQL and SQLite evidence for investigation; SQLite remains active.

## Phase 5 — runtime integration gate

The standalone runtime now has an explicit atomic credential-vault factory. SQLite remains the default. PostgreSQL selection requires a trusted application connection factory through `CONTROLADOR_PROVIDER_CREDENTIAL_CONNECTION_FACTORY=module:callable`, and, when cTrader OAuth is enabled, a separate refresh-worker factory through `CONTROLADOR_PROVIDER_CREDENTIAL_WORKER_CONNECTION_FACTORY=module:callable`. Both must attest `shared_database=True` and `production_durable=True`; the worker factory must be a distinct callable using the non-BYPASSRLS worker role. The runtime bootstrap loads them only when `CONTROLADOR_PROVIDER_CREDENTIAL_BACKEND=postgresql`. The factory selects all enabled provider credential vaults together and does not create SQLite credential files or fall back after PostgreSQL is selected.

Before any runtime cutover:
- Configure the application factory to connect as the non-BYPASSRLS application role using TLS and deployment-managed secrets. Configure the separate worker factory to connect as the non-BYPASSRLS refresh-worker role; it must be able to execute only the bounded refresh-owner function and must have no direct table privileges. Do not put a database password in either module path or in the repository.
- Configure the production KMS cipher already used by the cTrader OAuth service; it must preserve the exact current AAD and resolve every migrated key version.
- Validate schema, RLS, role grants, KMS readiness and all three repositories from the actual runtime identity. The boolean factory attestations are configuration guards, not proof that the live database is healthy.
- Keep SQLite as the active backend until the deployment-specific migration and rollback gates below have been signed off. No automatic fallback to SQLite occurs after PostgreSQL selection.
- Add runtime-level integration tests proving OAuth callbacks, token refresh/revocation, relay bootstrap/rotation and process restart all use PostgreSQL.
- Keep order execution and money movement disabled; these vault migrations do not authorize trading.

Cutover requires a separately approved maintenance window, a write freeze, a final source snapshot, completed import/reconciliation, verified restore, and a rehearsed rollback. SQLite must remain immutable and available until the new runtime has passed acceptance. No uncoordinated dual writes are allowed.

## Current evidence and remaining external dependencies

- PostgreSQL 16 credential-vault integration workflow: passing on the branch; see [run 46501809646](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46501809646).
- PostgreSQL storage/fiscal contracts: passing; see [run 46501809690](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46501809690).
- Full CI run, including full test suite, dependency audit, Python compile, production-container build/smoke test and standalone analyst-container build/smoke test: see [run 46501809741](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46501809741). Check the final run conclusion before treating it as accepted.
- No production role provisioning, live SQLite snapshot/export, production KMS check, import, reconciliation, production backup/restore or runtime cutover has occurred. These require deployment infrastructure and authorized secret-manager/KMS access that are not available in this repository session.


- Least-privilege refinement: the refresh-worker role now has EXECUTE only on `controlador_list_oauth_refresh_owners`; it receives no direct table privileges. The SECURITY DEFINER function owner performs the bounded token-owner read. The application role has no EXECUTE on this enumeration function.
