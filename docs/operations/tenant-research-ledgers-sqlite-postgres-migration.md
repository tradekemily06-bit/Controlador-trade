# Evidence, market snapshots, strategy trials, and learning migration

## Scope

`analysis/tenant_research_ledger_sqlite_postgres_migration.py` migrates the
append-only research/audit data for one trusted tenant+subject from the four
separate SQLite stores used by the standalone runtime:

- signal evidence and outcomes: `tenant-signal-evidence.sqlite3`;
- market snapshots: `market-snapshots.sqlite3`;
- strategy trials and robustness assessments: `strategy-trials.sqlite3`;
- operation-learning journal: `operation-learning.sqlite3`.

The migrator requires an explicit mapping of all four source files. It exports a
single owner-scoped, SHA-256-bound snapshot, validates every source table and
row shape, imports all eight owner slices in one PostgreSQL transaction,
rejects conflicts and target-only rows, and preserves each SQLite source.

## Preconditions

1. Resolve a trusted `TenantContext` from the authenticated identity layer.
2. Quiesce writes to all four source domains for the selected tenant+subject.
   In particular, stop evidence capture, snapshot recording, strategy trial
   writes, and operation-learning journal appends.
3. Confirm each SQLite path is the exact active runtime file and has a verified
   backup. Do not substitute another tenant's or an old backup's file.
4. Confirm the target provider is the approved shared PostgreSQL database with
   real durability attestation and applied schema migrations.
5. Verify PostgreSQL backup and isolated restore rehearsal before any cutover.
6. Keep PostgreSQL feature flags disabled throughout rehearsal.

## Export

Construct the migrator with:

- `signal_evidence`: the active signal evidence SQLite file;
- `market_snapshots`: the active market snapshot SQLite file;
- `strategy_trials`: the active strategy ledger SQLite file;
- `operation_learning`: the active operation-learning SQLite file;
- the approved attested PostgreSQL connection factory.

Call `export_snapshot(trusted_context, destination)`. Review the manifest's
tenant, subject, SHA-256, byte size, and row counts for each source table.
The operation opens each source read-only and does not modify or delete source
rows.

## Import and verification

Call `import_snapshot(trusted_context, snapshot_path, manifest)`. The importer
copies only rows matching the trusted tenant+subject pair. It preserves
append-only evidence, strategy trial hashes, robustness assessments, and the
operation-learning previous-hash chain order. SQLite integer booleans are
normalized to PostgreSQL booleans; the PostgreSQL journal sequence is generated
by the destination rather than copied from a local database.

An identical re-import must insert zero rows and report all existing rows as
unchanged. Any differing immutable row, duplicate source key, unexpected
target-only row, invalid owner, or altered snapshot aborts the complete
transaction.

After import, independently read back each domain through its PostgreSQL
repository and compare counts, keys, hashes, timestamps, evidence/outcome
semantics, strategy trial phases, robustness assessments, and learning-chain
continuity. Do not infer win probability from evidence-strength scores; retain
the existing score semantics.

## Failure and cutover

On failure, the PostgreSQL transaction is rolled back and all SQLite sources
remain intact. Preserve snapshots, manifests, logs, and database state. Never
overwrite immutable research rows to force a match.

Do not activate the corresponding runtime adapters until OIDC and membership
checks, provider attestation, AWS encrypted immutable backup publication,
isolated restore, owner reconciliation, and post-restart runtime composition
have all been proven. These migration tools do not themselves perform a
production migration or enable trading execution. SIMULAÇÃO remains the
default and REAL/order submission remains disabled.
