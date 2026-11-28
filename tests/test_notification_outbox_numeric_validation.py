from __future__ import annotations

import math

import pytest

from core.notification_outbox import PersistentNotificationOutbox


@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), float("-inf")])
def test_constructor_rejects_non_finite_retry_backoff(tmp_path, value):
    with pytest.raises(ValueError):
        PersistentNotificationOutbox(
            tmp_path / "outbox.sqlite3",
            base_backoff_seconds=value,
        )
    with pytest.raises(ValueError):
        PersistentNotificationOutbox(
            tmp_path / "outbox-max.sqlite3",
            max_backoff_seconds=value,
        )


@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), float("-inf"), "1"])
def test_enqueue_rejects_invalid_clock_values(tmp_path, value):
    outbox = PersistentNotificationOutbox(tmp_path / "outbox.sqlite3")
    with pytest.raises(ValueError, match="now must be a finite number"):
        outbox.enqueue("event-1", {"kind": "test"}, now=value)


@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), float("-inf"), "1"])
def test_claim_due_rejects_invalid_clock_and_lease_values(tmp_path, value):
    outbox = PersistentNotificationOutbox(tmp_path / "outbox.sqlite3")
    with pytest.raises(ValueError):
        outbox.claim_due(now=value)
    with pytest.raises(ValueError):
        outbox.claim_due(now=1, lease_seconds=value)


@pytest.mark.parametrize("method", ["mark_delivered", "mark_failed"])
@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), float("-inf"), "1"])
def test_delivery_receipts_reject_invalid_clock_values(tmp_path, method, value):
    outbox = PersistentNotificationOutbox(tmp_path / "outbox.sqlite3")
    operation = getattr(outbox, method)
    with pytest.raises(ValueError, match="now must be a finite number"):
        if method == "mark_failed":
            operation("event-1", "lease", "failure", now=value)
        else:
            operation("event-1", "lease", now=value)
