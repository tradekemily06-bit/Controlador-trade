/* Explicit, user-gesture-only Web Push enrollment helper.
 * No permission prompt, subscription, network request or visual UI is created
 * automatically. The Lovable frontend can call subscribe() from its existing
 * notification preference action without changing the approved layout.
 */
(() => {
  "use strict";

  const DEVICE_KEY = "controlador.push.device-id";

  function decodeVapidKey(value) {
    if (typeof value !== "string" || !/^[A-Za-z0-9_-]{80,100}$/.test(value)) {
      throw new Error("Chave pública de notificações indisponível.");
    }
    const padding = "=".repeat((4 - (value.length % 4)) % 4);
    const base64 = (value + padding).replace(/-/g, "+").replace(/_/g, "/");
    const raw = atob(base64);
    return Uint8Array.from(raw, (character) => character.charCodeAt(0));
  }

  function requireBrowserSupport() {
    if (!window.isSecureContext || !("serviceWorker" in navigator) ||
        !("PushManager" in window) || !("Notification" in window)) {
      throw new Error("Este navegador ou contexto não oferece suporte a notificações push.");
    }
  }

  function requireToken(accessToken) {
    if (typeof accessToken !== "string" || !accessToken.trim() || accessToken.length > 4096) {
      throw new Error("Token de acesso não informado.");
    }
    return accessToken.trim();
  }

  function deviceId() {
    let value = localStorage.getItem(DEVICE_KEY);
    if (!value) {
      if (typeof crypto === "undefined" || typeof crypto.randomUUID !== "function") {
        throw new Error("Não foi possível gerar a identificação segura deste dispositivo.");
      }
      value = crypto.randomUUID();
      localStorage.setItem(DEVICE_KEY, value);
    }
    return value;
  }

  function endpoint(path, apiBaseUrl) {
    if (apiBaseUrl === undefined || apiBaseUrl === null || apiBaseUrl === "") return path;
    if (typeof apiBaseUrl !== "string") throw new Error("Endereço da API inválido.");
    const base = new URL(apiBaseUrl);
    if (!["https:", "http:"].includes(base.protocol) ||
        base.username || base.password || base.search || base.hash) {
      throw new Error("Endereço da API inválido.");
    }
    if (base.protocol !== "https:" && base.hostname !== "localhost" &&
        base.hostname !== "127.0.0.1" && base.hostname !== "::1") {
      throw new Error("A API de notificações exige HTTPS.");
    }
    return base.toString().replace(/\/$/, "") + path;
  }

  async function authorizedFetch(url, token, options = {}) {
    const response = await fetch(url, {
      ...options,
      cache: "no-store",
      headers: {
        ...(options.headers || {}),
        Authorization: `Bearer ${token}`,
        ...(options.body ? { "Content-Type": "application/json" } : {})
      }
    });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(data.error || "Serviço de notificações indisponível.");
    }
    return response.status === 204 ? null : response.json();
  }

  function sameKey(left, right) {
    if (!left || !right || left.byteLength !== right.byteLength) return false;
    const a = new Uint8Array(left);
    const b = new Uint8Array(right);
    return a.every((value, index) => value === b[index]);
  }

  async function subscribe({ accessToken, apiBaseUrl = "" } = {}) {
    requireBrowserSupport();
    const token = requireToken(accessToken);
    const permission = Notification.permission === "default"
      ? await Notification.requestPermission()
      : Notification.permission;
    if (permission !== "granted") {
      throw new Error("Permissão de notificações não concedida.");
    }

    const registration = await navigator.serviceWorker.ready;
    const keyResponse = await authorizedFetch(endpoint("/api/push/public-key", apiBaseUrl), token);
    const applicationServerKey = decodeVapidKey(keyResponse.public_key);
    let subscription = await registration.pushManager.getSubscription();
    if (subscription && subscription.options && subscription.options.applicationServerKey &&
        !sameKey(subscription.options.applicationServerKey, applicationServerKey)) {
      await subscription.unsubscribe();
      subscription = null;
    }
    if (!subscription) {
      subscription = await registration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey
      });
    }
    const id = deviceId();
    const saved = await authorizedFetch(endpoint("/api/push/subscriptions", apiBaseUrl), token, {
      method: "POST",
      body: JSON.stringify({
        device_id: id,
        subscription: subscription.toJSON()
      })
    });
    return {
      status: "SUBSCRIBED",
      device_id: id,
      device: saved.device,
      permission: Notification.permission
    };
  }

  async function unsubscribe({ accessToken, apiBaseUrl = "" } = {}) {
    requireBrowserSupport();
    const token = requireToken(accessToken);
    const id = localStorage.getItem(DEVICE_KEY);
    const registration = await navigator.serviceWorker.ready;
    const subscription = await registration.pushManager.getSubscription();
    if (id) {
      await authorizedFetch(endpoint(`/api/push/subscriptions/${encodeURIComponent(id)}`, apiBaseUrl), token, {
        method: "DELETE"
      });
    }
    if (subscription) await subscription.unsubscribe();
    localStorage.removeItem(DEVICE_KEY);
    return { status: "UNSUBSCRIBED" };
  }

  window.ControladorPush = Object.freeze({ subscribe, unsubscribe });
})();
