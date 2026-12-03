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



def test_service_health_reporter_failure_stops_worker_and_is_reported(monkeypatch):
    import threading

    monkeypatch.setattr(service.signal, "getsignal", lambda signum: None)
    monkeypatch.setattr(service.signal, "signal", lambda signum, handler: None)
    reported = threading.Event()

    class FakeWorker:
        def __init__(self, *args, **kwargs):
            self.stopping = threading.Event()
            self.running = False

        def run_forever(self):
            self.running = True
            while not self.stopping.wait(0.01):
                pass
            self.running = False

        def stop(self, timeout=5):
            self.stopping.set()

        def status(self):
            return {
                "configured": True, "running": self.running,
                "healthy": self.running,
                "state": "RUNNING" if self.running else "STOPPED",
                "consecutive_failures": 0,
            }

    def fail_reporter(snapshot):
        assert snapshot["running"] is True
        reported.set()
        raise OSError("health backend unavailable")

    monkeypatch.setattr(service, "TenantNotificationOwnerOutboxWorker", FakeWorker)
    result = service.run_tenant_notification_worker(
        owner_provider=lambda: [],
        owner_validator=lambda candidate: None,
        outbox_factory=lambda owner: None,
        sink=type("Sink", (), {"deliver": lambda *args: None})(),
        health_reporter=fail_reporter,
        health_poll_interval_seconds=0.5,
    )
    assert reported.is_set()
    assert result["state"] == "STOPPED"
    assert result["health_reporter_error"] == "OSError"


def test_service_rejects_invalid_health_poll_interval(monkeypatch):
    import pytest

    class FakeWorker:
        def __init__(self, *args, **kwargs):
            pass

    monkeypatch.setattr(service, "TenantNotificationOwnerOutboxWorker", FakeWorker)
    for interval in (0, -1, 0.1, 301, float("inf"), float("nan"), True):
        with pytest.raises(ValueError, match="health_poll_interval_seconds"):
            service.run_tenant_notification_worker(
                owner_provider=lambda: [],
                owner_validator=lambda candidate: None,
                outbox_factory=lambda owner: None,
                sink=type("Sink", (), {"deliver": lambda *args: None})(),
                health_poll_interval_seconds=interval,
            )


def test_foreground_service_honors_cooperative_host_stop_probe(monkeypatch):
    import threading
    import time

    monkeypatch.setattr(service.signal, "getsignal", lambda signum: None)
    monkeypatch.setattr(service.signal, "signal", lambda signum, handler: None)
    stop_seen = threading.Event()

    class FakeWorker:
        def __init__(self, *args, **kwargs):
            self.stopping = threading.Event()
            self.running = False

        def run_forever(self):
            self.running = True
            while not self.stopping.wait(0.01):
                pass
            self.running = False

        def stop(self, timeout=5):
            self.stopping.set()

        def status(self):
            return {"state": "STOPPED", "running": False, "healthy": False}

    def stop_probe():
        stop_seen.set()
        return True

    monkeypatch.setattr(service, "TenantNotificationOwnerOutboxWorker", FakeWorker)
    result = service.run_tenant_notification_worker(
        owner_provider=lambda: [],
        owner_validator=lambda candidate: None,
        outbox_factory=lambda owner: None,
        sink=type("Sink", (), {"deliver": lambda *args: None})(),
        stop_requested=stop_probe,
        health_poll_interval_seconds=0.5,
    )
    assert stop_seen.is_set()
    assert result["state"] == "STOPPED"
    assert result["stop_probe_error"] is None
