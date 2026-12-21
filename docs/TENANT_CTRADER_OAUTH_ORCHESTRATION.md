# Tenant-scoped cTrader OAuth orchestration

TenantCTraderOAuthService joins the tenant-bound one-time OAuth state vault to the encrypted token vault.

- `begin()` accepts only an owned, pending `ctrader_open_api` connection and returns a Spotware consent URL containing one-time state. The default and runtime-wired scope is `accounts` (read-only); the app does not request the broader `trading` scope.
- `complete_callback()` consumes state atomically, resolves the owner and connection from server-side state, exchanges the code through a host-injected OAuth client, validates token expiry, and stores tokens only through `TenantOAuthTokenVault`.
- OAuth callback completion does **not** mark an account CONNECTED. The account remains PENDING until a later account-list selection, DEMO-mode verification, account-auth handshake, and read-only market-data adapter binding.
- The OAuth exchange client and production KMS cipher are host dependencies. No production credentials or KMS implementation are bundled here.
- Never expose authorization codes, access tokens, refresh tokens, client secrets, or raw OAuth state in logs.

The test cipher is reversible and test-only. It is not suitable for production.

## HTTP integration

- Authenticated owner starts consent with `POST /api/market-data/connections/{connection_id}/ctrader-oauth`. The response returns the one-time authorization URL; the caller must not persist or log the raw OAuth state.
- Spotware redirects to `GET /api/oauth/ctrader/callback?code=...&state=...`. The route accepts HTTPS only (direct TLS or an explicitly trusted TLS-terminating proxy), consumes the one-time state, and resolves the tenant and connection from the server-side vault. No tenant, subject, or connection identifiers are accepted from callback query parameters.
- The standalone runtime exposes this flow only when all five host dependencies are injected: authenticated-encryption KMS cipher, authorization-code exchange client, cTrader client ID, HTTPS redirect URI, and an explicit exact-host redirect allowlist (`ctrader_oauth_allowed_redirect_hosts`). The allowlist compares normalized hostnames exactly; suffix lookalikes such as `app.example.com.evil.example` are rejected. Partial configuration fails startup. Without these dependencies, routes fail closed with service unavailable.
- The exchange client is responsible for calling Spotware's token endpoint over TLS, authenticating with the server-side client secret, enforcing timeouts, and redacting codes/tokens from logs. The runtime does not ship a fake or default exchange implementation.
- The callback returns a pending status. A later provider transport must enumerate accounts, reject live accounts, authenticate the selected DEMO account, and bind verified read-only market data before the registry may mark the connection CONNECTED.

## Token exchange and refresh

`CTraderOAuthHttpClient` implements Spotware's documented HTTPS token endpoint for authorization-code exchange (GET) and refresh-token rotation (POST). The application client secret remains in memory, requests use the default certificate-verifying HTTPS stack, timeouts and response-size limits are enforced, and exceptions are redacted rather than echoing provider descriptions or request URLs.

The runtime may receive either this HTTP client object or explicit `exchange_code` and `refresh_tokens` callbacks. Both callbacks are mandatory when OAuth is enabled. The encrypted token vault persists the new access and refresh token together after each rotation. Refreshes are serialized per connection within the single runtime process; a future multi-replica deployment must use a distributed lease or equivalent cross-process refresh lock before sharing the same cTrader connection across workers.

The OAuth scope is hard-restricted to `accounts`, which Spotware defines as view-only. Construction fails if a caller attempts to request the broader `trading` scope; this application does not request broker trading permissions.

## Callback log hygiene

The authorization code is short-lived and arrives in the callback query string. Production reverse proxies, WSGI access logs, APM traces and analytics must redact query strings on `/api/oauth/ctrader/callback`; request/response bodies and OAuth token endpoint URLs must never be logged. This is a deployment requirement, not something the WSGI handler can guarantee by itself.


## Pending connection provisioning and DEMO account selection

The standalone API now provides a complete server-side onboarding sequence up to the verified read-only DEMO session:

1. `POST /api/market-data/ctrader-oauth-connections` accepts only `account_alias`. The server creates a tenant-owned PENDING connection with a unique temporary account reference and returns the one-time OAuth consent URL.
2. Spotware redirects to the HTTPS callback. The server consumes the state once and stores the token set only in the encrypted tenant token vault. The connection remains PENDING.
3. `GET /api/market-data/connections/{connection_id}/ctrader-accounts` uses a host-injected `ctrader_transport_factory(access_token)` to authenticate to the DEMO endpoint and list accounts. Only accounts explicitly reported with `isLive=false` are returned to the client; REAL account identifiers are not exposed.
4. `POST /api/market-data/connections/{connection_id}/ctrader-account` accepts only `account_id`. The server constructs the read-only adapter, verifies the selected account with Spotware, refuses REAL or unconfirmed modes, updates the owned connection reference/capabilities, and binds the adapter into the tenant market-data session registry.
5. The account-specific timeframe monitor then subscribes to live closed candles, performs freshness checks and routes signal changes to that tenant's notification dispatcher.

The runtime accepts an optional trusted `ctrader_transport_factory`. When the host supplies the configured `CTraderOAuthHttpClient`, the runtime can derive this factory from its server-held client ID/secret and build `CTraderOpenApiReadOnlyTransport` lazily when account listing or selection is requested. A separately injected factory remains supported for hosts using a dedicated secret manager. Never accept client secrets or access tokens from HTTP request bodies. A production KMS/envelope cipher, secret provisioning, real OAuth app configuration, and real cTrader DEMO account validation remain deployment prerequisites. No order or trading scope is enabled.
