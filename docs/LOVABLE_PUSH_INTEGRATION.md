# Lovable Web Push integration contract

This document connects the existing notification preference action to the technical Web Push foundation without adding a new visible area or changing the approved layout.

## Required hosting conditions

1. The Lovable frontend must be served from HTTPS.
2. A service worker must be hosted on the **same origin as the Lovable frontend** and include the push event handler from `web/service-worker.js`. A service worker cannot be registered from the backend API's different origin.
3. The backend runtime must receive all three host-managed components from `build_tenant_web_push_components`:
   - `tenant_push_subscription_registry=components.subscription_registry`
   - `tenant_notification_sink=components.notification_sink`
   - `tenant_push_public_key_provider=components.public_key_provider`
4. The factory requires a production-durable tenant record backend, a 32-byte secret-managed encryption key, a VAPID private key from the secret manager, the matching VAPID public key and a valid `mailto:` subject.
5. The backend must allow the exact Lovable origin in its existing CORS allowlist and use its normal verified-identity/bearer-token boundary.

## Browser opt-in

Load `web/push-subscription.js` from the Lovable frontend bundle. Call it only from the user's existing notification opt-in action, passing the access token already used by the app and the HTTPS API base URL:

```javascript
await window.ControladorPush.subscribe({
  accessToken: existingAccessToken,
  apiBaseUrl: "https://YOUR-API-HOST"
});
```

To revoke the current device:

```javascript
await window.ControladorPush.unsubscribe({
  accessToken: existingAccessToken,
  apiBaseUrl: "https://YOUR-API-HOST"
});
```

Do not put the VAPID private key, encryption key or bearer token into frontend source, local storage, URLs, logs or analytics. The helper stores only a random device identifier locally; it does not persist the access token.

## Backend endpoints

- `GET /api/push/public-key` — authenticated; returns only the validated VAPID public key.
- `POST /api/push/subscriptions` — authenticated and mutation-authorized; registers/updates the current user's browser subscription.
- `DELETE /api/push/subscriptions/{device_id}` — authenticated and mutation-authorized; revokes only that user's device.

The public key endpoint fails closed when the deployment has not supplied a valid key. The browser permission prompt is never triggered automatically; the app must call `subscribe` in response to a deliberate user action.

## Acceptance test still required

The repository tests verify the client contract and backend routes, but they do not prove real browser delivery. Before declaring push complete, test on the actual Lovable HTTPS origin and at least one supported desktop browser and one mobile browser:

- grant permission and confirm the device is registered under the signed-in tenant/subject;
- deliver a test notification through the persistent outbox;
- close the app tab/window and verify delivery while the browser/OS still permits background push;
- verify notification click opens the app;
- revoke permission/device and confirm future delivery stops;
- repeat after deployment restart and VAPID key rotation.

Until that test passes, report the state as `PUSH_CLIENT_AND_BACKEND_READY_AWAITING_HOSTED_DEVICE_ACCEPTANCE`, not as production push complete.
