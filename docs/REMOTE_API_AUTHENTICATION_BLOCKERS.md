# Remote API authentication review — blocking findings (2026-12-23)

## Latest CI evidence — 2026-12-24

The feature branch CI completed successfully on commit `c99695b0c6910a363a6aa84957ad85492f6f8a18`:
- P1.9 robustness tests: 17 passed.
- Full repository suite: 1,487 passed, plus 8 subtests.
- Dependency audit: no known vulnerabilities found.
- Python compileall: passed.
- Production container build and health smoke test: passed.
- Windows PowerShell deployment-script parsing: passed.
- Required commit status contexts `CI` and `test`: success.

This verifies the code and container build in GitHub Actions only. It does not verify the live Supabase migration, two-tenant RLS behavior, OIDC claims on real accounts, Render hosting, persistent remote operation, or a 7-day PC-off test.

## Implementation status update

The feature branch contains a cryptographic Supabase/OIDC verifier in `security/oidc_auth.py`. It validates a Bearer token's signature, issuer, audience, expiry, issued-at time, subject, algorithm (ES256 or RS256), Supabase user role (`authenticated`), and server-managed `app_metadata.tenant_id` claim. Issuer and JWKS endpoints must use HTTPS.

A first request-scoped tenant decision API is now wired in `app.py`:
- `GET /api/tenant/decisions` — lists only the authenticated tenant's decision history.
- `POST /api/tenant/analyze` — applies the existing senior-context, signal, operational-risk, and senior-analysis gates, then persists through the JWT-bound Supabase adapter. Because no server-side market-data provider is yet bound to this request path, client-supplied candles, score, and confirmation are treated as unverified; the signal engine is forced to WAIT/non-actionable until a trusted provider is integrated. Invalid or non-finite scores in the safe fallback path are normalized to `0`, preventing invalid JSON numeric values from reaching Postgres.
- `POST /api/tenant/outcome` — records a manual learning outcome only for a decision in the authenticated tenant.

A same-origin Supabase Auth proxy and restricted remote UI have also been added:
- `GET /api/auth/status` reports only non-secret readiness flags.
- `POST /api/auth/login`, `/api/auth/refresh`, and `/api/auth/logout` proxy to the configured HTTPS Supabase Auth service, but issue/refresh/revoke sessions only when remote access, Supabase, OIDC, and the explicit tenant-storage readiness switch are all enabled. Login attempts have a separate five-attempt-per-client-and-account-per-five-minute throttle (the account identifier is hashed in memory); provider error bodies are never relayed.
- The browser holds access and refresh tokens in JavaScript memory only, never localStorage or sessionStorage. A page reload requires a new login. The remote UI calls only tenant-scoped decision routes and hides legacy runtime/REAL/broker controls.
- `CONTROLADOR_TENANT_STORAGE_READY=true` is an additional fail-closed switch. It must remain unset until the migration, tenant claim, and RLS behavior have been reviewed and verified.

These are the only remote private routes allowed by the new tenant gate. Existing legacy routes (including `/api/preferences`, `/api/memory`, `/api/runtime/*`, and all broker/runtime mutation routes) remain blocked remotely. Tenant service instances and user JWT-bound stores are created per request, not cached globally. The adapter uses the user's access token and Supabase anon/public key so Postgres RLS remains in force; it does not use `service_role`.

**Not yet production-ready:** the SQL migration creating `public.decision_records` is prepared but not applied; the required server-managed tenant claim and Supabase/JWT environment settings have not been configured; the real Supabase end-to-end path has not been run; deployment settings have not been changed. CI on the feature branch passed as recorded above. If the table or configuration is missing, the new API must fail closed with service unavailable. Do not enable public exposure yet.

