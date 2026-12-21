# Hosting cost modes: free-first and paid-ready

Status: architecture decision draft for the authorized foundation branch.
Scope: prepare two operating profiles for the same Controlador-trade application. This document does not provision infrastructure, change Supabase, create Render services, run migrations, or authorize spending.

## Goals and non-negotiable rules

- Keep one application, one codebase, one data model, and the existing seven areas. Free and paid are deployment profiles, not separate products.
- Keep SIMULAÇÃO/read-only as the only permitted trading mode. Never weaken tenant isolation, RLS, OIDC verification, credential handling, or execution gates to fit a free tier.
- Never silently fall back from shared PostgreSQL to SQLite or local process storage in remote mode.
- Never treat a successful build, a free deployment, or a green health endpoint as proof of durable production, backup/restore, or 24/7 availability.
- No service creation, deployment, migration, secret entry, billing change, payment method, or paid upgrade is authorized by this plan.

## Profile A — free / evaluation mode (R$ 0 target)

Intended use: development, preview, limited personal evaluation, and low-risk SIMULAÇÃO. It is not a promise of production-grade availability.

### Provider allocation

- Supabase Free remains the only candidate shared PostgreSQL database for this profile. Keep the existing project; do not create a second project.
- Render Static Site may host a static frontend at no compute charge, subject to its bandwidth/build limits.
- Render Free Web Service may be used only for a backend preview if the application can tolerate cold starts, restarts, ephemeral filesystem, and the documented usage limits.
- Do not use Render Free Postgres as the system database: it expires after 30 days and has no backups.
- Do not design any required queue consumer, backup supervisor, cron task, or continuously running worker around a Render Free instance. Those service types are not available as free compute.
- Do not store durable user data, secrets, SQLite files, uploads, or authoritative state on a Render service filesystem.

### Required application behavior

- Expose a truthful deployment capability/status profile: FREE_LIMITED, PAID_READY, or NOT_ATTESTED; never label the free profile as production-ready or 24/7.
- In free mode, clearly surface cold-start/paused-service conditions and unavailable background capabilities. Fail closed for features that need a worker, durable storage, or verified backup/restore.
- Supabase Free may pause after insufficient database activity over a seven-day period. The app must handle database unavailability without corrupting data; do not use artificial traffic to evade platform limits.
- Free Supabase projects do not include automatic daily backups. Require an operator-run export/backup procedure and record its last verified result. A manual export is not equivalent to automated recovery assurance.
- Keep all remote-mode storage requirements and RLS checks enabled. If the current runtime cannot satisfy them on the free profile, keep remote startup blocked rather than bypassing the guard.

### Explicit limitations

- This profile cannot promise always-on API availability, continuous background processing, automated backup supervision, point-in-time recovery, or production recovery objectives.
- A free profile can be usable for a limited preview, but must not be described as a dependable trading control plane.
- If the current app requires the full remote runtime, the free profile remains NOT_ATTESTED until a compliant deployment and end-to-end tests prove otherwise.

## Profile B — paid / production-intended mode (future, not authorized now)

Intended use: continuous operation after the owner explicitly approves a budget and the exact deployment plan.

### Provider allocation

- Keep Supabase as the canonical PostgreSQL provider; use a paid project tier appropriate to measured database, backup, support, and availability requirements.
- Use paid Render services for the public/private API, continuously running background workers, scheduled jobs, and any required persistent compute. Select region only after measuring latency to the existing Supabase project in São Paulo and reviewing cost.
- Use separate least-privilege database identities/DSNs for application runtime, identity verification, migration execution, workers, and backup/restore operations.
- Keep secrets in provider-managed secret configuration; never put credentials in source control, browser storage, or frontend build variables.
- Define explicit monthly spend limits and usage alerts before creating any billable resource. No automatic upgrade or scale-up without owner approval.

### Production gates that remain mandatory

- Concrete runtime factory, OIDC issuer/audience/JWKS, trusted provider adapters, and all tenant-scoped stores must be present and verified.
- Database schema ownership, login-role membership, RLS, and grants must be reviewed before any migration. Runtime credentials must not own schemas or have migration privileges.
- A separate, authenticated, signed, target-bound and replay-resistant migration approval process is required. The existing boolean migration flag is not sufficient operator authorization.
- A real backup worker and independent supervisor must run; backup creation, immutable retention, restore into an isolated target, integrity checks, and tenant/RLS verification must be evidenced.
- The current schema-v4 durability contract requires offsite immutable object-version evidence, at least 31 days of COMPLIANCE retention, encryption evidence, isolated restore, distinct cluster identities, and signed/fresh evidence. Supabase managed backups plus Render disk snapshots have not been proven to satisfy that contract.
- Therefore, paying for Supabase and Render alone does not automatically open the production durability gate. Before production, the owner must either approve a reviewed alternative recovery-assurance contract with explicit RPO/RTO or revisit the storage-provider constraint. Do not weaken the existing gate implicitly.
- Complete end-to-end tests, device/PWA checks, operational monitoring, recovery drills, and a sustained PC-off test are required before claiming 24/7 operation.

## Shared implementation contract

- The same app build must run under both profiles; provider-specific behavior is selected by explicit deployment configuration, validated at startup.
- Configuration must be typed, allow-listed, and fail closed. Unknown or contradictory profile settings are startup errors.
- The UI must distinguish service reachability from actual data freshness and from trading execution authorization.
- The seven areas remain independently gated by their real dependencies. A green overall health check must not imply every area is operational.
- No secrets, account identifiers, tokens, or private connection strings may appear in logs, health payloads, frontend assets, or this document.
- Local development may use local adapters; remote profiles must never silently use local SQLite or single-user state.

## Current verified provider facts (recheck before provisioning)

- Existing Supabase project is on the Free plan in sa-east-1 (São Paulo). It currently has no Controlador application tables or project migration entries.
- Existing Render workspace is connected to GitHub but currently has no services and no Render Postgres instances.
- Supabase Free has a 500 MB database limit, may pause projects after seven days of low activity, and does not include automatic backups.
- Render Free supports static sites and limited web services, but free web services sleep after 15 minutes without inbound traffic and use ephemeral filesystems. Free Render Postgres expires after 30 days and has no backups. Background workers and cron jobs do not have free compute.
- These provider facts are limits to design around, not evidence that the application is deployed or production-ready.

## Approval boundaries

The following require a separate explicit approval at the time they are proposed: creating or changing resources, entering secrets, applying migrations, changing provider region, adding a payment method, accepting charges, upgrading plans, deploying production, changing retention/RPO/RTO, or enabling any real trading capability.

## Official references

- Supabase pricing and plan limits: https://supabase.com/pricing
- Supabase Free project pausing: https://supabase.com/docs/guides/platform/free-project-pausing
- Supabase backups: https://supabase.com/docs/guides/platform/backups
- Render free services and limitations: https://render.com/docs/free
- Render service types: https://render.com/docs/service-types
- Render pricing: https://render.com/pricing
