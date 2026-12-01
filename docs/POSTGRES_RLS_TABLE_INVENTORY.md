# PostgreSQL RLS table inventory and trust-boundary design

Status: design/inventory only. This document does not apply migrations, connect a database, or change runtime behavior.

Branch lineage: `feat/postgres-tenant-membership-oidc` (PR #583 family).

## Scope and conclusion

The current PostgreSQL schema contains **35 tables** across migrations 1–19. Only the tables with explicit `tenant_id` and `subject_id` columns can receive a direct tenant-and-subject policy without first changing their data model. The current signed-assertion prototype from PR #595/#596 is not present in this branch lineage and, even there, it protects only `public.ecosystem_records`. Its SQL verifier currently exposes `current_tenant_id()` only: it checks that `sub` is non-empty but does not expose a verified subject claim to RLS. It therefore cannot enforce user isolation within a tenant as written. It is not a complete RLS implementation for this schema.

Do not connect the OIDC middleware to PostgreSQL tenant data until every table below has an explicit policy and the restricted-role integration suite proves it.

## Implementation status in the security implementation branch

Migration 20 is now authored to cover all 31 tenant-owned tables with forced tenant+subject RLS: the 21 direct tables, 2 assistant tables, 6 fiscal tables and 2 processing lease tables. It adds a database verifier exposing both signed tenant and subject claims, ownership triggers for assistant/fiscal/lease rows, and separate NOLOGIN privilege groups. The 3 identity/control-plane tables are restricted through role grants rather than tenant RLS; the 1 economic calendar table is shared read-only reference data with a separate insert-only ingester.

This is code awaiting PostgreSQL 16 CI proof, not a production security certification. The deployment must provision role groups as DBA, install the HMAC verification key out of band, use the new OIDC assertion boundary, and wrap every tenant data connection. The worker task scope helper exists, but existing background worker handlers are not automatically wrapped by it yet.

Legacy assistant and fiscal rows remain with NULL tenant/subject scope and are intentionally invisible to app/worker roles until a verified backfill. Existing unscoped leases require a controlled maintenance cleanup/expiry before worker resumption. No legacy owner is guessed or silently reassigned.

## A. Direct tenant + subject scope (21 tables)

These tables carry both `tenant_id` and `subject_id`. Their eventual RLS predicate must require **both** claims from a verified, short-lived assertion. A tenant-only policy is insufficient because users inside one tenant must not read one another's private connections, credentials, alerts, signals, research, or notifications.

| Table | Intended access |
|---|---|
| `controlador_tenant_state` | Tenant + subject CRUD |
| `controlador_tenant_notification_outbox` | Tenant + subject; worker access only through scoped claim/lease |
| `controlador_tenant_oauth_states` | Tenant + subject; tightly restricted callback/consume flow |
| `controlador_tenant_oauth_tokens` | Tenant + subject; credential ciphertext remains secret; least-privilege token worker |
| `controlador_tenant_mt5_relay_tokens` | Tenant + subject; relay authentication must resolve token hash to owner before scoped access |
| `controlador_tenant_tradingview_webhook_secrets` | Tenant + subject; webhook ingress needs a narrow resolver path |
| `controlador_tenant_tradingview_alert_events` | Tenant + subject append/read |
| `controlador_tenant_signal_evidence` | Tenant + subject append/read; immutable audit trigger retained |
| `controlador_tenant_signal_outcomes` | Tenant + subject append/read; immutable audit trigger retained |
| `controlador_tenant_connection_timeframe_watch` | Tenant + subject CRUD |
| `controlador_tenant_connection_timeframe_results` | Tenant + subject read/write |
| `controlador_tenant_connection_notification_outbox` | Tenant + subject; delivery worker must be explicitly scoped |
| `controlador_market_timeframe_watch_v2` | Tenant + subject CRUD |
| `controlador_market_timeframe_results_v2` | Tenant + subject read/write |
| `controlador_tenant_news_evidence` | Tenant + subject append/read; immutable evidence retained |
| `controlador_tenant_market_snapshots` | Tenant + subject append/read; immutable evidence retained |
| `controlador_tenant_strategy_experiment_locks` | Tenant + subject; lock operations must be scoped |
| `controlador_tenant_strategy_trials` | Tenant + subject append/read; immutable ledger retained |
| `controlador_tenant_strategy_robustness_assessments` | Tenant + subject append/read; immutable ledger retained |
| `controlador_tenant_operation_learning_locks` | Tenant + subject; lock operations must be scoped |
| `controlador_tenant_operation_learning` | Tenant + subject append/read; immutable journal retained |

The tenant/subject predicate must be enforced by PostgreSQL using both verified assertion claims. The current prototype needs a verified subject accessor (or a reviewed common verified-claims function) in addition to `current_tenant_id()`; checking only that `sub` exists is not enough. Do not trust caller-supplied SQL parameters or a freely mutable `app.tenant_id` setting. The application role must not own these tables, bypass RLS, alter policies, alter verifier keys, or execute arbitrary privileged functions.

## B. Shared coordination tables (2 tables)

| Table | Current shape | Required treatment |
|---|---|---|
| `controlador_tenant_connection_timeframe_processing_lease` | `lease_key`, `owner_token`, `expires_at`; no tenant/subject columns | Do not grant direct table access to the general app role. Prefer adding explicit tenant/subject ownership to lease rows and applying the same verified predicate. If a genuinely global lease remains necessary, expose only narrowly scoped SECURITY DEFINER operations with fixed search_path, strict key validation, fencing tokens, and no arbitrary SQL/table access. |
| `controlador_market_timeframe_processing_lease` | `lease_key`, `owner_token`, `expires_at`; no tenant/subject columns | Same restriction. Prove whether the key is globally shared or can be tenant-sharded before choosing its final schema. |

A worker is not a trusted superuser merely because it runs in the background. Each tenant-owned job must carry a verifiable tenant + subject identity; shared workers must not scan tenant rows using an unscoped connection.

## C. Global reference data (1 table)

| Table | Intended access |
|---|---|
| `controlador_economic_calendar_observations` | Global shared calendar evidence. Application role: read-only. Dedicated ingestion role: insert-only. Preserve append-only trigger. No tenant claim is required because the rows are intentionally shared, but write privileges must not be granted to normal application sessions. |

## D. Assistant conversations (2 tables)

| Table | Current shape | Required treatment |
|---|---|---|
| `controlador_assistant_conversations` | `owner TEXT`; currently stores a combined owner key rather than separate tenant/subject columns | Migrate to explicit `tenant_id` and `subject_id` (or a rigorously immutable composite owner key with a database-verifiable mapping). Do not treat a string assembled in Python as the database security boundary. |
| `controlador_assistant_messages` | `conversation_id` FK only | Protect through the parent conversation owner using a carefully designed RLS policy (e.g. a safe SECURITY DEFINER ownership predicate) or denormalize tenant/subject columns and enforce consistency with a composite FK. Test SELECT, INSERT, UPDATE, DELETE and FK/cascade behavior under the restricted role. |

Messages must never be exposed merely because the caller knows a conversation UUID.

## E. Fiscal reserve and queues (6 tables)

The fiscal schema uses `owner_id`, not `tenant_id`/`subject_id`. It cannot be covered by the direct tenant policy until an explicit owner mapping exists.

| Table | Intended treatment |
|---|---|
| `controlador_fiscal_reserve_settings` | Tenant + subject ownership mapping required |
| `controlador_fiscal_reserve_entries` | Tenant + subject ownership mapping required |
| `controlador_fiscal_reserve_pending_foreign` | Tenant + subject ownership mapping required |
| `controlador_fiscal_pending_reviews` | Derive and enforce same owner as parent pending item; retain immutable review history |
| `controlador_fiscal_reserve_pending_domestic` | Tenant + subject ownership mapping required |
| `controlador_fiscal_domestic_pending_reviews` | Derive and enforce same owner as parent pending item; retain immutable review history |

Do not assume `owner_id = subject_id` or infer ownership from a display name. Introduce a controlled mapping table/column and migrate only after proving the mapping is unambiguous. Until then, these tables remain unavailable to remote tenant sessions; local single-user behavior must remain separate.

## F. Identity/control-plane tables (3 tables)

These tables are deliberately outside ordinary tenant-data RLS because identity membership is checked before a signed tenant assertion can be issued.

| Table | Required access |
|---|---|
| `controlador_tenant_directory` | Identity resolver: narrow SELECT by exact issuer + tenant; operator provisioning role: controlled INSERT/UPDATE |
| `controlador_tenant_memberships` | Identity resolver: narrow SELECT by exact issuer + tenant + subject; operator/admin membership role: controlled writes |
| `controlador_tenant_membership_audit` | Append-only; membership administration path may INSERT; audit reader role may SELECT; no UPDATE/DELETE |

Use a separate identity lookup connection/role, not the general app-data role and not a table owner. Membership administration must not be reachable through public user request parameters. The audit table's existing immutability trigger remains required.

## G. Database roles and connection boundaries

Required roles (names are illustrative; final names must be collision-checked in the deployment):

1. **Schema/migration owner** — owns schema objects and runs reviewed migrations only. Not used by HTTP requests or background business handlers.
2. **Identity resolver** — read-only access to the minimum directory/membership columns needed to validate issuer + tenant + subject; no tenant-data access and no ability to mint assertions or modify membership.
3. **Membership administrator** — explicit operator-controlled membership provisioning/revocation and audit insertion; never exposed to normal application requests.
4. **Tenant data application** — non-login inheritance pattern or dedicated login as deployment requires; no superuser, no BYPASSRLS, no table ownership, no CREATE on protected schemas, no access to signing keys, and only the minimum DML grants on protected tenant tables. RLS is mandatory.
5. **Background worker** — separate identity from HTTP. It receives tenant/subject-scoped signed task assertions or uses narrow SECURITY DEFINER queue/lease functions; it must not receive broad cross-tenant SELECT.
6. **Global reference-data ingester** — INSERT-only on the economic calendar table; no tenant-data or identity-table privileges.
7. **Audit reader** — read-only access to designated audit records, separated from application writes.

Connection factories must be separate for schema migration, identity lookup, tenant data, and worker tasks. Tenant request/task context must be transaction-local, injected before every statement, and cleared on commit, rollback, connection return, and request/task completion. Reject autocommit for tenant-scoped work. Pool reuse and thread/task isolation must be tested.

## H. Required proof before enabling remote tenant storage

- Enumerate every table in the live schema and compare it with this inventory; fail the deployment if an unclassified table exists.
- Verify table owner, grants, role attributes, RLS enabled **and forced**, policies, SECURITY DEFINER owners/search_path, and function EXECUTE grants.
- Under the actual restricted application login, prove cross-tenant and cross-subject SELECT/INSERT/UPDATE/DELETE are denied on every tenant table.
- Prove no assertion, forged assertion, expired assertion, wrong issuer/audience, inactive signing key, revoked membership, and mismatched subject all fail closed.
- Prove legacy `set_config('app.tenant_id', ...)` spoofing cannot change visibility.
- Test parent/child assistant and fiscal ownership policies, FK/cascade behavior, and append-only triggers.
- Test identity role cannot read tenant data; data role cannot read identity directory or signing keys; app role cannot assume worker/admin/migration roles.
- Test worker task identity, lease ownership, fencing, retries, cancellation, and pool reuse.
- Run PostgreSQL 16 integration tests against the real restricted roles. Fakes/unit tests alone do not establish the trust boundary.

## Current blockers (explicit)

- Signed assertion code from PR #595/#596 is in a different branch lineage and is not yet integrated with this schema.
- Its SQL verifier currently returns only the tenant claim; a verified subject accessor is missing, so same-tenant cross-user isolation cannot yet be enforced.
- Its current policy prototype covers only `public.ecosystem_records`, not these 35 tables.
- Assistant and fiscal tables do not yet have the required tenant + subject ownership columns/mappings.
- The two lease tables have no tenant/subject columns and need a documented global-vs-tenant design.
- Identity lookup and membership administration need separate database roles and factories.
- No production database, real OIDC provider, live membership store, worker identity, or deployment grants have been validated.

**Decision:** keep remote PostgreSQL tenant access blocked until the above model is implemented and adversarially tested. This is an inventory and design checkpoint, not a security certification.
