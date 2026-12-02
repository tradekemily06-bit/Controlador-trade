from __future__ import annotations

import threading
import time

from core.ecosystem_notifications import EcosystemNotification, NotificationKind, NotificationSeverity
from integration.tenant_notification_dispatcher import TenantNotificationDispatcher
from integration.tenant_notification_outbox_worker import TenantNotificationOutboxWorker
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState


class _Sink:
    def deliver(self, idempotency_key, recipient, payload):
        return None


def test_worker_can_run_foreground_in_a_separate_process_thread_and_stop(tmp_path):
    storage = SQLiteTenantStorage(tmp_path / "external-worker.sqlite3")
    dispatcher = TenantNotificationDispatcher(TenantScopedEcosystemState(storage))
    worker = TenantNotificationOutboxWorker(
        dispatcher.outbox, _Sink(), poll_interval_seconds=0.01
    )
    runner = threading.Thread(target=worker.run_forever, daemon=True)
    runner.start()

    deadline = time.monotonic() + 2
    while worker.status()["last_cycle_at"] is None and time.monotonic() < deadline:
        time.sleep(0.01)

    assert worker.status()["running"] is True
    worker.stop(timeout=2)
    runner.join(timeout=2)

    assert not runner.is_alive()
    assert worker.status()["running"] is False
