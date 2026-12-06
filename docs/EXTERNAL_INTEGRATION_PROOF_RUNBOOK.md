# External integration proof runbook

This runbook closes the operational hand-off for the existing backup, OIDC,
secret-manager, push-receipt and worker-supervision components. It deliberately
reuses the current adapters and services. It does not create a second backup
pipeline, identity layer, notification queue or persistence store.

No provider is selected here. No cloud resource, credential, production
migration, deployment or paid service is provisioned by this repository change.

## Evidence rules

A component is **implemented** when its code and automated tests are present.
It is **integration-validated** only after its real provider/device boundary is
exercised. It is **production-ready** only after the evidence below is reviewed
and retained by the deployment owner.

Never promote a status because a fake client, mock token, local thread or unit
test passed. Evidence must be timestamped, attributable to the target
environment, reproducible, and redacted. Never attach passwords, bearer
tokens, private keys, full connection strings, push subscription secrets,
AWS session credentials or raw authorization headers.

For every drill, record:
- change commit and application build identifier;
- environment identifier (not a secret);
- operator/service identity and approval reference;
- UTC start/end timestamps and outcome;
- correlation/run ID linking logs and artifacts;
- exact failure/abort reason, if any;
- immutable evidence artifact references and SHA-256 digests.

## 1. PostgreSQL backup, immutable S3 storage and isolated restore

Reuse:
- `run_postgres_backup_restore_drill`;
- `SubprocessPostgreSQLDumpAdapter`;
- `S3ObjectLockKMSAdapter`;
- `S3IsolatedPostgreSQLRestoreAdapter`;
- `AWSKMSManifestSigner` and the existing Ed25519 attestation verifier.

Before the drill, an authorized operator must confirm:
- source PostgreSQL uses verified TLS and a restricted backup login;
- restore PostgreSQL is a separate host and database, with a restricted restore
  login and verified TLS;
- S3 versioning and Object Lock are enabled, with the required retention policy;
- the S3 bucket region differs from the source database region;
- the SSE-KMS symmetric key is in the bucket region;
- the separate Ed25519 KMS signing key and its public verification key are
  available; IAM permissions are least-privilege and audited;
- application-specific integrity and schema-version callbacks are reviewed.

Execution/evidence sequence:
1. Capture source identity, PostgreSQL version and schema version without
   exposing credentials.
2. Run the existing coordinator; do not call individual adapters in a way
   that bypasses the coordinator's isolation and attestation checks.
3. Confirm `pg_dump` completed using custom format and verified TLS.
4. Confirm S3 returned a non-null version ID; read back that exact version,
   verify the object checksum, SSE-KMS key, COMPLIANCE retention and retention
   date.
5. Restore that exact object version to the isolated target; verify checksum
   before `pg_restore`, successful database connection, application integrity
   callback and schema version.
6. Verify the generated manifest signature using the separately trusted
   Ed25519 public key. Retain the manifest and its digest as the drill evidence.
7. Independently verify the object version and retention through the AWS
   control plane/read-only audit path.

Abort if the source and restore target are not distinct, TLS is not verified,
bucket region cannot be established, version ID is null, lock mode is not
COMPLIANCE, key/region is inconsistent, checksum differs, restore integrity
fails, schema version is absent, or signature verification fails.

Do not set a durable-backup/production-durability status from adapter unit
tests or from upload success alone. The signed manifest must originate from the
successful real dump, exact-version read-back and isolated restore.

## 2. Real OIDC identity provider and tenant membership

Reuse the existing `OIDCPostgresTenantBoundary`, PostgreSQL membership
resolver and PostgreSQL assertion signer factory.

Before the drill, the deployment owner must supply the approved issuer,
audience, HTTPS JWKS endpoint, tenant-claim mapping, restricted PostgreSQL
identity login and a test tenant/subject pair. Do not place access tokens in
logs or evidence artifacts.

Required cases:
- valid signed token for an active tenant/subject is accepted;
- wrong issuer, audience, algorithm, signature, missing claims, expired token,
  not-yet-valid token and malformed tenant/subject are denied;
- a valid token for a revoked or inactive membership is denied;
- a token for tenant A cannot access tenant B;
- a newly rotated JWKS signing key is accepted after provider publication and
  cache refresh; a retired/revoked key is rejected according to provider
  rotation policy;
- restricted PostgreSQL login cannot assume owner/internal roles or bypass RLS;
- assertion expiry, issuer and audience are checked by PostgreSQL and
  request-local assertion context is cleared after each request.

Retain sanitized issuer/audience configuration identifiers, key IDs (never
private keys), test case outcomes, membership audit references, PostgreSQL
role/permission evidence and timestamps. Do not retain the raw JWT.

