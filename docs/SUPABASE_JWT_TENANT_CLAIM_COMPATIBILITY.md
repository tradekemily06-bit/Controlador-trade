# Supabase JWT and tenant-claim compatibility gate

Status: BLOCKED pending project-level Auth configuration and a non-secret claims inspection.
Scope: documentation and isolated frontend adapter only. No database, Auth configuration, secrets, deployment, or production behavior changed.

## Evidence inspected

- The Lovable repository's `supabase/config.toml` identifies project ID `aumfsqcjfcssyfokatre`. The live project could not be inspected through the connected Supabase account.
- The Lovable client uses `@supabase/supabase-js`, `persistSession: true`, `autoRefreshToken: true`, and its existing `brokeredPreviewStorage()` adapter.
- Supabase's current Auth documentation shows the standard access-token claims include:
  - `iss = https://<project-ref>.supabase.co/auth/v1`;
  - `aud = authenticated`;
  - `role = authenticated`;
  - `sub`, `iat`, and `exp`;
  - `app_metadata` is present, but the example does not include a `tenant_id` by default.
- Supabase documents asymmetric signing (ES256/RS256) and a public JWKS endpoint for third-party token verification. The backend currently accepts only ES256/RS256 and verifies through JWKS.
- Supabase documents that `supabase-js` auto-refreshes the session when `autoRefreshToken` is enabled. A second refresh-token manager in the frontend is unnecessary and risks competing with the existing session authority.
- The Lovable adapter `src/lib/controlador-supabase-token.ts` obtains only the current access token through the existing `supabase.auth.getSession()`; it does not persist, refresh, or expose a refresh token. `src/lib/controlador-supabase-api.ts` now provides an opt-in factory that injects this provider into the HTTP client. The factory remains unreferenced by React routes and triggers no request until a caller invokes an API method. Unit tests cover the token adapter and factory, but have not been run in CI.

## Critical compatibility findings

1. **Audience default mismatch risk:** the backend accepts a configured audience. Supabase's documented standard access-token audience is `authenticated`. The backend deployment must set `CONTROLADOR_OIDC_AUDIENCE=authenticated` unless project-level evidence demonstrates a deliberately customized access-token audience. Do not use the earlier proposed custom value `controlador-postgres-rls` without configuring Supabase to issue that audience.
2. **Issuer:** expected issuer should match the exact project issuer, normally `https://aumfsqcjfcssyfokatre.supabase.co/auth/v1` if that is confirmed as the deployed project's Auth issuer. Do not configure it based only on a repository file.
3. **Signing keys:** confirm the project uses ES256 or RS256 and that its JWKS endpoint publishes the matching public key. If the project still signs access tokens with HS256, the current backend verifier will reject them. Do not copy the JWT secret into the frontend or GitHub.
4. **Tenant claim:** a standard Supabase token does not automatically prove a tenant assignment. A trusted server-side mechanism (for example, a Custom Access Token Hook backed by admin-controlled `app_metadata`) must add `app_metadata.tenant_id`. Never authorize using user-editable `user_metadata`.
5. **Session ownership:** retain the existing Supabase login, signup, Google OAuth, persistence, and auto-refresh. The new adapter is only a token bridge. Do not activate the parallel `controlador-session.ts` login/refresh manager.

## Compatibility matrix

| Requirement | Evidence | Result |
|---|---|---|
| Project identity | Repository config says `aumfsqcjfcssyfokatre`; connected Supabase account does not expose it | Unverified live |
| Issuer | Standard issuer format documented; exact live issuer not inspected | Unverified live |
| Audience | Supabase standard access token documents `authenticated`; backend env must match | Known default; deployment value unverified |
| JWKS/signing algorithm | Supabase documents ES256/RS256 + JWKS; live project signing config not inspected | Unverified live |
| Authenticated role | Standard access token includes `role=authenticated` | Documented default; live token unverified |
| Tenant claim | Not supplied by default in documented example; requires trusted server-side provisioning | Missing proof / blocker |
| Existing frontend session | Existing Supabase persistence and auto-refresh; opt-in API factory injects the current access token provider | Isolated factory prepared; not connected to React screens |
| CI | No workflow run returned for the latest frontend factory/test commit or backend verifier-test commit | Not run / no pass claimed |

## Required proof before API activation

1. Confirm the deployed Lovable app uses project `aumfsqcjfcssyfokatre`.
2. Inspect Auth issuer, signing algorithm, and JWKS using the project dashboard or official project metadata.
3. Inspect only non-secret claims from a short-lived test user's access token locally: `iss`, `aud`, `role`, `sub` presence, `exp`, `iat`, and `app_metadata.tenant_id`. Never paste or commit any token, refresh token, or signing key.
4. Configure trusted tenant assignment using a server/admin-managed source; prove a user cannot set or change their own tenant.
5. Set backend issuer/audience/JWKS environment variables to match the proven project configuration. Prefer `authenticated` for audience when using the standard Supabase access token.
6. Run verifier tests with synthetic signed tokens and negative cases for wrong issuer, audience, role, missing tenant, expiry, and disallowed algorithm. Tests now explicitly reject `user_metadata.tenant_id` as a tenant source and reject HS256, but execution is still pending.
7. Run frontend tests and build. The isolated API factory and tests are now committed, but are not connected to React routes. Only after CI and live JWT compatibility proof should the API client be wired into read-only screens, using the existing Supabase access-token adapter.

## Explicit non-actions

- No change to Supabase project settings or database.
- No migrations or grants changed.
- No service-role key or secret requested, read, or stored.
- No frontend login replacement or production API wiring activated.
- No Render service or database created.
- No deploy, merge, or publish performed.

## Blocking infrastructure status

The connected Render workspace reports no services and no Postgres instances. The connected Supabase account lists only the separate `controlador-trade` project, which currently has no public tables or migrations; it does not expose the Lovable project. Therefore no live Auth settings or database state for the Lovable project could be verified. This remains a preparation branch, not a production integration, and no new CI pass is claimed.

## Official references

- https://supabase.com/docs/guides/auth/jwts
- https://supabase.com/docs/guides/auth/signing-keys
- https://supabase.com/docs/guides/auth/sessions
- https://supabase.com/docs/guides/auth/auth-hooks/custom-access-token-hook
