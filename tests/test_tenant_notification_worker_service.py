from __future__ import annotations

import signal

from integration import tenant_notification_worker_service as service


def test_foreground_service_installs_and_restores_process_stop_handlers(monkeypatch):
    handlers = {}
    restored = []
    sentinel = object()

    monkeypatch.setattr(service.signal, "getsignal", lambda signum: sentinel)

    def set_handler(signum, handler):
        handlers[signum] = handler
        restored.append((signum, handler))

    monkeypatch.setattr(service.signal, "signal", set_handler)

    class FakeWorker:
        def __init__(self, owner_provider, owner_validator, outbox_factory, sink, **kwargs):
            self.stopped = False

        def run_forever(self):
            handlers[signal.SIGTERM](signal.SIGTERM, None)

        def stop(self, timeout=5):
            self.stopped = True

        def status(self):
            return {"state": "STOPPED", "running": False}

    monkeypatch.setattr(service, "TenantNotificationOwnerOutboxWorker", FakeWorker)
    result = service.run_tenant_notification_worker(
        owner_provider=lambda: [],
        owner_validator=lambda candidate: None,
        outbox_factory=lambda owner: None,
        sink=object(),
    )

    assert result == {"state": "STOPPED", "running": False}
    assert handlers[signal.SIGINT] is sentinel
    assert handlers[signal.SIGTERM] is sentinel
    assert restored[-2:] == [
        (signal.SIGINT, sentinel),
        (signal.SIGTERM, sentinel),
    ]


def test_foreground_service_rejects_non_main_thread(monkeypatch):
    import threading

    # The guard is checked before constructing a worker or touching process signals.
    result = []

    def invoke():
        try:
            service.run_tenant_notification_worker(
                owner_provider=lambda: [],
                owner_validator=lambda candidate: None,
                outbox_factory=lambda owner: None,
                sink=object(),
            )
        except Exception as exc:
            result.append(exc)

    thread = threading.Thread(target=invoke)
    thread.start()
    thread.join(timeout=2)

    assert len(result) == 1
    assert isinstance(result[0], RuntimeError)
    assert "main thread" in str(result[0])
