# PostgreSQL-native backup scheduler and worker design

Status: the isolated backup-control migration runner, global schema migrations v1–v4, read-only schema verifier, database-side schedule/worker transitions, verifier-only signed-attestation completion, and the worker/executor code are implemented in the authorized branch. The current HEAD still awaits full CI and live PostgreSQL validation. A foreground worker service and deployment bridge now exist, but no deployment-owned factory, hosted supervisor, runtime readiness wiring, or production operation is configured.

## Current safety boundary

The shared-storage runtime is intentionally blocked until a PostgreSQL-native backup scheduler is integrated. The local SQLite scheduler is not an acceptable substitute for remote operation. The operator-only PostgreSQL dump/restore/off-site pipeline is not an automatic scheduler and currently reports `production_durable_claim_trusted=false` and `manifest_signed=false`.

Do not remove the startup gate, create a local thread as a substitute, reuse notification outbox tables, or treat configuration flags as proof that a worker is running.

The multi-tenant startup gate also binds each signed backup/restore proof to the concrete host and database name exposed by the unwrapped PostgreSQL connection factory. It opens a read-only connection and compares the proof's source `system_identifier` with the live cluster identity returned by that same unwrapped factory; missing permission, unavailable identity, or a cluster mismatch blocks startup. Missing provider identity or a proof issued for a different database blocks startup before the anti-replay receipt is consumed. This prevents a valid signature for one database from being reused to bless a different configured endpoint. The signed durability manifest and derived runtime attestation must additionally carry distinct source/restore PostgreSQL `system_identifier` values and a matching SHA-256 security-inventory digest. Missing cluster identity, a same-cluster restore, or a changed RLS/role/ACL/extension/tablespace/logical-replication fingerprint blocks verification before the anti-replay receipt is consumed. A signed success flag, database label, or live worker PID alone is not restore proof.

## Migration numbering and compatibility

The tenant/application schema history is continuous through version 29. Version 21 is `narrow_identity_membership_lookup` in `postgres_tenant_rls_migrations()`; version 26 is the single-use backup-restore attestation registry; versions 27–29 harden identity-membership and worker-claim function ACLs. Do not append global backup-control objects as tenant migration 30, and do not renumber or rewrite historical migrations. The dedicated global `backup_control` history starts independently at version 1.


### Current implementation status

