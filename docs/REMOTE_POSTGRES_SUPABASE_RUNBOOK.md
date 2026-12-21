# Remote PostgreSQL and Supabase Deployment Runbook

## Selected hosting topology

The selected remote stack for this project is **Render for application/worker compute + the existing Supabase project for managed PostgreSQL**. Do not introduce a third hosting/database provider or a self-hosted systemd path as part of this rollout unless a documented technical blocker is raised and the user approves the change. The Supabase project is already provisioned in São Paulo; no application tables or migrations have been applied. Render is connected, but no services or Render Postgres instances have been created.

The remaining hosting decision is limited to the Render service region and an explicit monthly spend cap. **Render currently does not list a São Paulo region**: its [documented service regions](https://render.com/docs/regions) are Oregon, Ohio, Virginia, Frankfurt, and Singapore, while this Supabase database is in São Paulo (`sa-east-1`, see [Supabase's available regions](https://supabase.com/docs/guides/platform/regions)). Therefore, the selected providers cannot be co-located in the same region. Render private networking does not create a private link into Supabase; application-to-database traffic will cross the provider network boundary and must use verified TLS (`sslmode=verify-full`). Before creating any Render service, measure candidate-region latency to the Supabase database, assess the cross-region data path and data-residency implications, and approve the selected region. Render says a service's region cannot be changed after creation, so this choice must not be guessed. Until region and spend are approved, do not create services, databases, workers, or paid resources. Provider selection itself is no longer an open decision.

## Status and safety boundary

This runbook documents the deployment contract. It does not apply migrations, create Supabase objects, provision infrastructure, create secrets, start workers, deploy the application, or enable REAL execution.

The application remains in SIMULAÇÃO/read-only mode. Keep `execution_allowed=false`, `real_execution_allowed=false`, and `READ_ONLY_MISSION=True`. Do not initialize MT5, submit orders, or touch external DEMO positions.

## Seven-area functional readiness (code-level, not deployment attestation)

The seven visible areas and their handlers are registered in `build_standalone_application`. Registration is only a routing fact. `UnifiedEcosystemApplication.architecture()` deliberately reports every area's `functional_readiness` as `NOT_ATTESTED`; this is correct until live, tenant-scoped dependency checks and operational evidence exist. The following matrix describes the current code contract, not proof that a remote deployment is live:

| Area | Implemented code path | Remaining proof or dependency |
| --- | --- | --- |
| Cabine de Comando | Local system/risk/operations/notification summary; remote tenant-scoped inbox can be read. | Remote operational telemetry, risk, and system status adapters are not connected. Inbox availability alone is partial readiness. |
| Análise | Statistics, reports, market analysis, news, and calendar routing. | Remote statistics/reports need tenant-scoped decision storage; remote market/news providers need trusted tenant-aware adapters and fresh source evidence. A registered market analyzer is marked not tested. |
| Estudo | Curriculum, learning views, replay, strategy trials, calibration, robustness, and research sizing. | Remote learning needs tenant-scoped learning state; remote trial and snapshot operations require shared durable PostgreSQL stores and signed durability evidence. Caller-supplied learning snapshots cannot self-validate. |
| Memória | Local simulation view and tenant-scoped decision memory/outcome operations. | Remote history requires tenant memory storage. Tenant-scoped statistics and learning summaries remain explicitly adapter-required. |
| Reserva Fiscal | Local reserve plus Brazil/domestic and foreign pending queues; remote tenant fiscal repositories. | Remote reserve and both queues require the tenant fiscal store factory and verified request context. No tax calculation or money movement is authorized. |
| Assistente do Ecossistema | Local assistant and remote tenant assistant route. | Remote assistant requires a verified tenant context, tenant fiscal store factory, and a configured assistant. It is read-only and cannot authorize execution. |
| Central | Local connection/SaaS/preferences/provider status; remote tenant preferences. | Remote connections and market-data providers remain disconnected; tenant preferences alone make the area partial, not ready. |

Do not convert any of these code-level capabilities into an ONLINE or READY claim. The global runtime status must be based on live health/source freshness and the deployment's verified dependencies, not handler registration or a successful HTTP response. The current architecture response remains intentionally conservative until a separate readiness contract can prove each dependency in the authenticated request's tenant scope.

## Supabase project inspection (read-only)

The connected project was inspected without changing it:

- Project: `controlador-trade`, region `sa-east-1` (São Paulo), Free plan.
- PostgreSQL 17.12.
- `pgcrypto` is already installed in `extensions`.
- No Controlador application tables, RLS policies, or `controlador_*` roles exist yet.
- No Supabase migration history entries were returned.
- No `pg_cron` or `pg_net` extension is installed.
- Security, performance, and health advisor queries returned no lints.

The `public` schema has default ACLs for objects created by `postgres` that grant table, sequence, and function privileges to `anon`, `authenticated`, and `service_role`. PostgreSQL also grants function execution to `PUBLIC` by default. Supabase documents that these defaults apply to the role that creates the object and that revoking a schema-scoped function default does not remove the global `PUBLIC` function default.

## Supabase Data API exposure behavior

Supabase's current Data API behavior changed in 2026: newly created tables in the `public` schema are no longer automatically exposed to the Data API by default (enforced for all projects from 2026-10-30). This is separate from PostgreSQL grants and RLS. A table can exist and be correctly protected while remaining unavailable through PostgREST.

The Controlador remote design uses a trusted backend PostgreSQL connection with verified OIDC tenant context; it must not depend on browser access to the Data API or on broad `anon`, `authenticated`, or `service_role` grants. Do not add grants merely to make a table appear in the REST API. If a future feature explicitly requires Data API access, review the exact table, role, RLS policies, ownership predicates, and required operations first; never expose a service-role credential to a browser.

## Migration ownership and version 33

The Python migration sequence is contiguous through version 33. Version 33:

- Revokes existing privileges only on `controlador_*` objects owned by the role executing the migration.
- Removes default table/sequence/function grants to Supabase Data API roles for that same owner.
- Removes the global default function EXECUTE grant to `PUBLIC` for that owner.
- Does not attempt to alter `supabase_admin` defaults or objects owned by Supabase/security roles.
- Does not grant new privileges to runtime roles.

Important: PostgreSQL default privileges are owner-specific. The migration must run under the same database role that owns/creates the Controlador schema objects. If the deployment uses a dedicated schema owner, its own defaults must be controlled; changing another role's defaults requires PostgreSQL role membership. Do not assume that changing the migration login also changes defaults belonging to a different owner.

The normal runtime connection factory always sets `schema_migrations_allowed=False`. Runtime startup is read-only with respect to schema and must only verify the already-deployed schema. The migration runner independently rejects any connection factory that does not explicitly set `schema_migrations_allowed=True`, before opening a database connection; the existing shared-database and production-durability attestations remain additional gates. Schema changes belong to a separately controlled migration process using a dedicated, reviewed migration identity. No production migration has been run.

Important security qualification: `schema_migrations_allowed=True` is currently a code-level fail-closed switch, not a cryptographically authenticated operator approval or a complete migration authorization workflow. A Python callable in trusted process memory can set ordinary attributes; therefore this boolean must not be treated as a security boundary against arbitrary code execution. The repository does not yet contain a production-ready dedicated migration factory that binds a short-lived approval to the exact database identity, schema owner, migration checksum set, and operator/audit record. Until that workflow exists and is reviewed, keep all production migration paths disabled; do not construct a factory with migration permission for the live Supabase project.

## Required remote runtime configuration

The remote runtime fails closed unless all classified tenant repositories are configured. It requires:

- `CONTROLADOR_REMOTE_ACCESS_REQUIRED=1` (this flag itself activates the complete multi-tenant storage gate); `CONTROLADOR_MULTI_TENANT_STORAGE_REQUIRED=1` may also be set to make that requirement explicit.
- Shared PostgreSQL DSNs with `sslmode=verify-full`, `CONTROLADOR_POSTGRES_SHARED_DATABASE=1`, and no SQLite fallback.
- Dedicated identity DSN: `CONTROLADOR_POSTGRES_IDENTITY_DSN`.

### PostgreSQL login-role mapping (must be provisioned before runtime)

The migration-created `controlador_*` roles are deliberately `NOLOGIN` group roles. They are not credentials and must not be used directly as DSN usernames. The live runtime schema verifier checks the effective login's role memberships and rejects extra memberships:

- `CONTROLADOR_POSTGRES_DSN`: use a dedicated login role that is a member of `controlador_app` only. It must not be a member of `controlador_identity_reader`, `controlador_rls_verifier`, worker, provisioner, audit, calendar, or membership-administration roles.
- `CONTROLADOR_POSTGRES_IDENTITY_DSN`: use a different dedicated login role that is a member of `controlador_identity_reader` only. It must not inherit application or administrative privileges.
- Both login roles must be non-superuser, non-createdb, non-createrole, and must not have `BYPASSRLS`. Use separate generated credentials and store them only in the hosting platform's secret manager; never commit DSNs or passwords.
- Do not grant `service_role`, `postgres`, or `supabase_admin` to either runtime login. Do not reuse the project owner credential as an application or identity credential.
- Other restricted roles (background worker, timeframe worker, calendar ingester, audit reader, membership administrator, tenant provisioner, and RLS verifier) require their own explicitly scoped connection identities if/when their corresponding hosted processes are enabled. Do not attach these memberships to the web application's login.

This mapping is enforced by `PostgresTenantStorage.verify_schema()` using PostgreSQL role attributes and `pg_has_role(...)` checks. Merely creating the group roles in a migration is insufficient: the login roles and memberships must be provisioned separately and verified using the exact DSNs that Render will receive. The current Supabase project has no `controlador_*` roles or application migrations, so this prerequisite is not yet satisfied. No role, membership, password, grant, or migration has been created in the live project.

The application and identity DSNs are separate even though they target the same database. This separation is a security boundary, not an optional deployment convenience. Keep the runtime fail-closed if either credential is missing or the catalog verifier reports unexpected membership.
- Verified OIDC issuer, audience, and HTTPS JWKS URL: `CONTROLADOR_OIDC_ISSUER`, `CONTROLADOR_OIDC_AUDIENCE`, `CONTROLADOR_OIDC_JWKS_URL`.
- For a Render web service, bind `CONTROLADOR_BIND_HOST=0.0.0.0`; the server now prefers Render's platform-provided `PORT` and falls back to `CONTROLADOR_BIND_PORT` (default `8765`) only when `PORT` is absent. An explicitly malformed or out-of-range `PORT` blocks startup. Public binding still requires remote access and all OIDC settings above.
- A host-owned `CONTROLADOR_STANDALONE_RUNTIME_FACTORY=module:function` that injects the trusted secret resolver, provider adapter factories, PostgreSQL tenant-assertion signer, and required owner-scoped notification/push dependencies.
- Signed, fresh durability and isolated backup/restore attestations bound to the exact database host/name and live PostgreSQL cluster identity.
- All required stores: fiscal reserve, assistant conversations, market snapshots, strategy trials, operation learning, account and generic timeframes, economic calendar, tenant state, provider connections, decision memory, timeframe cycles, news evidence, notifications, OAuth state/tokens, MT5 relay tokens, TradingView webhooks/alerts, signal evidence, and tenant membership.

The runtime rejects partial storage rollouts. Enabling remote access selects every classified store and fails startup if any adapter, trusted OIDC boundary, or signed restore proof is missing.

The runtime's backup-mode gate now distinguishes the local SQLite scheduler from the separately hosted PostgreSQL backup worker. Shared-PostgreSQL startup rejects `CONTROLADOR_AUTOMATIC_BACKUP_ENABLED=1` and requires fresh, signed, independently verified Render/systemd worker-supervision evidence before creating runtime directories or locks. The evidence is supervision-only; signed durability and isolated restore remain separate required gates. This removes the unconditional code-path rejection of all remote startup, but does not mean the runtime can start today: the external monitor, concrete runtime factory, OIDC configuration, secrets, tenant adapters, and restore evidence are still absent.

## Concrete host-owned runtime factory contract

`CONTROLADOR_STANDALONE_RUNTIME_FACTORY=module:function` is only a loader hook. It is not itself a working deployment adapter and must not be pointed at a placeholder. The factory must return an active `StandaloneRuntime` and call `StandaloneRuntime.from_environment(...)` with host-owned dependencies. It must not read signing private keys from ordinary environment variables, expose provider secrets to browser code, or substitute in-memory/SQLite implementations for remote stores.

The current code contract requires these injected capabilities when remote access is enabled:

1. **Provider credentials and adapters**
   - `provider_secret_resolver` with a callable `resolve` method, backed by the deployment's secret manager.
   - A non-empty `provider_adapter_factories` mapping containing trusted adapter factories. Each adapter must be read-only for market data unless a separate, explicit, reviewed capability is later approved.
2. **PostgreSQL tenant assertion signing**
   - `postgres_assertion_signer_factory`, a host-owned callable that returns a signer with `issue(tenant_id, subject_id)`, the exact configured OIDC issuer, and audience `controlador-postgres-rls`.
   - The signing private key remains in the secret-management boundary. The app receives only the signer interface; public verification material and database assertions must not be confused with user access tokens.
3. **Owner-scoped notification delivery**
   - `tenant_notification_sink` (callable or object with `send`), `tenant_notification_owner_provider`, `tenant_notification_owner_validator`, and `tenant_notification_owner_outbox_factory`.
   - The notification worker is external to the web process for remote operation. It must resolve a verified tenant/owner for each delivery and must not use the local single-user outbox.
4. **Push subscription and receipt security**
   - `tenant_push_subscription_registry` whose `production_durable` property is exactly true.
   - `tenant_push_public_key_provider`, `tenant_push_receipt_context_provider`, and `tenant_push_receipt_context_validator` callables.
   - `tenant_push_receipt_service.verify_readiness()` must attest both `backend_durable=true` and `encryption_key_available=true`.
   - `tenant_push_allowed_origin` must be a valid HTTPS origin with no path, query, fragment, username, or password.
5. **External backup worker**
   - The backup worker host is a separate deployment-owned component, configured through `CONTROLADOR_POSTGRES_BACKUP_WORKER_HOST_FACTORY`; the web runtime must not start a local SQLite backup scheduler for shared PostgreSQL.
   - The independently operated Render evidence producer, pinned Ed25519 public key, worker service ID, signed fresh supervision report, and separate signed backup/restore proof remain independent requirements.

The current `from_environment` implementation creates the PostgreSQL tenant adapters and requires all classified stores when remote mode is enabled. It also requires the dedicated identity DSN, the calendar-ingester DSN, dedicated system tenant/subject and source policies for shared news evidence, and the full OIDC issuer/audience/JWKS configuration. The runtime's exact startup gates—not the presence of environment variable names—are authoritative.

**Important distinction:** supplying these dependencies only makes the runtime composition eligible for its existing checks. It does not waive the signed backup/restore attestation, active membership, RLS isolation, external worker supervision, region/cost approval, or real deployment tests. Do not create a fake factory merely to make the service start.

## Backup worker and deployment continuity

The backup worker process, worker host, and readiness verifier exist in code, but a real deployment still needs independently operated host components:

- A deployment-owned `CONTROLADOR_POSTGRES_BACKUP_WORKER_HOST_FACTORY`.
- The systemd supervisor is retained only as a reusable adapter for a future self-hosted deployment; it is not part of the selected Render + Supabase topology.
- An independently observable lease monitor. The worker's own heartbeat is not proof that leases are independently monitored.
- A separate off-site backup/restore drill that produces the signed durability and backup/restore attestations.

Render-specific supervision contract:

- The current `systemd` report verifier is only for a host where the deployment controls systemd and can independently verify the worker PID/start-time identity. It is not a valid Render proof and must not be configured on a Render worker.
- Render background workers run continuously but do not receive inbound traffic; Render's automatic HTTP/TCP health checks apply to web/private services, not background workers. A worker's process exit/lifecycle is platform-managed, but a live-yet-hung worker still needs an independent lease/heartbeat monitor.
- The repository now contains a Render-native signed-evidence verifier. This closes the code-side adapter requirement only; it does not create or configure a Render service, monitor, evidence producer, or report store.
- Deployment still requires an independently operated evidence producer that reads Render service/deploy lifecycle through a read-only API key and separately verifies PostgreSQL lease progress. It must distinguish platform process lifecycle from application progress, and must never convert either signal into backup/restore readiness.
- Do not create a worker or deploy until that adapter, the concrete runtime factory, OIDC/secrets, and an explicit monthly spending cap are ready and approved.

The code now includes a read-only `RenderBackupSupervisorReadinessAdapter`. It accepts evidence only through a separately configured `CONTROLADOR_RENDER_BACKUP_SUPERVISOR_EVIDENCE_FACTORY=module:function` and verifies an Ed25519-signed envelope against a pinned public key. The remaining Render-specific settings are:

- `CONTROLADOR_RENDER_BACKUP_WORKER_SERVICE_ID`: exact Render background-worker service ID.
- `CONTROLADOR_RENDER_BACKUP_SUPERVISOR_KEY_ID` and `CONTROLADOR_RENDER_BACKUP_SUPERVISOR_PUBLIC_KEY_B64`: pinned monitor signing identity; only the public key belongs in the application runtime.
- `CONTROLADOR_RENDER_BACKUP_SUPERVISOR_MAX_AGE_SECONDS` and `CONTROLADOR_RENDER_BACKUP_SUPERVISOR_MAX_RESTARTS`: bounded freshness and restart limits.

The signed payload contract requires the monitor to normalize Render's service suspension field to `service_suspended=false`, confirm service type `background_worker`, confirm a current deploy with status `live`, and count `server_restarted` events for the exact rolling 3600-second window. It must also include a fresh worker health heartbeat and a separately observed PostgreSQL lease monitor with `worker_progress_verified=true`. The runtime verifies the signature, exact service ID, freshness, one-hour restart window, worker heartbeat, and lease-monitor timestamps. Unknown, stale, unsigned, suspended, non-live, or unmonitored states fail closed.

The evidence factory must read Render state using a Render API key restricted to read-only service access; it must never receive deploy, restart, suspend, or configuration-write permissions. Its monitoring process must be independent of the backup worker. Do not put the Render API key or signing private key in the web application, the backup worker, source control, or the runtime's public-key configuration. The evidence provider's transport and storage are still deployment work; no Render API key, signer, monitor service, or report store has been configured or created.


Supervisor readiness proves process supervision only. It must never be treated as backup readiness or restore proof. Supabase Cron is not enabled or configured; no schedule has been created.

## Migration approval workflow: verified implementation gap

The current implementation has two separate safeguards, but not a complete operator-approval workflow:

- `EnvironmentPostgresConnectionFactory` always sets `schema_migrations_allowed = False`; its environment constructor does not provide a supported switch to turn this on. This correctly keeps ordinary runtime credentials away from DDL.
- `apply_postgres_migrations()` checks the callable factory's `shared_database`, `schema_migrations_allowed`, and `production_durable` attributes before opening a connection, then applies the supplied migration list under a PostgreSQL advisory transaction lock with checksum/history validation.

What is still missing is the dedicated migration-only path: a cryptographically signed approval bound to the exact database host/name, schema owner/role, ordered migration version/name/checksum set, expiry, and unique approval ID; an independently authenticated operator identity; and atomic anti-replay consumption recorded in the same database transaction as the migration. The current callable-attribute gate is a useful fail-closed boundary for runtime connections, but it is not proof of who approved a specific DDL change and does not prevent reuse of a copied approval artifact. Do not add an environment boolean to solve this. The migration workflow must use a distinct restricted migration identity, verify the signed approval before connecting, lock and consume the approval atomically, re-check exact target and checksums, and commit approval consumption together with the migrations. Ordinary application startup must remain read-only and must never run migrations.

## Deployment gates still open

1. Measure and approve a Render region despite the lack of a São Paulo region, accounting for cross-region latency to the existing Supabase `sa-east-1` database; also approve an explicit monthly cost cap. The provider pair is already selected: Render + Supabase.
2. Establish the schema-owner migration identity and a reviewed migration application process.
3. Configure OIDC issuer/audience/JWKS and the deployment secret manager.
4. Implement the host-owned runtime dependency factory and trusted provider adapters.
5. Install and independently supervise the backup worker and lease monitor.
6. Complete a real isolated backup/restore drill and publish signed evidence to the runtime host.
7. Deploy one remote replica and verify HTTPS health, RLS isolation, persistence, recovery, and worker continuity.
8. Validate the existing PWA on real Android/iOS devices and perform the device-off persistence test.

The current topology guard allows only one remote replica. Multi-replica/high-availability claims remain blocked until a separate distributed worker/lease and failover design is validated.

## Safe rollout sequence

1. Review the exact migration diff and CI results.
2. Confirm the schema-owner role and its default ACLs in a non-production database.
3. Apply migrations only through the separately approved migration identity and process.
4. Run read-only schema, role, ACL, RLS, and tenant/subject isolation verification.
5. Complete signed off-site backup/restore evidence before enabling the multi-tenant runtime gate.
6. Deploy only after provider, region, budget cap, secrets, and user approval are explicit.

Never run migrations from application startup. Never use a service-role key in the browser. Never treat local/synthetic CI as proof of remote 24/7 availability.

## Backup design constraint: keep the selected two-provider topology

The selected infrastructure boundary is Render + the existing Supabase project. The current repository also contains S3/KMS backup adapters; those adapters are reusable code, but enabling them would introduce AWS as a third provider. **Do not configure or activate the S3/KMS path for this rollout unless the user explicitly changes the two-provider decision.**

The connected Supabase project is currently on the Free plan. Supabase's current plan documentation says Free projects do not receive automatic database backups; automatic daily backups begin on Pro and above. Free projects can be exported manually with the Supabase CLI, but manual exports are not a 24/7 recovery control. Supabase also states that Free projects can pause after a week of inactivity. This means the current Free plan cannot support a truthful production durability or continuous-availability claim.

## Backup assurance gap under the two-provider constraint

A second review of the actual verifier, orchestrator, and tests confirms that the existing proof is intentionally stronger than a generic "backup exists" flag. It requires all of the following: a separately hosted/offsite artifact, exact immutable object version, at least 31 days of COMPLIANCE retention, encryption evidence, a separately hosted PostgreSQL restore target, successful `pg_dump`/`pg_restore`, data-integrity verification, distinct PostgreSQL cluster identities, matching RLS/security-catalog fingerprints, and an Ed25519-signed time-bounded manifest. The orchestrator's `ImmutableObjectStoreAdapter` and the tests currently encode S3 Object Lock + KMS semantics; the verifier separately hardcodes S3 version IDs and AWS ARN references.

The two-provider candidates described below do not currently demonstrate equivalent guarantees. Supabase-managed daily backups are provider-managed recovery points, not application-verifiable immutable 31-day offsite object versions. Render persistent-disk snapshots are a separate provider's storage boundary, but the documented daily snapshots/7-day retention do not establish COMPLIANCE/WORM immutability or the current 31-day retention requirement. A disk snapshot also does not by itself prove a successful isolated PostgreSQL restore. Therefore, **neither candidate can honestly be marked as satisfying the existing durability contract based on current evidence**.

This is now a genuine architecture decision, not a missing environment variable. Keep the production durability gate closed. To proceed without a third provider, a reviewed change must explicitly define and approve a different recovery assurance level (including retention, immutability, encryption trust boundary, RPO/RTO, restore isolation, and acceptable provider-managed evidence), then introduce a new versioned manifest/verifier and tests that preserve signature, freshness, exact-database binding, integrity, and RLS inventory checks. Do not silently weaken the current schema-v4 requirements or map provider-managed snapshots to `immutable_retention_verified=true`. If the existing WORM/31-day guarantee is non-negotiable, the two-provider restriction conflicts with that requirement and the user must explicitly authorize a different storage provider before implementation.

**Verified code-level incompatibility:** the current `verify_postgres_durability_attestation()` implementation does not yet accept either of the two paths below. It hard-requires an immutable version-specific `s3://` object reference, an AWS KMS key ARN, and independently verified source/restore PostgreSQL cluster identities. The current KMS signing pipeline also depends on S3 object versioning/retention and AWS KMS signatures. Therefore, a Supabase-managed backup receipt or a Render persistent-disk snapshot cannot currently satisfy `EnvironmentPostgresConnectionFactory.production_durable`. The two-provider alternatives below are architectural candidates, not deployable substitutes today. Do not set `production_durable=True`, synthesize an S3-shaped reference, or bypass the verifier to make remote startup pass. A separate provider-neutral signed evidence schema/verifier must be designed and tested for the chosen two-provider recovery path before this gate can open.

Two-provider-compatible paths that still need a deliberate decision and verification:

- **Supabase-managed backups:** upgrade the existing project to Pro (or higher) only after explicit budget approval. Pro includes daily backups retained for 7 days; PITR is a separate paid add-on. A dashboard restore is a provider-managed recovery path, but the application must still run an isolated restore/integrity drill before claiming the complete recovery objective.
- **Render-hosted backup artifact:** a dedicated Render background worker could write encrypted logical exports to a Render persistent disk. Render documents automatic daily disk snapshots retained for 7 days, in the same region as the service. Persistent disks are paid and have single-service/runtime limitations. This is not yet an approved or implemented backup design; it still needs an isolated PostgreSQL restore target, integrity/RLS inventory comparison, retention/deletion controls, and signed evidence. A disk snapshot alone is not a verified database restore.

Do not silently select either path, enable a paid plan, create a persistent disk, or turn on S3/KMS. Until a two-provider-compatible backup path is selected, implemented, and restore-tested, keep `backup_readiness=false`, `production_claim_trusted=false`, and the remote production gate closed. The existing worker/supervisor code proves neither backup durability nor 24/7 recovery.

## Official references

- Supabase API security and default privileges: https://supabase.com/docs/guides/api/securing-your-api
- Supabase database functions and function EXECUTE privileges: https://supabase.com/docs/guides/database/functions
- Supabase migration workflow and branching: https://supabase.com/docs/guides/deployment/branching/working-with-branches
- Supabase database backups: https://supabase.com/docs/guides/platform/backups
- Supabase Cron: https://supabase.com/docs/guides/cron
