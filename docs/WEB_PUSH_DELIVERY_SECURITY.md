# Web Push delivery security and activation contract

This document defines the production gate for enabling Web Push. It does not enable delivery or authorize network requests.

## Trust boundaries

- A browser-provided subscription endpoint is untrusted input. HTTPS syntax validation alone is not sufficient authorization to make an outbound request.
- The sender MUST validate the endpoint hostname against the supported push-service provider policy and resolve DNS immediately before each delivery attempt.
- The sender MUST reject loopback, private, link-local, multicast, reserved, unspecified and otherwise non-public destination addresses for both IPv4 and IPv6. Reject mixed DNS answers if any answer is prohibited.
- The sender MUST defend against DNS rebinding by connecting to a validated resolved address while preserving the expected TLS hostname/SNI and certificate verification.
- Redirects MUST be disabled. If a provider requires redirects, each redirect target must be independently revalidated under the same DNS/IP policy, with a strict small hop limit. Never forward VAPID authorization headers across origins.
- Enforce connect/read timeouts, response-size limits, bounded concurrency, per-owner/device rate limits and an overall delivery deadline.
- Never fetch arbitrary URLs from notification payloads, user content, RSS articles or assistant output.

## Subscription and cryptographic material

- Subscription endpoints, p256dh keys and auth secrets are credentials. Store them encrypted at rest using a managed key-encryption design with rotation and access auditing.
- VAPID private keys and signing credentials belong in a deployment secret manager, never in source control, frontend bundles, logs, database plaintext or API responses.
- Keep VAPID subject/contact metadata configured and validate key-pair consistency before enabling delivery.
- The browser may register or revoke only its own device subscription after trusted tenant-and-subject authentication. Device IDs are record keys, never identity claims.
- List/status APIs may return opaque device IDs, status and bounded timestamps only; never return endpoints or cryptographic keys.

## Tenant isolation and payload minimization

- Resolve the owner from trusted server-side identity for every registration, listing, revocation and delivery operation.
- Select subscriptions only from the authenticated owner's storage partition. Never accept tenant IDs or subject IDs from a request body as authority.
- A notification's outbox owner must match the subscription owner before dispatch.
- Push payloads should contain only a generic notification identifier and minimal display text. Do not include balances, fiscal records, conversation text, market positions, broker credentials or private analysis context.
- The application must continue to provide an authenticated in-app inbox when Push is unavailable, denied or unsupported.

## Delivery semantics

- Treat delivery as at-least-once. Use a stable outbox idempotency key and tolerate duplicate browser notifications.
- Confirmed HTTP 404/410 may retire only the exact subscription belonging to the notification owner. Other 4xx responses must be classified; 401/403 must not trigger broad deletion.
- Retry 429 and transient 5xx/network failures with bounded exponential backoff and jitter, honoring a valid bounded Retry-After value.
- Do not retry permanent validation failures indefinitely. Move exhausted attempts to a tenant-isolated dead-letter state with redacted diagnostics.
- Record status codes, latency and retry counts, but redact endpoint paths, authorization headers, payload secrets and subscription keys from logs and traces.

## Required release gates

1. Production-durable encrypted subscription storage is deployed and tested for tenant/subject isolation, key rotation, backup and restore.
2. VAPID secrets are provisioned through a secret manager and rotation is tested.
3. SSRF-resistant endpoint authorization and redirect handling pass IPv4/IPv6, DNS rebinding, private-address and mixed-answer tests.
4. The sender enforces TLS verification, timeouts, payload limits, rate limits, bounded retries and redacted telemetry.
5. Outbox ownership is checked against subscription ownership at dispatch time; duplicate and concurrent delivery tests pass.
6. Browser registration/revocation routes use trusted identity and CSRF/origin protections appropriate to the deployed authentication model.
7. Android and iOS physical-device tests cover permission denial, revocation, expired subscriptions, offline/reconnect and notification clicks.
8. Hosted worker continuity is proven across process restart and deployment replacement; local process-lifetime workers are not sufficient.
9. In-app inbox behavior remains correct when Push is disabled.
10. A security review and full CI pass are required before enabling the sender in any production environment.

## Current implementation boundary

The repository now contains several code components: an allowlist-based HTTPS endpoint validator for known browser push hosts; tenant-scoped WSGI registration/list/revocation routes that require host-injected trusted identity and mutation authorization; an AES-GCM encrypted subscription-store adapter over an injected production-durable tenant backend; a pywebpush sender that obtains VAPID private material from an injected secret provider; and tenant notification sink/outbox components.

These components are not, by themselves, a production-ready delivery system. The sender currently does not pin DNS resolution to a validated public IP, reject private/mixed DNS answers at send time, or prove redirect suppression. The repository does not prove that a production tenant backend, KMS/key rotation, VAPID secret, trusted identity/CSRF callbacks, hosted worker, and browser permission flow have been configured together in a live deployment. Physical-device tests while the app/browser is closed have not been performed. Therefore Push must remain disabled in production until every release gate above is implemented and demonstrated.


## Provider acceptance versus service-worker acknowledgement

The tenant outbox now uses PROVIDER_ACCEPTED (and provider_accepted_at) for the result of a successful push-provider send call. This is not device delivery. The per-device receipt service stores preparation, provider-acceptance and SERVICE_WORKER_ACKNOWLEDGED states as atomic append-only tenant events after the browser service worker receives the push, showNotification() resolves, and the service worker posts its encrypted, owner/device/notification-scoped capability to the same-origin acknowledgement route.

The acknowledgement route requires an exact configured HTTPS allowed origin. Its token is a short-lived bearer capability for one receipt only; it is not a login token. The service worker never places it in notification click data. Repeated acknowledgements are idempotent.

A service-worker acknowledgement still does not prove OS-level display, human visibility, or that a person read the notification. Do not present it as "seen" or "read". If the acknowledgement POST fails, the provider-accepted state remains provider-accepted; no device confirmation is inferred.

The standalone host mounts TenantPushSubscriptionWSGI when a subscription registry is injected. The receipt route is enabled only when the runtime also receives the factory's receipt service and an exact HTTPS frontend origin (tenant_push_allowed_origin or CONTROLADOR_PUSH_RECEIPT_ALLOWED_ORIGIN). The legacy app.py entry point is not the standalone WSGI host. Production secret/backend configuration and a real-browser/device test remain required.


Receipt event lists are append-only and bounded to three events per notification/device. A supervised maintenance task should call prune_expired with a verified TenantContext to remove records after the configured replay-retention window; cleanup is owner-scoped and never enumerates tenants. This cleanup task is exposed but not yet scheduled by the runtime.
