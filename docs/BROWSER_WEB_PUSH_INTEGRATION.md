# Browser Web Push integration without UI changes

These assets provide browser behavior for the notification settings already present in the frontend. They do not create a screen or change the approved interface.

## Deployment

1. Deploy `web/service-worker.js` on the frontend's own HTTPS origin at `/service-worker.js`. A service worker must be served from the same origin as the pages it controls; an API hosted on another domain cannot control the Lovable frontend.
2. Load `web/pwa-registration.js` and `web/push-subscription.js` in the frontend shell. `web/index.html` now includes both scripts without adding UI. The existing notification settings can call `ControladorPush.subscribe({ accessToken, apiBaseUrl })` only after an explicit user gesture; the helper requests browser permission at that point and uses the public VAPID key returned by the API.
3. Supply only the public VAPID key to the browser. Never expose the VAPID private key or the AES subscription-encryption key.
4. Use the same authenticated bearer token as the standalone API. The helper uses `credentials: omit`; it does not rely on ambient cookies.
5. If the API has a different origin, allow the exact frontend origin in `CONTROLADOR_ALLOWED_ORIGINS`.
6. Use `ControladorPush.unsubscribe({ accessToken, apiBaseUrl })` to revoke the server record before unsubscribing locally. Device listing is exposed by the authenticated API, not by this browser helper.

## Delivery semantics

The service worker displays the notification title and message and uses the outbox idempotency key as the notification tag to reduce duplicate visible notifications. Clicking a notification focuses an existing app tab or opens the frontend root. It never sends a trade order.

## Remaining production requirements

These assets alone do not enable delivery. Production still requires a concrete shared durable encrypted subscription backend, real secret-manager integration, VAPID key pair, hosted outbox worker, deployment of these files to the Lovable frontend origin, and real-device tests on supported browsers and mobile OSes. Push delivery is best-effort and depends on browser, OS, permission, network and push-service availability; it is not a guarantee of continuous 24/7 operation.


## Service-worker acknowledgement

For each active device, the server includes a distinct encrypted receipt capability in that device's push payload. After the worker's showNotification() promise resolves, web/service-worker.js sends the token to the same-origin POST /api/push/receipts/ack route. StandaloneWSGIApplication mounts TenantPushSubscriptionWSGI when the registry is injected; enable the ACK route by passing the factory's receipt service and exact HTTPS allowed origin through StandaloneRuntime.

This acknowledgement proves service-worker handling only. It does not prove OS display or human visibility. If the receipt POST fails, the server must leave the receipt unacknowledged; it must not upgrade the provider's acceptance state.
