from pathlib import Path


def _service_worker_source():
    return (
        Path(__file__).resolve().parents[1] / "web" / "service-worker.js"
    ).read_text(encoding="utf-8")


def test_pwa_service_worker_persists_receipt_only_after_notification_display_resolves():
    source = _service_worker_source()
    display = source.index("await self.registration.showNotification")
    save = source.index("await savePendingReceipt(payload.receipt_token)")
    flush = source.index("await flushPendingReceipts();", save)
    assert display < save < flush
    assert 'mode: "same-origin"' in source
    assert 'credentials: "omit"' in source
    assert 'cache: "no-store"' in source
    assert 'redirect: "error"' in source
    assert "payload.receipt_token" in source
    assert "receipt_token: payload.receipt_token" not in source


def test_service_worker_uses_durable_indexeddb_queue_and_background_sync_retry():
    source = _service_worker_source()
    assert 'indexedDB.open(RECEIPT_DB, 1)' in source
    assert 'createObjectStore(RECEIPT_STORE, { keyPath: "token" })' in source
    assert 'self.addEventListener("sync"' in source
    assert '"controlador-push-receipt-ack"' in source
    assert 'self.addEventListener("activate"' in source
    assert "await flushPendingReceipts();" in source


def test_registered_worker_is_the_worker_that_sends_device_receipts():
    root = Path(__file__).resolve().parents[1]
    registration = (root / "web" / "pwa-registration.js").read_text(encoding="utf-8")
    source = _service_worker_source()
    assert 'navigator.serviceWorker.register("/service-worker.js", { scope: "/" })' in registration
    assert 'const RECEIPT_DB = "controlador-push-receipts-v1"' in source
    assert 'if (typeof payload.receipt_token === "string" && payload.receipt_token)' in source
    assert "await flushPendingReceipts();" in source
