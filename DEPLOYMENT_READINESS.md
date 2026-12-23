# Readiness for remote hosting

This branch is a preparation branch only. It is not a production deployment.

## Completed in this branch

- The container image sets `CONTROLADOR_BIND_HOST=0.0.0.0`, so the WSGI server can listen on the container network interface.
- Running `python app.py` directly on a workstation still defaults to loopback (`127.0.0.1`) unless explicitly configured.

## Verified blockers before production hosting

- The runtime composes JSON files and SQLite databases beneath `CONTROLADOR_RUNTIME_DIR`.
- The Docker build context excludes `.runtime`; container-local files are not a durable backup or a multi-instance data store.
- `DecisionStore` now supports opt-in fail-closed handling through `CONTROLADOR_DECISION_STORE_FAIL_CLOSED=1`; this surfaces SQLite errors but does not make SQLite remote, durable, multi-instance, or tenant-safe.
- The current application does not yet have a verified, production-ready Supabase/PostgreSQL persistence adapter for the operational runtime, decision store, execution ledger, lifecycle, checkpoints, and user/tenant isolation.
- The separately managed Supabase project was inspected and had no public application tables or migrations at the time of review.
- The Render workspace was inspected and had no web services or managed PostgreSQL instances at the time of review.

## Deployment must remain blocked until

1. A single authoritative remote database is selected and its schema/migrations are reviewed.
2. All required stores are migrated with explicit transaction, idempotency, and recovery semantics.
3. Authentication and row-level authorization are implemented and tested for every user-owned record.
4. No fallback silently writes production data to SQLite or container-local files.
5. Backup, restore, health checks, restart recovery, and multi-device persistence are tested.
6. DEMO-only operation and the REAL execution safety boundary are independently verified in the hosted environment.

## Safety

- Do not deploy this branch as production.
- Do not enable REAL execution or connect broker order execution.
- Do not import, modify, or close existing external DEMO positions as part of hosting work.
- Do not store credentials in source control.
- No database schema, secrets, services, billing, merge, or production deployment are changed by this branch.

## Validation still required

The branch must pass the repository's CI and application tests. A successful container bind configuration alone does not prove production readiness. The fail-closed DecisionStore mode must also be exercised in CI; it is only a guard against silent local SQLite loss, not evidence of hosted persistence.
