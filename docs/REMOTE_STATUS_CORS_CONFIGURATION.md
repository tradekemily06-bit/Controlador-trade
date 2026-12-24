# Browser status endpoint configuration

The Lovable application reads only `GET /api/auth/status` to display whether
the Controlador backend is configured. This endpoint is public and read-only.

## Backend environment

Set `CONTROLADOR_STATUS_ALLOWED_ORIGINS` to a comma-separated list of exact
browser origins that may read this status endpoint, for example:

```text
CONTROLADOR_STATUS_ALLOWED_ORIGINS=https://your-app.example
```

Use the real Lovable custom domain or published project origin when it is known.
Do not include paths or trailing slashes. Do not use `*`. Multiple exact
origins may be separated by commas.

CORS is emitted only for `/api/auth/status`; it does not enable cross-origin
access to authenticated API routes. Credentials are never allowed by this
policy. Requests from unlisted origins receive no
`Access-Control-Allow-Origin` header.

## Lovable environment

Set the public frontend variable `VITE_CONTROLADOR_API_URL` to the backend's
HTTPS base URL, without credentials, query parameters, or a path, for example:

```text
VITE_CONTROLADOR_API_URL=https://your-controlador-service.example
```

This is a public URL, not a secret. The UI calls only
`GET /api/auth/status`. It does not send the user's Supabase token to this
public status endpoint.

## Interpreting the public status response

The `tenant_storage_ready` field currently reflects the explicit
`CONTROLADOR_TENANT_STORAGE_READY` environment flag. It is an operator
assertion, not a live database connectivity, migration, or RLS probe. Likewise,
`oidc_verifier_configured` confirms that the issuer, audience, and JWKS URL
settings have valid HTTPS-shaped values; it does not prove that the remote
JWKS endpoint is reachable or that a real token validates. Treat these fields
as configuration indicators only, not production-readiness evidence.

## Before enabling protected API calls

This status integration does not configure OIDC, Postgres, RLS, or tenant
storage. Do not set `CONTROLADOR_REMOTE_ACCESS_REQUIRED` or mark tenant
storage ready until the Supabase signing algorithm, issuer, audience, JWKS
endpoint, database role, RLS behavior, and deployment health have been verified.
