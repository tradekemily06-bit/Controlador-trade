/* Web Push service worker. Deploy on the frontend origin at /pwa/service-worker.js. */
self.addEventListener("push", (event) => {
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch (_) {
    payload = { title: "Controlador", message: "Você recebeu uma nova notificação." };
  }
  const title = typeof payload.title === "string" && payload.title.trim()
    ? payload.title : "Controlador";
  const body = typeof payload.message === "string" ? payload.message : "";
  const tag = typeof payload.idempotency_key === "string"
    ? payload.idempotency_key
    : (typeof payload.notification_id === "string" ? payload.notification_id : "controlador-event");

  event.waitUntil((async () => {
    await self.registration.showNotification(title, {
      body,
      tag,
      renotify: false,
      data: {
        notification_id: payload.notification_id || null,
        kind: payload.kind || null,
        severity: payload.severity || null,
      },
    });

    // This confirms that the service worker handled the push and that
    // showNotification() resolved. It does not prove that a person saw it.
    if (typeof payload.receipt_token === "string" && payload.receipt_token) {
      try {
        await fetch(new URL("/api/push/receipts/ack", self.location.origin), {
          method: "POST",
          mode: "same-origin",
          credentials: "omit",
          cache: "no-store",
          redirect: "error",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token: payload.receipt_token }),
        });
      } catch (_) {
        // Receipt retries are not automatic; the server's receipt remains
        // unacknowledged and must not be reported as device-confirmed.
      }
    }
  })());
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil((async () => {
    const openClients = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const client of openClients) {
      if ("focus" in client) {
        await client.focus();
        return;
      }
    }
    if (self.clients.openWindow) await self.clients.openWindow("/");
  })());
});
