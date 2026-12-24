# Supabase JWT and per-account tenant compatibility

Status: implementation prepared in an isolated branch; live Auth/JWKS and hosted database verification remain blocked.
Scope: backend verifier, synthetic verifier tests, and a prepared SQL migration. No live database, Auth configuration, secrets, deployment, or production behavior changed.

## Evidence from the existing application

- The Lovable repository identifies Supabase project ID `aumfsqcjfcssyfokatre` in `supabase/config.toml`.
- The existing `connections` table defines `user_id uuid not null default auth.uid()`, and its row-level policies compare `auth.uid() = user_id`.
- The frontend connection queries filter by the signed-in user's ID. Other user-owned records also carry `user_id`.
- The existing Supabase client owns login, signup, Google OAuth, session persistence, and automatic refresh. The backend token adapter only reads the current access token; it must not become a second session manager.
- Supabase's standard access token documents `iss`, `aud=authenticated`, `role=authenticated`, `sub`, `iat`, and `exp`. The project’s actual live values and signing algorithm have not been inspected.

## Tenant model selected for the current implementation

The current product schema is single-user per workspace: application records are partitioned by `user_id = auth.uid()`. For that model, the verified JWT `sub` is the canonical tenant key:

- Backend verifies signature, issuer, audience, expiry, issued-at, subject, and `role=authenticated`.
- Backend sets both `subject_id` and `tenant_id` from the same verified `sub`.
- `app_metadata` and `user_metadata` cannot override the tenant key.
- SQL row-level policies compare `decision_records.tenant_id` to `auth.uid()::text`.
- No Custom Access Token Hook or custom tenant claim is needed for this single-user model.
- If multiple users later share a workspace, this mapping must be replaced with a server-managed organization-membership model. Do not simply let a client choose a tenant ID.

## Migration ownership and prepared database change

The canonical Supabase database belongs to the Lovable frontend project, so the deployable migration is staged in the frontend repository at `drizzle/migrations/0009_tenant_decision_records.sql` and registered in its Drizzle journal. The similarly named SQL file in this backend branch is a design/test artifact only; do not apply both copies. Neither migration has been applied to the hosted database.

## Prepared code changes in this branch

- `security/oidc_auth.py`: derives tenant ID from the cryptographically verified subject after validating the authenticated role.
- `test_oidc_auth.py`: tests subject-to-tenant mapping, resistance to metadata override, wrong issuer/audience, expiry, missing subject, service-role rejection, disallowed HS256, and invalid signature.
- `supabase/migrations/20261223000100_create_tenant_decision_records.sql`: RLS policies use `auth.uid()::text` as the tenant boundary.
- These changes are isolated and have not been merged, deployed, or applied to the hosted database. CI has not yet been observed for this branch.

## Remaining live compatibility gates

1. Confirm the published Lovable app is using project `aumfsqcjfcssyfokatre`.
2. Verify the live Auth issuer, audience, signing algorithm, and JWKS URL in the Supabase/Lovable project.
3. Inspect only non-secret claims from a short-lived test user's access token: `iss`, `aud`, `role`, presence of `sub`, `exp`, and `iat`. Never share the token, refresh token, or signing key.
4. Confirm the subject is the same user UUID used by existing `user_id` RLS policies.
5. Set backend issuer/audience/JWKS environment variables to the proven values. The documented standard audience is `authenticated`; do not assume a custom audience.
6. Run backend CI and frontend CI. The frontend still has existing Prettier/Lint failures that must be handled separately.
7. Only after those checks, connect the existing Supabase token adapter to read-only backend screens and verify that the same account can read its own records while a second account cannot.
8. Before applying the frontend Drizzle migration, take and verify a recoverable backup and inspect the live schema. The migration is prepared only.

## Explicit non-actions

- No Supabase Auth Hook or project setting changed.
- No live SQL migration, table, RLS policy, or grant changed.
- No service-role key, JWT, refresh token, or signing key requested or stored.
- No login replacement or production API wiring activated.
- No Render service or database created.
- No merge, deployment, or publication performed.
- No broker connection, MT5 state, or DEMO/REAL position changed.

## Official references

- Supabase JWTs: https://supabase.com/docs/guides/auth/jwts
- Supabase signing keys: https://supabase.com/docs/guides/auth/signing-keys
- Supabase sessions: https://supabase.com/docs/guides/auth/sessions
- Supabase Row Level Security: https://supabase.com/docs/guides/database/postgres/row-level-security
