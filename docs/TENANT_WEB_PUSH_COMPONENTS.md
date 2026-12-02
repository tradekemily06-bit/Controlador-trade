# Tenant Web Push component composition

`build_tenant_web_push_components` constructs the subscription registry and delivery sink over the same AES-GCM encrypted store. It accepts a durable tenant record backend and explicit secret-manager callbacks for the 32-byte encryption key and VAPID private key.

The returned `notification_sink` is the existing `StandaloneRuntime(tenant_notification_sink=...)` injection point; the runtime then owns and starts its outbox worker. The factory itself does not start a worker, open network listeners, or discover secrets.

Do not inject the components in the current default runtime until the host provides a real shared durable backend, key management and authenticated subscription routes. The runtime's present notification outbox and tenant state still use single-host SQLite, so this factory alone does not make the whole notification path multi-replica or production-ready.

Browser permission, service-worker subscription, authenticated POST/DELETE routes and real-device delivery validation remain separate required steps.


## Per-device service-worker receipts

The factory also requires a host-managed receipt encryption key provider (exactly 32 secret-managed bytes) and returns a receipt service. The sink creates one short-lived, owner- and device-scoped AEAD capability per notification/device, sends it only in that device's push payload, and stores preparation/provider/ACK states as atomic append-only tenant events so concurrent workers cannot overwrite an ACK. The service worker posts the capability to /api/push/receipts/ack only after showNotification() resolves.

StandaloneWSGIApplication mounts TenantPushSubscriptionWSGI when a subscription registry is injected. To enable the receipt route, pass the returned receipt service and the exact HTTPS frontend origin into StandaloneRuntime (tenant_push_receipt_service and tenant_push_allowed_origin, or CONTROLADOR_PUSH_RECEIPT_ALLOWED_ORIGIN). This endpoint intentionally does not use a logged-in session: the encrypted capability is narrowly scoped to one receipt and cannot authorize other API actions. Do not expose it in app logs, URLs or notification click data.

SERVICE_WORKER_ACKNOWLEDGED means the service worker processed the push event and the browser's showNotification() promise resolved. It does not prove that the OS visibly displayed the notification, that the device was online after the push event, or that a person saw/read it. The UI must not label this as "read" or "seen".


Receipt event lists are append-only and bounded to three events per notification/device. A supervised maintenance task should call prune_expired with a verified TenantContext to remove records after the configured replay-retention window; cleanup is owner-scoped and never enumerates tenants. This cleanup task is exposed but not yet scheduled by the runtime.
