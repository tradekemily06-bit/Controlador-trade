/* Controlador Trading PWA service worker.
 * Deliberately caches only the public application icon. Authenticated API
 * responses, market data, fiscal records, conversations and notifications
 * are never cached by this worker.
 */
"use strict";

const CACHE_NAME = "controlador-public-assets-v1";
const PUBLIC_ICON = new URL("./pwa/icon.svg", self.registration.scope).toString();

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
      // Activation or a later push retries the durable browser-side queue.
    }
  }
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.add(PUBLIC_ICON))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    await self.clients.claim();
    await flushPendingReceipts();
    await caches.keys()
      .then((keys) => Promise.all(
        keys.filter((key) => key.startsWith("controlador-public-assets-") && key !== CACHE_NAME)
          .map((key) => caches.delete(key))
      ));
  })());
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  // Never intercept API, authenticated data, navigation or arbitrary files.
  if (url.pathname.startsWith("/api/") || request.mode === "navigate") return;
  if (url.href !== PUBLIC_ICON) return;

  event.respondWith(
    caches.open(CACHE_NAME).then(async (cache) => {
      const cached = await cache.match(PUBLIC_ICON);
      return cached || fetch(request);
    })
  );
});

self.addEventListener("sync", (event) => {
  if (event.tag === "controlador-push-receipt-ack") {
    event.waitUntil(flushPendingReceipts());
  }
});

self.addEventListener("push", (event) => {
  // Generic notification content only. Private details are fetched after
  // the user opens the authenticated application.
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch (_) {
    payload = {};
  }
  const title = typeof payload.title === "string" && payload.title.length <= 80
    ? payload.title : "Controlador Trading";
  const message = typeof payload.message === "string" ? payload.message : payload.body;
  const body = typeof message === "string" && message.length <= 160
    ? message : "Há uma atualização importante no seu ecossistema.";
  event.waitUntil((async () => {
    await self.registration.showNotification(title, {
      body,
      icon: "./pwa/icon.svg",
      badge: "./pwa/icon.svg",
      tag: typeof payload.notification_id === "string"
        ? payload.notification_id.slice(0, 100)
        : (typeof payload.event_id === "string" ? payload.event_id.slice(0, 100) : "controlador-update"),
      data: { url: "/" },
      renotify: false
    });
    // Technical ACK: the service worker processed the push and showNotification resolved.
    // It does not prove that the operating system displayed it or that a person saw it.
    if (typeof payload.receipt_token === "string" && payload.receipt_token) {
      await savePendingReceipt(payload.receipt_token);
    }
    await flushPendingReceipts();
  })());
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true })
      .then((clients) => {
        const existing = clients.find((client) => new URL(client.url).origin === self.location.origin);
        if (existing) return existing.focus();
        return self.clients.openWindow("/");
      })
  );
});