Abort remote enablement if discovery/JWKS cannot be fetched over HTTPS,
signature/claims cannot be validated, membership lookup is unavailable,
revocation is not enforced, or restricted-role/RLS tests fail.

## 3. Secret manager and assertion-key rotation

Reuse the host-injected `postgres_assertion_signer_factory`; do not add a
second secret path or restore environment-variable secret material.

Before the drill, the deployment owner must connect the factory to the
approved secret manager/KMS/HSM with a least-privilege service identity. The
signer must expose only the `issue(tenant_id, subject_id)` operation plus the
configured issuer and PostgreSQL audience. Secret bytes must never be returned
to application requests or written to logs.

Required cases:
- service starts with the active key and fails closed if the provider is
  unavailable;
- a newly issued assertion verifies with the active PostgreSQL key registry;
- rotation publishes a new key while the old key remains valid only for the
  defined assertion overlap/expiry window;
- after overlap and maximum assertion lifetime, the retired key is rejected;
- unauthorized secret reads fail and are visible in provider audit logs;
- service restart/recovery does not revert to an old key or an environment
  fallback.

Retain key version identifiers, rotation timestamps, sanitized audit-event
references, verification outcomes and overlap policy. Never retain secret
material or export private keys.

Abort remote enablement if the factory falls back to static environment
secrets, key rotation is not observed, old assertions remain valid beyond the
approved window, or provider access cannot be audited.

## 4. Real browser/device push and durable ACK

Reuse the existing tenant outbox, owner-bound worker, encrypted subscription
registry, Web Push sink, service worker, receipt service and receipt-maintenance
worker. Do not create a second queue.

Before the drill:
- deploy the HTTP process and independently supervised delivery worker;
- use the same durable PostgreSQL outbox and tenant-scoped owner contexts;
- configure the real HTTPS frontend origin, VAPID public/private key handling,
  encrypted subscription storage and secret resolver; if TLS terminates at a
  proxy, set `CONTROLADOR_TRUST_PROXY_TLS=1` and restrict
  `CONTROLADOR_TRUSTED_PROXY_CIDRS` to the actual proxy peer networks;
- verify the receipt backend is durable and the receipt signing/encryption key
  is available;
- confirm the browser has granted notification permission.

Required end-to-end evidence:
1. Register a real browser/device subscription under a verified tenant and
   subject; confirm it is stored encrypted and owner-scoped.
2. Publish one uniquely correlated test event to the existing tenant outbox.
3. Confirm the supervised worker claims the event using the bound owner context
   and sends it through the configured Web Push provider.
4. Confirm the service worker receives the push and sends
   `POST /api/push/receipts/ack` over HTTPS with the exact configured Origin
   and short-lived receipt capability.
5. Query the durable receipt backend using an authorized owner-scoped read and
   confirm the receipt is linked to the expected tenant, subject, device and
   event correlation ID.
6. Confirm duplicate ACK is idempotent, expired/revoked capability is denied,
   and a revoked subscription is no longer deliverable.
7. Confirm provider acceptance, service-worker processing and human-visible
   notification are reported as distinct states. An ACK is not proof that a
   person read the notification.

Retain sanitized provider request IDs, event correlation ID, device pseudonym,
receipt ID, owner scope, timestamps and durable query evidence. Never retain
endpoint auth secrets, p256dh/auth keys, VAPID private key or receipt token.

Abort if delivery is only local/in-process, no real device receives the push,
the ACK can be sent without HTTPS/exact Origin/capability, the receipt is not
durably queryable, or tenant/subject ownership does not match.

## 5. Independent worker and host-supervisor recovery

Reuse the existing foreground worker entrypoints and PostgreSQL lease/retry
behavior. The HTTP process and delivery process must share the same durable
outbox. Remote mode must not silently fall back to SQLite or an in-process
worker.

In a controlled staging environment:
- verify the process manager starts the worker and monitors its health;
- terminate the worker abruptly while it owns a leased event;
- verify the supervisor restarts it;
- verify the expired lease becomes claimable and a new lease token is issued;
- verify the old worker cannot ACK using the stale lease token;
- verify the restarted worker completes delivery or follows the configured
  retry/dead-letter policy;
- verify shutdown is graceful during a normal deployment stop.

Retain supervisor unit/deployment revision, restart event IDs, sanitized worker
logs, lease transition evidence and event correlation IDs. A PostgreSQL
lease-recovery test alone is not proof that the production supervisor is
configured correctly.

## Final release gate

The deployment owner reviews all five evidence packages. Any missing, stale,
unverifiable or failed package keeps the corresponding capability disabled.
The application must remain in SIMULAÇÃO with REAL execution disabled until
separate release authorization and the independent trading safety review.

This runbook does not authorize resource creation, paid infrastructure,
production migrations, deployment, merge, broker orders or money movement.