- Implemented: `security/postgres_backup_control_migrations.py` provides a separate checksum-verified runner with explicit migration authority, pre-provisioned schema-owner verification, transaction-local role assumption, fixed `search_path`, and a dedicated advisory lock.
- Implemented: global migration version 1 creates `backup_schedules` and `backup_runs`, uniqueness/lease/evidence constraints, and scheduling indexes. Global migration version 2 creates the explicit `backup_policy` row contract, a schedule-change audit ledger, and SECURITY DEFINER functions for policy configuration, schedule create/disable, due-occurrence materialization, run claim, lease renewal, and failure/retry. It seeds no operational policy; those functions fail closed until an authorized schedule administrator configures one. Global migration version 3 adds verifier-only completion; global migration version 4 adds `attestation_object_version` to `backup_runs` and replaces completion with a verifier-only function that requires and durably stores the exact S3 version ID for S3-backed attestations. The schema verifier now checks this column and the nine-argument completion function. Tenant migrations 1–29 remain separate and unchanged. Schedule create/enable/disable events record the authenticated `session_user`.
- Security boundaries: runtime roles receive no direct table privileges. The worker may execute only materialize/claim/renew/fail functions; the schedule administrator may configure policy and create/disable schedules. Worker and administrator identity are derived from `session_user`; the worker cannot complete a backup. Lease tokens are generated with pre-provisioned `pgcrypto`, stored only as SHA-256 digests, and returned only to the claiming worker. Expired leases increment fencing on reclaim and become terminally failed after the configured attempt limit.
- Implemented: `security/postgres_backup_control_schema_verifier.py` checks the read-only schema contract, table columns, indexes, constraints, role attributes, PUBLIC privileges, and per-function SECURITY DEFINER ownership/search_path/EXECUTE grants.
- Tests: `security/test_postgres_backup_control_migrations.py` now includes live PostgreSQL tests for two tenant search paths sharing one global migration history, role separation, no-policy fail-closed behavior, materialization, claim, renewal, retry, stale-fencing rejection, exhausted crashed leases, migration v4 history, exact attestation-version persistence, and schema verification. `security/test_postgres_backup_attestation_completion.py` also checks that every S3-backed attestation requires an explicit version ID and forwards it into the database completion call. These tests are written but have not passed CI on the current HEAD.
- Validation: earlier commits passed PostgreSQL/RLS and Windows checks. The current HEAD containing migrations v1–v4 has no reported CI run or live PostgreSQL result yet. Earlier CI failures were traced to Python source syntax/duplicate-fragment defects and were addressed in later commits, but this does not validate the current HEAD.
- Implemented in code: `security/postgres_backup_attestation_completion.py` verifies the version-4 signed durability manifest, source database identity, freshness and restore evidence, binds the content-addressed S3 manifest URI to the signed file digest and run UUID, then calls the verifier-only database transition using the active lease token and fencing value. It does not perform the backup or restore itself and does not sign with KMS; it independently reads the exact S3 manifest version, checks its KMS/COMPLIANCE metadata and read-back bytes, verifies the signature and source/restore evidence, checks the exact backup object version, then persists both object-version identifiers through the verifier-only database function.
- Implemented in code: `integration/postgres_backup_worker.py` provides a one-claim-at-a-time worker, database-time lease calculation, separate heartbeat connections, fencing-aware renewal, a sanitized pipeline context that does not expose the lease token, and failure recording through the narrow database API. It delegates execution to `integration/postgres_backup_job_executor.py`, which composes the isolated restore drill, exact-version backup publication, KMS durability-manifest signing, and a content-addressed manifest upload to S3 using KMS encryption and COMPLIANCE retention. It reads back the exact uploaded manifest version and verifies its bytes and metadata before handoff, with cancellation checks at stage boundaries. The restore probe reads PostgreSQL's cluster-wide `system_identifier` from `pg_control_system()` on both source and target, requires distinct identifiers, and rechecks source/target identity after dump/restore. It also fingerprints each user table's RLS-enabled/forced flags and every policy's name, command, permissive mode, role names (including `PUBLIC`), `USING`, and `WITH CHECK` expressions. The fingerprint now includes all `controlador_*` role attributes and membership edges (`ADMIN`, `INHERIT`, and `SET` options), because cluster-global roles are not carried by an ordinary database dump. It also fingerprints the current database owner and ACL, non-system schema owners/ACLs, relation and sequence owners/ACLs, column-level ACLs, routine owners/ACLs, type owners/ACLs, language/foreign-data-wrapper/foreign-server ACLs, large-object owners/ACLs, tablespace owners/ACLs, PostgreSQL parameter ACLs, and per-role/per-schema default privileges. Installed extensions are compared by name, version, schema, owner, relocatability, and configured-data table identities/filters. Role/database GUC settings are included through a SHA-256 digest only; raw values are never emitted because they may contain secrets. Database-default and relation-specific tablespace placement is compared by stable tablespace name. Logical publications are compared by owner, publish flags, and table/schema/column/filter definitions. Logical subscriptions are compared by database, owner, enabled state, slot name, publication names, origin, synchronization and apply options; per-relation subscription readiness states are also fingerprinted without volatile LSNs. Replication slot names, plugin/type, database, temporary flag and two-phase option are compared; active PID, xmin and WAL LSN positions are excluded as volatile runtime state and still require independent continuity/retention checks. PostgreSQL 16's `substream` mode is retained as its exact `f`/`t`/`p` character value, not collapsed to a boolean. `pg_subscription.subconninfo` is deliberately never selected because it can contain plaintext credentials. ACL entries are normalized to role names, `PUBLIC`, grantor, privilege type, and grant option; cluster OIDs are never persisted. Source and restored security fingerprints must match and are included in the separate KMS restore receipt. This prevents matching row counts and table names from being mistaken for proof that tenant-isolation policies and the required application-role graph survived restoration. The restore cluster must be pre-provisioned with the same application roles and memberships before the drill can pass. DNS aliases alone cannot attest an independent restore. The restore drill still invokes `pg_dump`/`pg_restore` with `--no-owner --no-acl`; therefore this attestation proves data, schema inventory, RLS policy equivalence, and the presence/configuration of the `controlador_*` role graph, but the isolated drill now detects mismatches in the inventoried database/schema/relation/routine/type ownership and ACLs plus default privileges; because the dump deliberately omits them, the restore target must be pre-provisioned with the exact matching state. The inventory does not prove that matching extension binaries are installed on the restore host, extension external configuration files are present, tablespace filesystem paths/storage characteristics match, replication slot active state, xmin/LSN continuity, physical standby configuration, WAL/archive configuration and upstream connection credentials are reconstructed, or role password verifiers are restored. Those remain explicit recovery blockers until separately provisioned and validated by an approved manifest or expanded inventory before a real disaster-recovery acceptance test. The configured probe identities must be permitted to execute the system-information and catalog inspection queries; do not grant broad monitoring or superuser roles merely to bypass this gate. If the provider cannot expose the identifier through an approved least-privilege grant, the drill fails closed and no durability evidence is signed. Completion is delegated to the verifier component using a distinct database identity.
- Implemented in code: `integration/postgres_backup_worker_service.py` provides a foreground lifecycle with SIGINT/SIGTERM handling, bounded retry backoff, cooperative stop between runs, strict validation of worker cycle result/status values, transition-triggered and throttled health snapshots, and an explicit `backup_readiness=false` signal. `integration/postgres_backup_worker_host.py` provides the module entrypoint (`python -m integration.postgres_backup_worker_host`), loads a deployment-owned `module.path:callable` factory from `CONTROLADOR_POSTGRES_BACKUP_WORKER_HOST_FACTORY`, validates that it returns a configured `PostgresBackupWorker`, and atomically writes a health file selected by `CONTROLADOR_POSTGRES_BACKUP_WORKER_HEALTH_FILE`. It does not load credentials, create cloud resources, start the HTTP runtime, or claim backup readiness. Tests were added for lifecycle, failure reporting, host-factory validation, and health-file behavior; they have not yet run in CI.
- Not implemented: deployment-owned drill/publisher and connection factories, real PostgreSQL worker/verifier login provisioning, cloud credentials/identity, hosted process supervisor/restart policy, independent readiness adapter, operational monitoring/alerting, and production operation.
- Process contract: start the foreground bridge with `python -m integration.postgres_backup_worker_host` under an external supervisor. Set `CONTROLADOR_POSTGRES_BACKUP_WORKER_HOST_FACTORY` to a trusted `module.path:callable` that returns a configured `PostgresBackupWorker`, and set `CONTROLADOR_POSTGRES_BACKUP_WORKER_HEALTH_FILE` to an absolute path in a pre-provisioned, service-writable directory. The factory mapping may set bounded `idle_interval_seconds` and `failure_backoff_max_seconds`; it must not return or wrap the HTTP runtime. The bridge intentionally has no built-in provider selection, credentials, supervisor, stop-file protocol, or cloud deployment. The supervisor must treat stale health-file timestamps and nonzero process exit as failure. The foreground service refreshes the health file on a separate heartbeat while `run_once()` is executing and publishes `cycle_in_progress` plus `cycle_started_at_unix`, so a long restore/upload is distinguishable from an idle worker. `process_healthy` is process liveness only; the supervisor must still evaluate the active database lease/heartbeat and configured maximum cycle duration rather than infer job progress from file freshness. The health report carries the worker PID's kernel start-time ticks, and the read-only probe rejects PID reuse by matching those ticks against `/proc`; the probe result still sets `supervision_verified=false` because it cannot attest the supervisor's restart policy or ownership. `backup_readiness` remains false. The foreground bridge is a process entrypoint, not proof of a deployed or supervised service. The verifier service independently reads and checks the exact S3 manifest version and the exact backup object version. It does not rerun the isolated PostgreSQL restore; it validates the signed restore-drill evidence produced by the separate KMS-attested pipeline. The runtime proof preserves the restore source/target cluster identifiers and the matching security-inventory digest from that signed manifest; these claims are mandatory, not inferred from `restore_succeeded`.

