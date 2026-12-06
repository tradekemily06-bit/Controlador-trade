# Remote OIDC identity and secret-manager integration

## Canonical remote identity path

Foreground remote WSGI requests use `create_application()` and the existing
`OIDCPostgresTenantBoundary`. That boundary performs, in one path:

1. JWT signature verification against the configured HTTPS JWKS endpoint.
2. Fixed algorithm allowlist (`RS256`, `ES256`) and required temporal, issuer,
   audience and subject claims.
3. Active tenant-membership lookup using the dedicated identity resolver.
4. Short-lived signed PostgreSQL tenant assertion issuance.
5. Transaction-local tenant assertion scoping for eager and streaming WSGI work.

The one narrow exception is `POST /api/push/receipts/ack`: the service worker
does not possess the user's foreground Bearer token. This route is allowed
through the OIDC wrapper only for that exact method and path; the push WSGI
handler then requires HTTPS transport (direct TLS or a TLS proxy whose peer IP
matches `CONTROLADOR_TRUSTED_PROXY_CIDRS` while
`CONTROLADOR_TRUST_PROXY_TLS=1`), the exact configured HTTPS Origin, JSON
content type and a short-lived receipt capability whose owner is resolved by
the receipt service. A forwarded-proto header from an unlisted peer is rejected.
Subscription listing/creation/revocation and every other application route
remain behind OIDC and active-membership checks.

Do not wrap this application in a second OIDC verifier. The previous outer
identity middleware duplicated signature verification and did not add membership
or PostgreSQL assertion guarantees. The canonical boundary already performs all
three trust steps.

## PostgreSQL assertion signing secret

The runtime no longer accepts `CONTROLADOR_POSTGRES_RLS_SECRET_HEX` or a
standalone key ID as the source of signing material. Environment variables are
configuration, not a secret manager.

A deployment-specific runtime factory must inject
`postgres_assertion_signer_factory` into `StandaloneRuntime`. The callable
returns an object implementing:

- `issue(tenant_id=..., subject_id=...)`;
- `issuer`, exactly equal to `CONTROLADOR_OIDC_ISSUER`;
- `audience`, exactly `controlador-postgres-rls`.

The signer factory is provider-neutral. It can use the chosen secret manager,
KMS/HSM-backed signing service, or a managed secret resolver. It must not log,
write, or return secret material to requests. A rotating signer implementation
may resolve the currently active key on each `issue` call and honor the
PostgreSQL key registry's overlap window for old assertions.

If the runtime factory or signer contract is absent, remote application startup
fails closed. Local single-user SIMULAÇÃO does not require this integration.

## Provider selection and external proof

This repository deliberately does not select a vendor or provision credentials.
The deployment owner must choose and configure the identity provider and secret
manager, then run tests with real discovery metadata, JWKS rotation, signed
access tokens, expiry, wrong issuer/audience, revoked membership and PostgreSQL
restricted roles. Unit tests with fake signers do not constitute external IdP
proof.

## Safety boundary

This integration authenticates identity and scopes PostgreSQL access only. It
does not enable trading execution, REAL mode, order placement or money movement.