Required settings, only after explicit review and authorization:
- `CONTROLADOR_REMOTE_ACCESS_REQUIRED=true`
- `CONTROLADOR_TENANT_STORAGE_READY=true` (only after the migration, RLS policies, and tenant claim have been verified)
- `CONTROLADOR_OIDC_ISSUER=https://<project-ref>.supabase.co/auth/v1`
- `CONTROLADOR_OIDC_AUDIENCE=authenticated`
- `CONTROLADOR_OIDC_JWKS_URL=https://<project-ref>.supabase.co/auth/v1/.well-known/jwks.json`
- `SUPABASE_URL=https://<project-ref>.supabase.co`
- `SUPABASE_ANON_KEY=<public-anon-key>`

The verifier dependency is `PyJWT[crypto]`. Do not configure a caller-controlled identity header. Do not put a Supabase `service_role` key in this user-JWT data path. Local bypasses remain restricted to loopback and an allowlisted local Host; local mutation additionally requires `CONTROLADOR_LOCAL_MUTATIONS_ALLOWED=true`.


## Current security boundary

- The tenant API is the only remote private API exception and requires a verified Bearer JWT with a server-managed tenant claim.
- Every tenant service and Supabase store is created inside the request; the access token is not cached globally.
- The Supabase adapter uses the user's JWT and public anon key. RLS is expected to enforce the same tenant claim at the database.
- All legacy private routes remain denied remotely. This includes preferences, notifications, memory, status, market/runtime, replay, learning, and broker operation routes.
- Public endpoints are limited to liveness, a non-secret auth readiness status, and narrowly scoped login/refresh/logout proxy routes. Password login has a separate five-attempt per-client-and-account throttle over five minutes; the account identifier is hashed in memory; the proxy forwards credentials only to the configured HTTPS Supabase Auth endpoint and does not log them.
- The hosted UI now has a same-origin Supabase login flow. Access and refresh tokens stay in JavaScript memory only (not localStorage or sessionStorage); reloading the page requires signing in again. The browser attaches the access token only to the tenant decision routes.
- When remote mode is active, the UI hides legacy runtime, broker, REAL, replay, preferences, and other unsupported modules. The remote view exposes only private decision history, safe non-actionable analysis, and manual study outcomes.
- The decision record is analysis/learning history only; it never authorizes or submits a broker order.

## Remaining gates before enabling or exposing the hosted API

1. Review and explicitly approve applying the prepared migration to the canonical Lovable-managed Supabase database. It has not been applied.
2. Establish and verify the server-managed `app_metadata.tenant_id` claim for the intended user accounts. User-editable metadata and request payloads must never define tenant identity.
3. Configure the OIDC issuer, audience, JWKS URL, Supabase URL, and anon/public key only after the database and claim setup are approved. Never use `service_role` in the user-JWT adapter.
4. Add real integration coverage using a Supabase-issued JWT and two tenants, proving that cross-tenant read, update, and outcome attempts are rejected by RLS.
5. The complete repository test suite and CI passed on the recorded feature-branch commit. Repeat CI after subsequent code changes and before any merge or release.
6. Source-level tests for the auth proxy, UI route contract, rate limiting, tenant readiness, and strict CSP passed in CI. Browser login, token refresh, logout, and CSP still require verification in a real hosted HTTPS environment.
7. Only after those checks, separately review deployment and a safe remote smoke test. No Render service has been created and no deployment has been performed.

## Explicitly not done

No Supabase migration was applied, no tenant claim was changed, no environment secret was configured, no Render resource was created, no deployment or publication occurred, and no PR or merge was made. The container now defaults to `0.0.0.0` when `PORT` is present (as in a hosted container) and retains loopback binding for local runs; this is code preparation only, not a Render deployment. No broker connection, order, or external DEMO position was touched. REAL execution remains disabled.

## References

- Supabase JWT verification: https://supabase.com/docs/guides/auth/jwts
- Supabase Row Level Security: https://supabase.com/docs/guides/database/postgres/row-level-security
- Supabase API keys: https://supabase.com/docs/guides/api/api-keys
- OWASP API Security Top 10: https://owasp.org/API-Security/editions/2023/en/0x11-t10/