## Migration topology correction

The existing `PostgresTenantStorage.initialize_schema()` composes migrations 1–29 and applies them with a connection whose `search_path` is the current tenant/application schema. The live PostgreSQL integration fixture creates a fresh schema for each test and runs that same composition in it. Therefore, adding a database-global `backup_control` schema to this tenant migration list would couple one global control-plane object set to per-schema migration histories and can cause repeated cross-tenant DDL, ownership, and lifecycle conflicts.

A tenant migration 30 must **not** create the global backup control plane through `PostgresTenantStorage.initialize_schema()`. The backup control plane needs its own explicitly invoked, operator-controlled migration stream and its own version/checksum history in the dedicated `backup_control` schema (or another separately fixed control-plane namespace). That runner must require the pre-provisioned owner role, set a fixed safe search path, acquire a control-plane-specific advisory lock, validate immutable checksums, and fail closed if the role/schema contract is absent. Tenant migrations 1–29 remain unchanged and tenant-scoped. Any version-30 numbering in earlier drafts is superseded by this topology requirement; do not add version 30 to the tenant migration tuple.

The control-plane migration runner must be tested by applying it twice, from two independent tenant-schema contexts, and proving it creates/verifies only one global control-plane history without touching tenant tables. The test must also prove that ordinary runtime/application identities cannot invoke the migration runner or assume the schema-owner role.

