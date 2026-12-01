# OIDC identity provider adapter

## What is implemented

`OIDCIdentityProvider` implements the existing `saas.identity.IdentityProvider` contract. It verifies signed JWT access tokens using an explicitly configured HTTPS issuer, audience, JWKS URI, and an allowlist of asymmetric algorithms. PyJWT's JWKS client caches the key set for five minutes and resolves keys by token key ID, allowing normal key rotation.

The verifier requires `iss`, `aud`, `exp`, `iat`, `sub`, and `jti`. It then requires an active membership resolver and a token revocation checker before returning a `TrustedIdentity`. The membership resolver must verify that the subject belongs to the tenant and has the asserted role; it must not simply echo token-supplied values.

## Deployment integration still required

- Select the actual identity provider and obtain its issuer, API audience, and JWKS URI from its official configuration.
- Connect `token_provider` to the server-side bearer-token/session boundary; never accept tenant IDs or roles from browser-supplied headers.
- Connect `membership_resolver` to authoritative tenant membership/role data.
- Connect `revocation_checker` to the provider's revocation/introspection facility or a durable denylist keyed by issuer and `jti`.
- Keep issuer, audience, and JWKS URI in reviewed deployment configuration; keep client secrets and signing credentials in a secret manager.
- Enforce HTTPS at the public edge and ensure trusted proxy headers cannot be spoofed.

The adapter does not implement login, refresh-token storage, logout, user provisioning, MFA, tenant discovery, or a provider-specific revocation service. A signed JWT without membership and revocation checks is not considered sufficient for production identity.

## Validation

Unit tests inject fake JWT/JWKS components. They verify required claims, algorithm allowlisting, membership checks, revocation checks, and fail-closed behavior. They do not prove a live provider's discovery metadata, key rotation, revocation latency, TLS/proxy configuration, browser sessions, or production membership database.

Until a real provider and its callbacks are deployed and integration-tested, the system status must remain `trusted_identity_provider: NOT_CONFIGURED`. Production operations remain fail-closed and REAL remains disabled.
