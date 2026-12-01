# Tenant OAuth, relay, TradingView secret and alert migration

## Scope

`integration/tenant_credentials_sqlite_postgres_migration.py` migrates five
separate owner-scoped SQLite stores:

- cTrader OAuth states;
- cTrader OAuth token records;
- MT5 relay token records;
- TradingView webhook secret records;
- TradingView alert events.

The migrator copies only the selected trusted tenant+subject rows, writes a
SHA-256-bound snapshot, imports all five domains in one PostgreSQL transaction,
reconciles existing records, rejects conflicts and target-only rows, and never
deletes the SQLite sources.

## Secret-handling guarantees

- OAuth access/refresh token material is already encrypted in the source vault.
  The migration copies `key_id` and `ciphertext_b64` byte-for-byte; it does not
  decrypt or export plaintext tokens.
- MT5 relay tokens and TradingView webhook secrets are represented by hashes,
  not raw secrets. The migration copies only those hashes.
- OAuth state values are represented by hashes. Consumed and expired OAuth
  states are intentionally omitted; only unconsumed, unexpired states are
  exported.
- TradingView alert payloads are preserved as structured JSON. They must be
  reviewed for unexpected sensitive fields before operational cutover.

The snapshot still contains encrypted credential blobs and operational
metadata. Store it only in an access-restricted, encrypted-at-rest location;
never attach it to tickets or expose it in logs.

## Preconditions

1. Resolve the trusted `TenantContext` from OIDC middleware. Never take
   tenant/subject ownership from a request body.
2. Quiesce OAuth callback/state consumption, token refresh/revocation, MT5
   relay token issuance/revocation, TradingView secret rotation and alert
   ingestion for the selected owner.
3. Verify all five SQLite paths are the active runtime files and take
   independently verified source backups.
4. Confirm the PostgreSQL target schema is provisioned and the provider has
   real shared-database and production-durability attestation.
5. Confirm the encryption key referenced by every `key_id` remains available
   to the target vault. If keys are being rotated, use a separately reviewed
   rewrap workflow; do not silently rewrite ciphertext during this migration.
6. Confirm PostgreSQL native backup and isolated restore rehearsal have passed.
7. Keep all credential/TradingView PostgreSQL feature flags disabled during
   rehearsal.

## Export

Pass a mapping with exactly these keys to
`TenantCredentialsSQLitePostgresMigrator`:

- `oauth_state`
- `oauth_tokens`
- `mt5_relay`
- `tv_webhook`
- `tv_alerts`

Call `export_snapshot(trusted_context, destination)`. Review the owner,
snapshot checksum/size, row counts and the exported active OAuth-state count.
The returned manifest explicitly states that ciphertext was copied without
decryption and raw secrets were not exported.

## Import and reconciliation

Call `import_snapshot(trusted_context, snapshot_path, manifest)`. The import
uses one transaction for all five domains. Existing identical rows are
unchanged; any conflicting credential, duplicate source key, owner mismatch,
expired OAuth state, or unexpected target-only owner row aborts and rolls back
the entire import.

An identical re-import must insert zero rows. Verify the resulting token
ciphertext and `key_id` through the target vault without exposing decrypted
values. Verify relay and webhook hashes, alert event IDs, payloads, and
timestamps through their PostgreSQL repositories.

## Failure and cutover

On failure, preserve source SQLite files, snapshot, manifest and target
evidence. Never replace a credential conflict automatically. If an OAuth
state expires between export and import, re-export rather than importing a
stale state. The source files remain authoritative until a separately approved
cutover.

Do not enable the PostgreSQL runtime adapters until OIDC role enforcement,
real provider attestation, KMS key access, S3 Object Lock publication,
isolated restore, post-restart runtime composition and owner reconciliation
have been proven. This migration does not enable broker order submission or
REAL mode.
