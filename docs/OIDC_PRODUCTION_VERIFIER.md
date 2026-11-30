# Production OIDC verifier

The standalone WSGI identity boundary now has a built-in JWT verifier. The default
server-side callable is:

`security.oidc_jwks_verifier:verify_access_token`

A deployment may override it with `CONTROLADOR_OIDC_VERIFIER=module:callable`,
but the default no longer requires a custom verifier module.

## Required server configuration

- `CONTROLADOR_REMOTE_ACCESS_REQUIRED=true`
- `CONTROLADOR_OIDC_ISSUER=https://<trusted-issuer>`
- `CONTROLADOR_OIDC_AUDIENCE=<API-audience>`
- `CONTROLADOR_OIDC_ALLOWED_JWKS_HOSTS=<comma-separated-hosts>` only when the
  provider publishes JWKS on a host different from its issuer host.

The configured issuer must exactly match the issuer in its OIDC discovery
document. Discovery and JWKS endpoints must use HTTPS on the standard port.
Redirect destinations and JWKS hosts must be on the issuer host or the explicit
host allowlist. Documents are size-limited.

## Token validation

The verifier:
- uses OIDC discovery to locate the issuer's JWKS endpoint;
- verifies JWT signatures with an explicit `RS256` / `ES256` allowlist;
- validates issuer, audience, expiry, issued-at and not-before claims;
- requires a key identifier and a canonical `sub` and `tenant_id`;
- requires `azp` to match the configured audience when the token has multiple
  audiences;
- caches the JWKS for five minutes and refreshes when a signing key is rotated;
- never logs bearer tokens or exposes verifier exceptions to HTTP callers.

The application still requires a trusted `tenant_id` claim. Each identity
provider must be configured to issue the correct tenant claim; the verifier does
not guess a tenant from an email address or a client-supplied header.

## Validation boundary

Automated tests use generated RSA signing keys and controlled discovery/JWKS
fixtures. They validate cryptographic signature checking, claim validation,
algorithm rejection, issuer mismatch and untrusted JWKS host rejection.

No real identity-provider issuer, audience, tenant claim mapping, production
JWKS endpoint, TLS termination, reverse proxy or multi-user deployment has been
configured or tested in this repository session. Therefore production OIDC is
not marked complete. Before enabling remote access, the deployment must supply
the real issuer/audience, verify tenant claim mapping, and run an end-to-end
login test through the actual HTTPS proxy and runtime.

Automated test evidence: the full test-suite step passed for commit
`34e65eb02dfad80187f85ef8edfef1fd7b9b3cb2` in [CI run 46495963886](https://github.com/tradekemily06-bit/Controlador-trade/actions/runs/46495963886).
