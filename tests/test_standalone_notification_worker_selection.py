from __future__ import annotations

import pytest

from integration.standalone_runtime import _build_tenant_notification_worker
from integration.tenant_notification_outbox_worker import TenantNotificationOutboxWorker
from integration.tenant_notification_owner_outbox_worker import TenantNotificationOwnerOutboxWorker


class _Sink:
    def deliver(self, idempotency_key, recipient, payload):
        pass


class _Outbox:
    def dispatch_due(self, sink, *, limit):
        raise AssertionError("selection tests must not dispatch notifications")


def _owner_dependencies():
    return (
        lambda: [],
        lambda candidate: None,
        lambda owner: None,
    )


def test_remote_delivery_requires_owner_scoped_dependencies_and_never_falls_back():
    with pytest.raises(RuntimeError, match="owner-scoped"):
        _build_tenant_notification_worker(
            outbox=_Outbox(),
            sink=_Sink(),
            owner_provider=None,
            owner_validator=None,
            owner_outbox_factory=None,
            remote_required=True,
            external=True,
        )


def test_remote_delivery_requires_separately_supervised_worker():
    provider, validator, factory = _owner_dependencies()
    with pytest.raises(RuntimeError, match="separately supervised"):
        _build_tenant_notification_worker(
            outbox=_Outbox(),
            sink=_Sink(),
            owner_provider=provider,
            owner_validator=validator,
            owner_outbox_factory=factory,
            remote_required=True,
            external=False,
        )


def test_remote_delivery_builds_owner_scoped_worker_for_external_process():
    provider, validator, factory = _owner_dependencies()
    worker = _build_tenant_notification_worker(
        outbox=_Outbox(),
        sink=_Sink(),
        owner_provider=provider,
        owner_validator=validator,
        owner_outbox_factory=factory,
        remote_required=True,
        external=True,
    )
    assert isinstance(worker, TenantNotificationOwnerOutboxWorker)
    assert worker.status()["running"] is False


def test_local_simulation_preserves_existing_single_user_worker_path():
    worker = _build_tenant_notification_worker(
        outbox=_Outbox(),
        sink=_Sink(),
        owner_provider=None,
        owner_validator=None,
        owner_outbox_factory=None,
        remote_required=False,
        external=True,
    )
    assert isinstance(worker, TenantNotificationOutboxWorker)
    assert worker.status()["running"] is False


def test_partial_owner_worker_configuration_is_rejected():
    provider, validator, _ = _owner_dependencies()
    with pytest.raises(ValueError, match="requires owner provider"):
        _build_tenant_notification_worker(
            outbox=_Outbox(),
            sink=_Sink(),
            owner_provider=provider,
            owner_validator=validator,
            owner_outbox_factory=None,
            remote_required=False,
            external=True,
        )
