# Readiness for remote hosting

This branch is a preparation branch only. It is not a production deployment.

## Completed in this branch

- The container image sets `CONTROLADOR_BIND_HOST=0.0.0.0`, so the WSGI server can listen on the container network interface.
- Running `python app.py` directly on a workstation still defaults to loopback (`127.0.0.1`) unless explicitly configured.
- `DecisionStore` supports opt-in fail-closed handling through `CONTROLADOR_DECISION_STORE_FAIL_CLOSED=1`. This surfaces SQLite errors but does not make SQLite remote, durable, multi-instance, or tenant-safe.

## Latest CI evidence

Latest validated commit: `3a79b8576199d9fe0d73eb63957248cdd5d1582a`

GitHub Actions run: [CI #11224](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/51451790160)

The run completed successfully. The full suite reported 1,435 passed tests; robustness tests, dependency security audit, Python compilation, production container build, production container health smoke test, and Windows PowerShell validation also passed.

The preceding commit `6bf31027daeaced16779916a79ec72041ff66743` deliberately changed remote mutation authorization to fail closed: a caller-supplied identity header is no longer accepted as proof of authentication. A verified OIDC/JWT verifier is not implemented yet, so remote mutations remain disabled.

The run completed successfully, including:
- P1.9 robustness tests;
- full test suite;
- dependency security audit;
- Python compilation;
- production container build;
- production container health smoke test;
- Windows PowerShell validation;
- protected-branch compatibility check.

This is branch-level code/build validation only. It is not evidence of remote persistence, production deployment, or a 24/7 service.

## Latest remote identity hardening

- Latest validated branch commit: `3a79b8576199d9fe0d73eb63957248cdd5d1582a`.
- [CI #11224](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/51451790160) completed successfully: 1,435 tests passed, robustness tests passed, dependency audit passed, Python compilation passed, production container build and health smoke test passed, and Windows PowerShell validation passed.
- Remote mutation authorization now rejects all remote mutations until a real OIDC/JWT verifier is implemented. A client-supplied identity header is not trusted.
- This is a temporary fail-closed safety state, not completed remote authentication. Remote read endpoints still require a separate authorization review.

## Verified blockers before production hosting

- The runtime composes JSON files and SQLite databases beneath `CONTROLADOR_RUNTIME_DIR`.
- The Docker build context excludes `.runtime`; container-local files are not a durable backup or a multi-instance data store.
- The current application does not yet have a verified, production-ready Supabase/PostgreSQL persistence adapter for the operational runtime, decision store, execution ledger, lifecycle, checkpoints, and user/tenant isolation.
- The independent Supabase project `jpdaafkopztuelbpihaq` is healthy (PostgreSQL 17), but its `public` schema currently has no application tables. Security and performance advisor queries returned no lints; with no application tables, that is not evidence that the future schema or policies are secure.
- The Render workspace currently has no web services and no managed PostgreSQL instances.
- The Lovable-managed backend and the independent Supabase project are separate systems; they must not be treated as already connected.

## Deployment must remain blocked until

1. A single authoritative remote database is selected and its schema/migrations are reviewed.
2. All required stores are migrated with explicit transaction, idempotency, and recovery semantics.
3. Authentication and row-level authorization are implemented and tested for every user-owned record.
4. No fallback silently writes production data to SQLite or container-local files.
5. Backup, restore, health checks, restart recovery, and multi-device persistence are tested.
6. DEMO-only operation and the REAL execution safety boundary are independently verified in the hosted environment.
7. The service's free-tier limits, sleep behavior, and any billing exposure are checked before service creation or deployment.

## Safety

- Do not deploy this branch as production.
- Do not enable REAL execution or connect broker order execution.
- Do not import, modify, or close existing external DEMO positions as part of hosting work.
- Do not store credentials in source control.
- No database schema, secrets, services, billing, merge, or production deployment are changed by this branch.

## Validation still required

CI passing validates the code and container build on this preparation branch. It does not validate the hosted database, identity provider, RLS policies, backup/restore, remote restart recovery, multi-device persistence, or 7-day operation with the user's PC turned off. Those require a separately approved infrastructure implementation and live verification.

## Follow-up validation — CI #11225

Latest documented validation update: commit `10440d1`.

GitHub Actions run: [CI #11225](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/51452074893)

The run completed successfully. The CI and Windows PowerShell validation jobs passed. The CI job completed the robustness suite, full test suite, dependency security audit, Python compilation, production container build, and production container health smoke test. The protected-branch compatibility check and required commit-status publication also passed.

This follow-up updates the evidence record only. It does not change the remote-hosting blockers above: no independent Supabase application tables, no Render service or managed PostgreSQL, no verified OIDC/JWT provider, and no production persistence adapter have been established. The Lovable application remains a separate project and is not connected to this preparation branch.
