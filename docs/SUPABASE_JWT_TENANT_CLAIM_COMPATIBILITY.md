# Supabase JWT and tenant-claim compatibility gate

Status: BLOCKED pending evidence from the actual Lovable-managed Supabase project.
Scope: documentation only. No database, auth configuration, secrets, deployment, or production behavior changed.

## Evidence inspected

- The Lovable repository's `supabase/config.toml` identifies project ID `aumfsqcjfcssyfokatre`.
- The current Lovable Supabase client uses `@supabase/supabase-js` with `persistSession: true` and `autoRefreshToken: true`, and keeps its existing `brokeredPreviewStorage()` adapter.
- The Controlador backend verifier in `security/oidc_auth.py` requires:
  - configured HTTPS `CONTROLADOR_OIDC_ISSUER` and `CONTROLADOR_OIDC_JWKS_URL`;
  - configured `CONTROLADOR_OIDC_AUDIENCE`;
  - JWT signature algorithm ES256 or RS256 and successful JWKS signature verification;
  - valid issuer and audience, plus required `exp`, `iat`, and `sub`;
  - `role = authenticated`;
  - non-empty server-managed `app_metadata.tenant_id`.

## Compatibility matrix

| Requirement | Current evidence | Result |
|---|---|---|
| Correct Supabase project | Project ID is present in repository config | Identified; runtime project linkage still needs confirmation |
| Issuer exact match | Backend issuer is environment-configured; no runtime issuer/token evidence collected | Unverified |
| Audience exact match | Backend requires an explicit configured audience; no actual access-token `aud` claim verified | Unverified |
| JWKS/signing algorithm | Backend accepts ES256/RS256 via HTTPS JWKS; actual project's JWKS/signing configuration not inspected | Unverified |
| Authenticated role | Backend requires `role=authenticated`; actual token not inspected | Unverified |
| Tenant claim | Backend requires `app_metadata.tenant_id`; no server-managed tenant provisioning evidence found in this review | Unverified |
| Existing frontend session | Existing Supabase session persistence/refresh remains in place | Preserve; do not create a competing session |

## Required proof before integration

1. Confirm the deployed Lovable app is connected to Supabase project `aumfsqcjfcssyfokatre`.
2. Inspect the project's Auth issuer, JWT signing keys/JWKS endpoint, and supported signing algorithm using the project dashboard or official project metadata.
3. Obtain a short-lived test user's access-token claims locally in the browser or a secure test harness. Never paste or commit the token, refresh token, or signing keys into chat or GitHub. Inspect only non-secret claims: `iss`, `aud`, `role`, `sub` presence, and whether `app_metadata.tenant_id` exists.
4. Confirm `tenant_id` is assigned by a trusted server/admin process, not user-editable `user_metadata`.
5. Run verifier tests with synthetic signed tokens and negative cases for wrong issuer, audience, role, missing tenant, expiry, and disallowed algorithm.
6. Only after all checks pass, define a single adapter that forwards the existing Supabase access token to the Controlador API. Do not add a second login, refresh-token store, or competing auth authority.

## Explicit non-actions

- No change to Supabase project settings or database.
- No migrations or grants changed.
- No service-role key or secret requested, read, or stored.
- No frontend auth replacement or API wiring activated.
- No Render service or database created.
- No deploy, merge, or publish performed.

## Blocking infrastructure status

The connected Render workspace currently reports no services and no Postgres instances. The backend integration branch has no workflow run or combined status recorded for the latest documentation commit checked. Therefore this work is not a production integration and has no new CI pass to report.
