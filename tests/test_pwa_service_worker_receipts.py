from pathlib import Path


def test_pwa_service_worker_acknowledges_only_after_notification_display_resolves():
    source = (
        Path(__file__).resolve().parents[1] / "web" / "pwa" / "service-worker.js"
    ).read_text(encoding="utf-8")

    display = source.index("await self.registration.showNotification")
    acknowledge = source.index('fetch(new URL("/api/push/receipts/ack"')
    assert display < acknowledge
    assert 'mode: "same-origin"' in source
    assert 'credentials: "omit"' in source
    assert 'cache: "no-store"' in source
    assert 'redirect: "error"' in source
    assert 'payload.receipt_token' in source
    assert 'receipt_token' not in source[source.index("data: {"):source.index("}),", source.index("data: {"))]


def test_service_worker_does_not_call_receipt_ack_for_legacy_payloads():
    source = (
        Path(__file__).resolve().parents[1] / "web" / "pwa" / "service-worker.js"
    ).read_text(encoding="utf-8")
    assert 'if (typeof payload.receipt_token === "string" && payload.receipt_token)' in source
