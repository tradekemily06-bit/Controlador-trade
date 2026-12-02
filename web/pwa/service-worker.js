/* Web Push service worker. Deploy on the frontend origin at /pwa/service-worker.js. */
const RECEIPT_DB = "controlador-push-receipts-v1";
const RECEIPT_STORE = "pending";

function openReceiptDb() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(RECEIPT_DB, 1);
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains(RECEIPT_STORE)) {
        db.createObjectStore(RECEIPT_STORE, { keyPath: "token" });
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error || new Error("receipt database unavailable"));
  });
}

async function savePendingReceipt(token) {
  const db = await openReceiptDb();
  try {
    await new Promise((resolve, reject) => {
      const tx = db.transaction(RECEIPT_STORE, "readwrite");
      tx.objectStore(RECEIPT_STORE).put({ token, createdAt: Date.now() });
      tx.oncomplete = resolve;
      tx.onerror = () => reject(tx.error || new Error("receipt queue write failed"));
      tx.onabort = () => reject(tx.error || new Error("receipt queue write aborted"));
    });
  } finally {
    db.close();
  }
}

async function pendingReceiptTokens() {
  const db = await openReceiptDb();
  try {
    return await new Promise((resolve, reject) => {
      const tx = db.transaction(RECEIPT_STORE, "readonly");
      const request = tx.objectStore(RECEIPT_STORE).getAllKeys();
      request.onsuccess = () => resolve(request.result.filter((value) => typeof value === "string"));
      request.onerror = () => reject(request.error || new Error("receipt queue read failed"));
    });
  } finally {
    db.close();
  }
}

async function removePendingReceipt(token) {
  const db = await openReceiptDb();
  try {
    await new Promise((resolve, reject) => {
      const tx = db.transaction(RECEIPT_STORE, "readwrite");
      tx.objectStore(RECEIPT_STORE).delete(token);
      tx.oncomplete = resolve;
      tx.onerror = () => reject(tx.error || new Error("receipt queue delete failed"));
      tx.onabort = () => reject(tx.error || new Error("receipt queue delete aborted"));
    });
  } finally {
    db.close();
  }
}

async function flushPendingReceipts() {
  const tokens = await pendingReceiptTokens();
  let retryNeeded = false;
  for (const token of tokens) {
    try {
      const response = await fetch(new URL("/api/push/receipts/ack", self.location.origin), {
        method: "POST",
        mode: "same-origin",
        credentials: "omit",
        cache: "no-store",
        redirect: "error",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token }),
      });
      if (response.ok || (response.status >= 400 && response.status < 500 &&
          response.status !== 408 && response.status !== 429)) {
        // 2xx is acknowledged; a permanent 4xx means this capability cannot
        // be accepted (for example, expired), so do not retry it forever.
        await removePendingReceipt(token);
      } else {
        retryNeeded = true;
      }
    } catch (_) {
      retryNeeded = true;
    }
  }
  if (retryNeeded && self.registration.sync &&
      typeof self.registration.sync.register === "function") {
    try {
      await self.registration.sync.register("controlador-push-receipt-ack");
    } catch (_) {
      // The next push or service-worker activation will retry the durable queue.
    }
  }
}

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    if (self.clients && typeof self.clients.claim === "function") await self.clients.claim();
    await flushPendingReceipts();
  })());
});

self.addEventListener("sync", (event) => {
  if (event.tag === "controlador-push-receipt-ack") {
    event.waitUntil(flushPendingReceipts());
  }
});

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
      await savePendingReceipt(payload.receipt_token);
      await flushPendingReceipts();
    } else {
      // Also retry receipts left by an earlier interrupted/backgrounded ACK.
      await flushPendingReceipts();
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