Before the dedicated global migration version 1 was authored, its SQL was reviewed against the supported PostgreSQL versions, role bootstrap, schema search_path rules, and the independent schema verifier. The migration runner applies each migration and history row in one transaction and checks immutable checksums.

A separate legacy prerequisite must also be respected before a fresh database applies the immutable tenant RLS migration 20: that migration transfers SECURITY DEFINER function ownership to `controlador_rls_verifier` and `controlador_identity_verifier`, which PostgreSQL permits only when the target owner has CREATE on the containing schema at transfer time. The operator-controlled migration bootstrap must therefore ensure the `security` schema is owned/administrable by the migration principal and grant CREATE to those two verifier roles only for the migration window. After the complete tenant migration set succeeds, revoke those temporary CREATE grants, leaving only the intended USAGE and object privileges. Do not rewrite migration 20 to hide this prerequisite, because historical checksums are immutable. The CI fixture must exercise this exact grant/revoke lifecycle; it is not a production durability attestation.

## Control-plane data model

Backup scheduling is control-plane infrastructure, not tenant-owned application data. The initial design uses two dedicated tables in a separately protected `backup_control` schema, not in the tenant application schema:

- `backup_control.backup_schedules`: one durable recurring schedule per configured backup policy. Fields include schedule ID, enabled state, schedule kind/interval, next due timestamp, last materialized timestamp, creation/update timestamps, and an explicit policy version. No credentials, DSNs, private keys, or cloud client configuration are stored here.
- `backup_control.backup_runs`: durable execution ledger. Fields include run ID, schedule ID, unique scheduled occurrence, status, attempt count, available-at timestamp, lease owner, lease expiry, monotonically increasing fencing token, created/started/finished timestamps, bounded error code, artifact checksum/reference, restore verification result, and attestation reference. Enforce a unique key on (schedule ID, scheduled occurrence) so scheduler retries cannot create duplicate logical backups. It separately stores `object_version` for the backup artifact and `attestation_object_version` for the signed manifest object; these are distinct S3 version identifiers and must never be conflated.

