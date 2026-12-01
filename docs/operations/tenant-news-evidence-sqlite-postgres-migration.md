# Tenant news evidence SQLite to PostgreSQL migration

## Scope

`TenantNewsEvidenceSQLitePostgresMigrator` migrates the selected
tenant+subject evidence slice from `news-evidence.sqlite3` into the
append-only PostgreSQL `controlador_tenant_news_evidence` table.

The snapshot preserves publisher identity, evidence ID, fingerprint,
publication/ingestion timestamps and the full normalized evidence payload.
It does not infer truth, sentiment, direction, asset impact beyond the
already-recorded classifier output, or trading authorization.

## Preconditions

1. Resolve the trusted tenant and subject from the runtime identity boundary.
2. Stop news polling and evidence ingestion for the selected owner during the
   export/import window.
3. Verify the active SQLite path and take an independent source backup.
4. Provision the PostgreSQL schema with real shared-database and durability
   attestation.
5. Verify the configured news source policies and host allowlists. The
   PostgreSQL runtime flag is `CONTROLADOR_NEWS_EVIDENCE_POSTGRES_ENABLED`;
   it is scoped to the runtime's configured local service identity.
6. Confirm native PostgreSQL backup and isolated restore rehearsal.

## Export and import

Call `export_snapshot(trusted_context, destination)`, review the SHA-256,
size, owner and evidence count, then call
`import_snapshot(trusted_context, snapshot_path, manifest)`.

The importer validates payload identity against evidence_id/source_id/fingerprint,
uses a single transaction, inserts only the selected owner slice, treats
identical rows as unchanged, rejects conflicting or target-only owner rows,
and rolls back the full import on failure. The SQLite source remains intact.

An identical re-import must insert zero rows. Read back through
`PostgresNewsEvidenceStore(connection_factory, tenant_id, subject_id)` and
verify publisher, event classification, corroboration status, limitations and
timestamps.

## Safety and cutover

News evidence is an append-only record of source observations, not proof that a
headline is true or independently corroborated. Preserve source URLs,
publisher IDs, timestamps and limitations. Do not convert candidate matches
into confirmed facts.

Keep the source SQLite file and snapshot through the retention period. Enable
the PostgreSQL news-evidence runtime flag only after migration reconciliation,
source policy review, provider attestation, backup/restore and post-restart
runtime verification.
