# OIDC tenant identity and role permissions

## Authentication boundary

When `CONTROLADOR_REMOTE_ACCESS_REQUIRED=1`, `standalone_app.create_application`
wraps the analyst API in `OIDCIdentityMiddleware`. The middleware requires HTTPS
issuer/JWKS configuration, validates JWT signature using RS256 or ES256,
issuer, audience, expiry and required claims, and resolves an active
issuer+tenant+subject membership on each request. Client-supplied identity
headers are ignored.

The membership resolver must implement both `is_active` and `roles_for`.
Missing, inactive, revoked, malformed, or unsupported role assignments fail
closed with HTTP 401. The middleware injects the verified subject, tenant,
identity marker, and current role tuple into WSGI state only after both
membership checks succeed.

## Supported roles

The membership directory accepts these roles:

- `viewer`: read-only API access plus analyst-run and assistant-query actions.
- `member`: viewer capabilities plus personal preferences, decision outcome
  recording, and personal conversation management.
- `operator`: member capabilities plus market-monitor subscriptions and
  provider-connection management.
- `admin`: all application API roles.

The remote API applies route-specific checks:

- GET/HEAD routes require an active supported role.
- `viewer` may run analysis and ask the assistant but cannot change
  preferences, subscriptions, personal records, or provider connections.
- `member` may update personal preferences, record manual decision outcomes,
  and manage personal assistant conversations.
- `operator` may manage market-monitor subscriptions and provider connections.
- `admin` bypasses the narrower role checks.
- Unknown mutating routes are denied to viewers and require member/operator
  membership; the API still exposes no broker-order or money-movement endpoint.

Local single-user loopback mode remains separate and unchanged. Remote requests
never inherit a local identity or role.

## Provisioning and revocation

Use the operator-controlled `PostgresTenantMembershipStore` methods to
provision a tenant and activate a member with an explicit role set. The
membership store audits provisioning, activation, role changes, revocation,
and tenant suspension. `roles_for` checks tenant and member status again,
so revoked/suspended identities cannot retain cached permissions.

## Validation and remaining deployment work

Unit tests cover signed token validation, tenant/subject claim isolation,
missing/invalid tokens, membership denial, role injection, and route policy.
Live PostgreSQL integration tests cover membership role reads and revocation.
These tests validate the code path, not a deployed identity-provider tenant.

Before remote production use, still provision the real OIDC issuer, audience,
JWKS endpoint, tenant directory, members, and least-privilege roles; verify TLS,
key rotation, operational revocation, provider durability, monitoring, and
recovery. Do not claim production identity readiness until those deployment
checks are evidenced.