This separation is deliberate. The existing tenant schema verifier discovers every table in `current_schema()`, expects tenant/owner RLS on application tables, and rejects unclassified tables. Putting global scheduler state there would either weaken that verifier or incorrectly force tenant RLS onto a control-plane queue. The scheduler tables instead live in the dedicated `backup_control` schema and are verified by a dedicated read-only backup-scheduler verifier that checks their exact columns, constraints, owners, role attributes, function definitions, and grants. The tenant schema verifier must remain unchanged and must not silently exempt the scheduler tables.

The run ledger is authoritative for recovery and audit. A schedule row alone is insufficient: it cannot distinguish an unattempted occurrence from a run whose worker crashed after uploading an artifact.

## Roles and privilege boundary

Before global backup-control migration version 1 runs, an operator-controlled bootstrap step outside the migration must provision the `backup_control` schema, its owner, the dedicated least-privilege group roles, and the deployment-specific migration login membership. The roles are separate from `controlador_app`, notification workers, timeframe workers, calendar ingesters, and the RLS verifier. Global migration version 1 must not create these roles or grant its own membership, because it must already be able to assume the schema-owner role before executing DDL:

- `controlador_backup_scheduler_owner`: NOLOGIN, NOSUPERUSER, NOCREATEDB, NOCREATEROLE, NOINHERIT, NOBYPASSRLS. Owns all control-plane tables and functions in the dedicated `backup_control` schema and narrowly scoped SECURITY DEFINER functions. It receives only the schema privileges needed to own/manage those objects.
- `controlador_backup_worker`: NOLOGIN group role. Receives USAGE on the dedicated `backup_control` schema so PostgreSQL can resolve approved worker function names, and may EXECUTE only materialize/claim/renew/fail operations. It receives no direct SELECT/INSERT/UPDATE/DELETE privileges on either table. It must not be able to mark a run successful.
- `controlador_backup_schedule_admin`: NOLOGIN group role for a separately controlled operator identity. It may EXECUTE only narrowly scoped schedule create/update/disable functions; it receives no direct table privileges and cannot claim or complete runs. Schedule changes must be audited with the authenticated `session_user`.
- `controlador_backup_attestation_verifier`: NOLOGIN group role for a separate attestation-verifier service identity. It may EXECUTE only the completion transition after that service independently validates the signed manifest, expected source identity, exact object version/checksum, and isolated restore evidence. The ordinary backup worker must not be a member.
- Deployment-specific login identities for worker, schedule administration, and attestation verification are provisioned outside the migration through separate role-grant processes. The application login must not be a member of any of these roles.

The bootstrap step must create the owner, worker, schedule-admin, and attestation-verifier group roles with the exact attributes above, provision distinct login identities, and grant the migration login membership in the owner role with `SET TRUE` and `INHERIT FALSE`. Grant each service login membership in exactly one corresponding group role with `INHERIT TRUE` and `SET TRUE`; the worker, schedule-admin, and verifier logins must be distinct. The schema verifier rejects missing identities, overlapping memberships, or memberships without both options. Global migration version 1 first verifies that all required roles exist and their attributes are exact; the runner separately verifies the pre-provisioned schema owner and assumes that owner role before executing DDL. The schema is created and PUBLIC privileges are revoked by the operator bootstrap before migration, not by the migration runner. The migration creates its tables as the owner role and records history in the same transaction. Do not let the migration login create roles, grant memberships, or self-elevate as part of the migration transaction. Do not grant schema USAGE to the application or unrelated runtime identities. Grant schema USAGE only to the three dedicated group roles that call functions. The worker must have no CREATE privilege on the schema. All SECURITY DEFINER functions must set a fixed safe search_path, schema-qualify referenced objects, revoke EXECUTE from PUBLIC, and grant EXECUTE to exactly one intended group role per operation. Function ownership and role attributes must be verified, not assumed. No function may accept arbitrary SQL, caller-supplied clock values, worker identities, unbounded retry times, or unbounded lease durations.

## Transactional worker protocol

The database API should expose only narrow operations:

