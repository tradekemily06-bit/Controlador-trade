# Remote API authentication review — blocking findings (2026-12-23)

## Implementation status update

The feature branch now contains a first cryptographic Supabase/OIDC verifier in `security/oidc_auth.py`. It validates a Bearer token's signature, issuer, audience, expiry, issued-at time, subject, algorithm (ES256 or RS256), Supabase user role (`authenticated`), and server-managed `app_metadata.tenant_id` claim. Issuer and JWKS endpoints must use HTTPS. The verified subject and tenant are attached to the WSGI request environment as `controlador.verified_identity`. **Important: the application deliberately continues to deny all remote private reads and writes after successful token verification**, because tenant-scoped data access is not yet wired. This prevents a valid login from exposing data across tenants.

Expected settings after tenant isolation and end-to-end validation are complete (do not configure to enable access yet):
- `CONTROLADOR_REMOTE_ACCESS_REQUIRED=true`
- `CONTROLADOR_OIDC_ISSUER=https://<project-ref>.supabase.co/auth/v1`
- `CONTROLADOR_OIDC_AUDIENCE=authenticated`
- `CONTROLADOR_OIDC_JWKS_URL=https://<project-ref>.supabase.co/auth/v1/.well-known/jwks.json`

The verifier dependency is `PyJWT[crypto]`. Do not configure a caller-controlled identity header. Local bypasses require both loopback address and an allowlisted local Host; local mutation additionally requires `CONTROLADOR_LOCAL_MUTATIONS_ALLOWED=true`.

**Not yet production-ready:** the verified tenant identity is not yet wired into the data repositories; tenant-scoped Supabase persistence, end-to-end tests against a real Supabase-issued token, CI confirmation, and deployment configuration are still outstanding. No deployment settings or secrets have been changed.


## Scope

Read-only review of `app.py` on `feat/supabase-tenant-decision-storage-contract`. No endpoint was invoked and no production data was accessed.

## Finding 1 — configured identity header is not authentication

`_authorize_remote_mutation()` reads the environment variable `CONTROLADOR_TRUSTED_IDENTITY_HEADER`, then checks only whether the corresponding request header is non-empty. It does not validate a JWT signature, issuer, audience, expiry, subject, JWKS, or a trusted tenant claim.

If an operator configures this header name and exposes the service remotely, a caller may be able to supply an arbitrary value and pass this gate. A header name is not a cryptographic identity boundary.

## Finding 2 — GET API routes do not call a remote-read authorization gate

The request dispatcher handles GET routes such as `/api/preferences`, `/api/notifications`, `/api/status`, and `/api/runtime/real/status` without a verified remote-read identity check in the inspected code. The only visible early remote authorization block applies to POST requests (except the separate update route).

This must be reviewed before exposing the Python service publicly. Some responses may disclose user-specific configuration or operational state.

## Required remediation before remote exposure

1. Add a real OIDC/JWT verifier using configured issuer, audience, JWKS, signature algorithm allowlist, expiry/not-before, subject, and trusted tenant claim.
2. Reject all remote reads and writes by default unless that verifier succeeds; allow only the explicitly public liveness probe.
3. Never treat an arbitrary proxy header as verified identity unless the proxy is itself a documented, authenticated trust boundary and strips caller-supplied copies.
4. Add negative tests for forged headers, missing/expired/wrong-issuer/wrong-audience tokens, missing tenant claims, cross-tenant reads/writes, and public route exposure.
5. Verify that credential and webhook-secret tables remain server-only.
6. Only then wire the verified tenant identity into the production storage adapter.

## Safety boundary

Do not set `CONTROLADOR_TRUSTED_IDENTITY_HEADER` as a workaround. Do not expose the service publicly until remediation is implemented and tested. No code was changed in this review; no database migration, secret change, deployment, broker operation, or real execution was performed.

## References

- Supabase JWT verification guidance: https://supabase.com/docs/guides/auth/jwts
- Supabase RLS guidance: https://supabase.com/docs/guides/database/postgres/row-level-security
- OWASP API Security Top 10: https://owasp.org/API-Security/editions/2023/en/0x11-t10/
