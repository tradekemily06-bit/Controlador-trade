# OIDC deployment and live acceptance

## Code contract

Remote access is fail-closed when `CONTROLADOR_REMOTE_ACCESS_REQUIRED=1`.
The WSGI middleware validates RS256/ES256 JWT signature, HTTPS issuer, HTTPS
JWKS endpoint, audience, expiry, issued-at and subject, then checks current
issuer+tenant+subject membership and current roles in PostgreSQL on each
request. Client-provided identity headers are ignored. Revocation and tenant
suspension must deny the next protected request. Local loopback single-user
mode is a separate path and must not be used as a remote fallback.

## Provider configuration

The deployment operator must provision an OIDC application/client and a
tenant membership directory in the selected identity provider. Configure:

- `CONTROLADOR_REMOTE_ACCESS_REQUIRED=1`
- `CONTROLADOR_OIDC_ISSUER=https://<issuer>`
- `CONTROLADOR_OIDC_AUDIENCE=<API audience>`
- `CONTROLADOR_OIDC_JWKS_URL=https://<issuer JWKS endpoint>`
- `CONTROLADOR_OIDC_TENANT_CLAIM=<signed tenant claim name>`

The issuer must issue signed access tokens with stable `sub`, tenant claim,
`iss`, `aud`, `iat`, and `exp`. Do not trust a tenant header or an
unsigned/custom browser field. Provision tenant memberships and role sets
through the PostgreSQL membership administration path. Keep the issuer,
audience, JWKS and membership database consistent across all app instances.

## Live acceptance matrix

Use two real tenants and at least two users; use test accounts only. Record
request IDs and redacted token claims, never bearer tokens.

1. Valid viewer token: read/analysis succeeds; preference write, subscription
   management and provider connection changes are denied.
2. Valid member token: personal preferences, decision outcome and personal
   conversation actions succeed; operator-only actions are denied.
3. Valid operator token: monitor subscription and provider connection actions
   succeed; admin-only actions remain denied.
4. Valid admin token: permitted administrative API actions succeed.
5. Missing token, expired token, wrong issuer, wrong audience, unsupported
   algorithm, unknown key, malformed signature, missing tenant claim and
   unknown membership all return 401.
6. Tenant A token cannot read or mutate tenant B resources, even with the same
   subject string. Identity headers supplied by the client cannot change the
   resolved identity.
7. Revoke the membership and repeat the exact same request with the same
   still-unexpired token: it must return 401. Suspend the tenant and repeat.
8. Rotate the signing key through the provider's supported overlap procedure;
   new key tokens must work and retired-key behavior must match the provider's
   rotation policy.
9. Restart every application instance and repeat the cross-tenant and
   revocation tests. Confirm no local-user fallback is possible for remote
   traffic.

Attach the provider tenant/client configuration export, JWKS metadata (not
private keys), membership/role audit events, redacted request/response
evidence, deployment commit and timestamps to the acceptance record.

## Release gate

Unit and live-PostgreSQL tests do not prove a real issuer integration. Do not
claim OIDC production-ready until the above matrix passes against the deployed
issuer, over HTTPS, through the deployed reverse proxy and every app instance.