1. `materialize_due_occurrences()`: uses database time and a database-side bounded catch-up policy, atomically locks due schedule rows with `FOR UPDATE SKIP LOCKED`, inserts one run per due occurrence with `ON CONFLICT DO NOTHING`, and advances `next_run_at` only in the same transaction. The caller cannot supply an arbitrary clock or unbounded materialization limit.
2. `claim_backup_run()`: derives the worker identity from the authenticated database session (`session_user`), uses database time, and applies lease duration from a bounded database-side policy; it atomically selects an available pending/retry run or an expired lease with `FOR UPDATE SKIP LOCKED`, increments its fencing token, sets a fresh unpredictable lease token/owner/expiry, and returns only the claimed run metadata. The caller must not supply an arbitrary worker identity or clock.
3. `renew_backup_run_lease(run_id, lease_token, fencing_token)`: uses database time and the bounded lease policy; succeeds only for the current unexpired lease, authenticated session identity, and exact fencing token.
4. `complete_backup_run(run_id, lease_token, fencing_token, evidence)`: callable only by `controlador_backup_attestation_verifier`, never by the worker. The verifier service must independently validate the signed manifest, expected source identity, exact off-site object version/checksum, isolated restore evidence, and attestation freshness before invoking this transition. The function stores bounded evidence references/checksums and marks the run complete only for the current unexpired lease and exact fencing token. A worker-supplied boolean is not verification.
5. `fail_backup_run(run_id, lease_token, fencing_token, error_code)`: callable by the worker only for its current lease and authenticated session identity; the database validates a bounded error-code allowlist and calculates retry/backoff itself, moving exhausted work to a terminal failed state. The caller cannot choose an arbitrary retry timestamp.
6. `create_or_update_backup_schedule(...)` and `disable_backup_schedule(schedule_id)`: callable only by `controlador_backup_schedule_admin`; validate bounded interval/catch-up/attempt parameters, use database time for audit fields, and record the authenticated operator identity. No application or worker role may mutate schedule definitions.

Every worker transition must be compare-and-set against the authenticated `session_user`, lease token, and fencing token. Completion additionally requires the distinct attestation-verifier identity; schedule mutations require the separate schedule-admin identity. Database timestamps (`clock_timestamp()`/`statement_timestamp()` as appropriate) are authoritative; callers cannot backdate leases or extend them with unbounded parameters. A stale worker must not be able to complete or fail a run after its lease expires and another worker claims it. Lease tokens must never be logged. Error strings must be bounded/sanitized; never persist DSNs, credentials, signed URLs, or secrets.

## Worker process and backup pipeline

The worker is a separately supervised process/service, independent of the HTTP runtime. It owns its own restricted PostgreSQL login and approved cloud identity. It performs:

1. materialize and claim due work using database time and the authenticated deployment identity;
2. run the existing PostgreSQL dump -> immutable off-site upload/read-back -> isolated restore -> externally signed manifest pipeline;
3. verify the returned signed manifest with a configured trusted public key and expected source identity;
4. complete the run with exact backup checksum, object version reference, restore result, and signed attestation ID;
5. renew leases while work is active and stop safely if lease renewal fails.

A worker crash must leave a reclaimable expired lease. Re-execution must be idempotent by logical scheduled occurrence and backup ID. If an upload succeeded but completion did not, the next attempt must reconcile the exact object/version and checksum before deciding whether to reuse or safely create a new artifact. It must not overwrite or silently bless a different backup.

The worker must have bounded concurrency, bounded retry/backoff, execution deadlines, heartbeat/status reporting, graceful shutdown, and an independent supervisor. It must not initialize MT5 or touch trading/order paths.

## Runtime readiness contract

The HTTP runtime must not create or supervise the backup worker as an in-process thread. Its foundation-status response exposes separate `process_liveness`, `worker_supervised`, `database_connection`, `persistence_ready`, and `backup_restore_proven` fields under `backup_worker`. Until an independently verified readiness adapter is integrated, these remain unverified/false even if a local SQLite scheduler reports `SUCCESS` or an adapter object is merely injected. Remote startup remains blocked unless a separately deployed backup-worker readiness adapter verifies all of the following from trusted deployment evidence:

