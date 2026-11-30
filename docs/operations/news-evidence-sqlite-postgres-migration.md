# News evidence SQLite to PostgreSQL migration

## Scope and evidence semantics

`NewsEvidenceSQLitePostgresMigrator` migrates only the selected
tenant+subject slice from `news-evidence.sqlite3`. It preserves each
publisher observation, stable evidence ID, source ID/tier, fingerprint,
published/ingested timestamps, original payload, corroboration candidate
metadata and limitations.

The records remain append-only. A headline or RSS summary is not treated as
fact confirmation, and migration does not promote a source's trust tier or
create a trading signal.

## Preconditions

1. Resolve the trusted tenant+subject identity from the authenticated runtime.
2. Stop news polling and all evidence writes for the selected owner.
3. Verify the exact SQLite source path and take an independent backup.
4. Confirm PostgreSQL provider attestation, TLS verification, schema and
   native backup/isolated restore rehearsal.
5. Keep `CONTROLADOR_NEWS_EVIDENCE_POSTGRES_ENABLED` disabled until
   reconciliation and runtime restart verification pass.

## Export and import

Construct `NewsEvidenceSQLitePostgresMigrator(sqlite_path, factory)`.
Call `export_snapshot(context, destination)`, review owner, record count,
record digest, snapshot SHA-256 and byte size, then call
`import_snapshot(context, snapshot_path, manifest)`.

Import checks the full snapshot digest, owner binding, record digest and
payload shape. Existing evidence must match exactly. Conflicting evidence IDs,
duplicate keys and target-only owner rows abort the transaction. Successful
re-import is idempotent. The source database is never modified.

The runtime adapter is `PostgresNewsEvidenceStore`; it is append-only and
scoped to the configured tenant and subject. Its environment selector is
`CONTROLADOR_NEWS_EVIDENCE_POSTGRES_ENABLED=1`. The selector remains off by
default and must not be enabled before the external provider is attested.

## Cutover

After import, initialize the PostgreSQL store and verify that the
`NewsEvidenceCorroborator` loads the expected evidence for the same owner.
Verify another tenant with the same subject string sees no records. Restart
the runtime and confirm the configured source policies and evidence worker
are healthy. Retain the original SQLite source and snapshot through the
approved retention period.