- the PostgreSQL schema version and exact control-plane schema/table/constraint/role/function/grant contract are present, independently of the tenant RLS schema verifier;
- the scheduler control-plane can materialize and claim work using the dedicated worker identity without caller-supplied clock, lease duration, worker identity, or retry timestamp; schedule administration and attestation completion are exercised through their own distinct identities;
- an independent worker heartbeat is recent and belongs to the expected deployment identity;
- the most recent required backup run has a valid signed manifest and verified isolated restore/off-site evidence;
- configured RPO/RTO policy is present and within the operator-approved limits;
- the worker and storage health checks are current, not merely static environment booleans.

Missing, stale, contradictory, or unverifiable evidence fails closed. A boolean such as `shared_storage_verified=True` is not sufficient attestation. The existing SQLite scheduler remains local-only.

## Required tests before integration

- Dedicated global backup-control migration version 1 applies atomically and is checksum-stable, independently of tenant migrations 1–29.
- The tenant schema verifier continues to reject unknown application-schema tables; a separate control-plane verifier discovers only the two expected `backup_control` tables and fails readiness on unexpected tables, columns, owners, role attributes, function definitions, or grants.
- Role attributes, ownership, grants, PUBLIC revocations, function search_path, and exact EXECUTE privileges are asserted in PostgreSQL integration tests; worker, schedule-admin, and attestation-verifier identities are proven mutually non-interchangeable.
- App, notification, timeframe, calendar, and ordinary DB identities cannot read or mutate scheduler tables or invoke claim/transition functions.
- Two concurrent workers cannot claim the same occurrence.
- Expired leases are reclaimed with a higher fencing token; stale workers cannot renew, complete, or fail.
- Scheduler retries do not duplicate occurrences; missed intervals obey bounded catch-up policy.
- Crash injection after dump, upload, restore, signing, and before completion proves deterministic recovery and no false success.
- Invalid signatures, wrong source identity, wrong object version, checksum mismatch, unverified restore, stale heartbeat, and missing RPO/RTO all fail closed.
- Runtime startup tests prove remote startup is blocked without a real readiness adapter and that no SQLite scheduler or in-process backup thread is created in shared mode.

## Operational acceptance

Unit tests and fake S3/KMS adapters are not production proof. Before any production-durable claim, an operator-approved environment must run the complete pipeline with real PostgreSQL, cross-region versioned Object Lock storage, real KMS encryption/signing identities, and an isolated restore target. Capture signed evidence, verify it independently, test restore timing, and observe scheduled runs across a period that includes worker restart/recovery. No infrastructure or cloud resources are provisioned by this design.

## Implementation sequence

1. Review this contract and approve the operational schedule/RPO/RTO policy.
2. Implement the first dedicated `backup_control` migration (global version 1, not tenant migration 30) and its separate schema verifier with real PostgreSQL role/grant tests.
3. Implement database functions and concurrency/fencing tests.
4. Implement the independent worker service and failure-injection tests.
5. Integrate the existing signed backup/restore pipeline.
6. Add remote runtime readiness verification while preserving fail-closed startup.
7. Only after separate operator authorization, perform a controlled infrastructure proof. Until then, do not claim remote 24/7 or production durability.


## External liveness probe

`integration/postgres_backup_worker_healthcheck.py` provides a read-only probe for an external supervisor or monitoring agent:

```bash
python -m integration.postgres_backup_worker_healthcheck \
  --health-file /var/lib/controlador/backup-worker-health.json \
  --max-report-age-seconds 30 \
  --max-cycle-duration-seconds 7200
```

Exit code 0 means only that the worker PID is verifiably alive, its atomic health report is fresh, and any active cycle is within the configured maximum duration. The probe also compares the report's Linux `/proc/<pid>/stat` start-time ticks with the live process, so a recycled PID cannot satisfy liveness. Exit code 1 means the report/process/cycle failed the liveness contract. Its JSON output explicitly sets `supervision_verified=false`: the probe does not prove that systemd, Kubernetes, or another external supervisor owns the process. It does not restart the process, inspect PostgreSQL leases, validate the backup artifact, or assert backup readiness. The external supervisor must still apply its own restart policy and independently monitor the database lease/heartbeat; alerting and a real hosted supervisor remain deployment work. A `DEGRADED` but live process passes this liveness probe intentionally, because restarting on every pipeline error can create retry loops; operational backup failures must be alerted separately.


## External supervisor evidence verifier

`integration/postgres_backup_supervisor_healthcheck.py` validates a separate host-agent report for a systemd-managed backup worker. It is deliberately independent from the worker's own liveness report. The verifier requires a deployment-provisioned expected service-unit name and owner UID; a fresh JSON report in a trusted, non-group/world-writable directory and file; systemd active/running state; an approved restart policy and bounded restart count; matching live Linux process start-time ticks; active watchdog and database lease/heartbeat monitor attestations; and a successful external worker healthcheck exit code.

Example (the owner UID and unit must come from the actual deployment configuration):

```bash
python -m integration.postgres_backup_supervisor_healthcheck \
  --report-file /var/lib/controlador/supervisor/backup-worker.json \
  --expected-owner-uid 0 \
  --expected-unit controlador-backup-worker.service \
  --max-report-age-seconds 30 \
  --max-restarts 6
```

A successful result proves only that the trusted report satisfies this supervision contract at the time checked. It does not verify a live PostgreSQL connection, shared persistence, signed backup artifact, isolated restore, RPO/RTO, or production readiness; those fields remain false/unverified. The report producer must itself be a separately provisioned trusted host agent that obtains service state from the actual supervisor and monitors the database lease/heartbeat. A JSON report written by the worker itself is not acceptable evidence. The final report directory and file must be owned by the configured UID and not group/world writable. The verifier walks every absolute path component with directory file descriptors and O_NOFOLLOW, rejecting symlink components; intermediate directories must be root-owned or deployment-UID-owned and not group/world writable, except root-owned sticky ancestors such as /tmp. The final report directory remains strictly deployment-UID-owned and non-writable by group/world. The verifier is Linux-specific because it binds the supervisor's MainPID to `/proc/<pid>/stat` start-time ticks.

This verifier is not yet wired into the HTTP runtime readiness adapter. Until that adapter and the actual external host agent are deployed and independently exercised, runtime `worker_supervised` and `backup_readiness` remain false.


## HTTP runtime supervision-status integration

The local HTTP runtime can optionally load the concrete
`PostgresBackupSupervisorReadinessAdapter` from deployment environment
configuration. The adapter is read-only and calls the verifier above; arbitrary
injected objects are not accepted as proof by the foundation-status function.
Configure all three required values together:

- `CONTROLADOR_BACKUP_SUPERVISOR_REPORT_FILE`: report path on the same Linux host and PID namespace as the HTTP runtime;
- `CONTROLADOR_BACKUP_SUPERVISOR_OWNER_UID`: expected numeric owner UID of the report directory and file;
- `CONTROLADOR_BACKUP_SUPERVISOR_SYSTEMD_UNIT`: exact systemd unit name.

Optional bounded settings are `CONTROLADOR_BACKUP_SUPERVISOR_MAX_AGE_SECONDS`
(default 30) and `CONTROLADOR_BACKUP_SUPERVISOR_MAX_RESTARTS` (default 6).
Partial or invalid configuration fails closed. When valid evidence is read, the
HTTP foundation status may set `worker_supervised=true` and
`process_liveness=VERIFIED_BY_EXTERNAL_SUPERVISOR_REPORT`. It still reports
`database_connection=NOT_VERIFIED`, `persistence_ready=false`,
`backup_restore_proven=false`, `backup_readiness=false`, and
`production_claim_trusted=false`. The adapter is not a substitute for the
PostgreSQL scheduler gate and does not unlock remote startup.

This integration requires the worker and HTTP runtime to share the host's
`/proc` PID namespace and the report directory. It is not suitable for a
separate container/host unless an independently authenticated remote evidence
transport is implemented. No report producer, systemd unit, or host resource is
created by this code.
