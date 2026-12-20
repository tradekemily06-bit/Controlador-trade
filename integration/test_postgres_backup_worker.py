from __future__ import annotations

import threading
import time

import pytest
from types import SimpleNamespace
from datetime import datetime, timezone
from uuid import uuid4

from integration.postgres_backup_worker import PostgresBackupWorker, PostgresBackupWorkerError


class FakeCursor:
    def __init__(self, responses):
        self.responses = responses
        self.statement = None
        self.parameters = None
        self.closed = False

    def execute(self, statement, parameters=None):
        self.statement = statement
        self.parameters = parameters

    def fetchone(self):
        if self.statement is None:
            return None
        for marker, response in self.responses.items():
            if marker in self.statement:
                return response
        return None

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, responses):
        self.cursor_instance = FakeCursor(responses)
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return self.cursor_instance

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


class FakeConnectionFactory:
    shared_database = True
    backup_control_worker_allowed = True

    def __init__(self, claim, *, lease_seconds=30.0, renew_result=True, failure_status="RETRY"):
        self.claim = claim
        self.lease_seconds = lease_seconds
        self.renew_result = renew_result
        self.failure_status = failure_status
        self.connections = []
        self.calls = 0

    def __call__(self):
        self.calls += 1
        responses = {
            "materialize_due_occurrences": (0,),
            "claim_backup_run": self.claim,
            "GREATEST(0, EXTRACT": (self.lease_seconds,),
            "renew_backup_run_lease": (self.renew_result,),
            "fail_backup_run": (self.failure_status,),
        }
        connection = FakeConnection(responses)
        self.connections.append(connection)
        return connection


class FakeCompletionService:
    def __init__(self):
        self.calls = []

    def verify_and_complete(self, **kwargs):
        self.calls.append(kwargs)
        return {"status": "COMPLETED", "run_id": kwargs["run_id"]}


def claim_row():
    return (
        uuid4(),
        uuid4(),
        datetime.now(timezone.utc),
        1,
        7,
        b"l" * 32,
        datetime.now(timezone.utc),
    )


def test_worker_materializes_claims_and_completes_without_exposing_lease_token():
    claim = claim_row()
    factory = FakeConnectionFactory(claim)
    completion = FakeCompletionService()
    seen = {}

    def execute_backup(context, cancellation_event):
        seen.update(context)
        assert not cancellation_event.is_set()
        return "signed-manifest.json"

    worker = PostgresBackupWorker(factory, execute_backup, completion)
    result = worker.run_once()

    assert result["status"] == "COMPLETED"
    assert result["run_id"] == str(claim[0])
    assert "lease_token" not in seen
    assert "lease_expires_at" not in seen
    assert seen["fencing_token"] == 7
    assert len(completion.calls) == 1
    assert completion.calls[0]["lease_token"] == b"l" * 32
    assert completion.calls[0]["fencing_token"] == 7
    assert all(connection.closed for connection in factory.connections)


def test_worker_passes_exact_manifest_version_to_independent_verifier():
    claim = claim_row()
    factory = FakeConnectionFactory(claim)
    completion = FakeCompletionService()
    manifest = SimpleNamespace(
        manifest_path="signed-manifest.json",
        attestation_ref=f"s3://private-backups/attestations/{claim[0]}/" + "a" * 64 + ".json",
        s3_version_id="immutable-manifest-v7",
    )

    worker = PostgresBackupWorker(
        factory,
        lambda context, cancel: manifest,
        completion,
    )
    result = worker.run_once()

    assert result["status"] == "COMPLETED"
    assert completion.calls[0]["attestation_object_version"] == "immutable-manifest-v7"


def test_worker_returns_idle_when_no_run_is_claimed():
    factory = FakeConnectionFactory(None)
    worker = PostgresBackupWorker(
        factory,
        lambda context, cancel: "unused",
        FakeCompletionService(),
    )

    result = worker.run_once()

    assert result == {"status": "IDLE", "materialized_occurrences": 0}
    assert len(factory.connections) == 1
    assert factory.connections[0].committed is True


def test_worker_records_pipeline_failure_using_fixed_error_code():
    claim = claim_row()
    factory = FakeConnectionFactory(claim, failure_status="RETRY")
    worker = PostgresBackupWorker(
        factory,
        lambda context, cancel: (_ for _ in ()).throw(RuntimeError("pipeline unavailable")),
        FakeCompletionService(),
    )

    result = worker.run_once()

    assert result["status"] == "RETRY"
    assert result["error_code"] == "BACKUP_PIPELINE_FAILED"
    failure_connection = factory.connections[-1]
    assert "fail_backup_run" in failure_connection.cursor_instance.statement
    assert failure_connection.cursor_instance.parameters[3] == "BACKUP_PIPELINE_FAILED"
    assert all(connection.closed for connection in factory.connections)


def test_worker_stops_processing_when_heartbeat_loses_lease():
    claim = claim_row()
    factory = FakeConnectionFactory(claim, lease_seconds=0.15, renew_result=False)
    completion = FakeCompletionService()

    def execute_backup(context, cancellation_event):
        assert cancellation_event.wait(timeout=2.0)
        return "signed-manifest.json"

    worker = PostgresBackupWorker(factory, execute_backup, completion)
    result = worker.run_once()

    assert result["status"] == "LEASE_LOST"
    assert completion.calls == []
    assert len(factory.connections) >= 2
    assert all(connection.closed for connection in factory.connections)


@pytest.mark.parametrize(
    "field,value",
    [
        ("idle_interval_seconds", float("nan")),
        ("idle_interval_seconds", float("inf")),
        ("idle_interval_seconds", True),
        ("idle_interval_seconds", 0),
        ("idle_interval_seconds", -1),
        ("heartbeat_max_interval_seconds", float("nan")),
        ("heartbeat_max_interval_seconds", float("inf")),
        ("heartbeat_max_interval_seconds", False),
        ("heartbeat_max_interval_seconds", 0),
        ("heartbeat_max_interval_seconds", -1),
    ],
)
def test_worker_rejects_non_finite_or_non_positive_timing_configuration(field, value):
    options = {field: value}
    with pytest.raises(ValueError, match=field):
        PostgresBackupWorker(
            FakeConnectionFactory(claim_row()),
            lambda context, cancel: "unused",
            FakeCompletionService(),
            **options,
        )


def test_worker_never_completes_when_lease_heartbeat_cannot_be_joined(monkeypatch):
    claim = claim_row()
    factory = FakeConnectionFactory(claim, lease_seconds=0.15)
    completion = FakeCompletionService()
    renewal_started = threading.Event()
    release_renewal = threading.Event()

    worker = PostgresBackupWorker(
        factory,
        lambda context, cancel: "signed-manifest.json",
        completion,
    )
    monkeypatch.setattr(
        PostgresBackupWorker,
        "_HEARTBEAT_STOP_TIMEOUT_SECONDS",
        0.01,
    )

    def blocked_renewal(job):
        renewal_started.set()
        assert release_renewal.wait(timeout=2.0)
        return True

    monkeypatch.setattr(worker, "_renew_once", blocked_renewal)

    def execute_backup(context, cancellation_event):
        assert renewal_started.wait(timeout=2.0)
        return "signed-manifest.json"

    worker._execute_backup = execute_backup
    try:
        result = worker.run_once()
        assert result["status"] == "LEASE_LOST"
        assert completion.calls == []
    finally:
        release_renewal.set()


@pytest.mark.parametrize(
    "completion_result",
    [
        None,
        {},
        {"status": "RETRY", "run_id": "expected"},
        {"status": "COMPLETED", "run_id": "another-run"},
    ],
)
def test_worker_rejects_unconfirmed_or_mismatched_completion_result(completion_result):
    claim = claim_row()
    factory = FakeConnectionFactory(claim)

    class UntrustedCompletion:
        def verify_and_complete(self, **_kwargs):
            return completion_result

    worker = PostgresBackupWorker(
        factory,
        lambda context, cancel: "signed-manifest.json",
        UntrustedCompletion(),
    )
    result = worker.run_once()

    assert result["status"] == "RETRY"
    assert result["error_code"] == "BACKUP_PIPELINE_FAILED"
    assert result["run_id"] == str(claim[0])


@pytest.mark.parametrize(
    "claim_index,value",
    [
        (0, "not-a-uuid"),
        (1, "not-a-uuid"),
        (2, "not-a-timestamp"),
        (3, True),
        (3, 0),
        (4, True),
        (4, 0),
        (5, b"short"),
    ],
)
def test_worker_rejects_malformed_claim_fields_before_backup_execution(claim_index, value):
    claim = list(claim_row())
    claim[claim_index] = value
    factory = FakeConnectionFactory(tuple(claim))
    executed = {"value": False}

    worker = PostgresBackupWorker(
        factory,
        lambda context, cancel: executed.__setitem__("value", True),
        FakeCompletionService(),
    )

    with pytest.raises(PostgresBackupWorkerError):
        worker.run_once()
    assert executed["value"] is False
    assert all(connection.closed for connection in factory.connections)


@pytest.mark.parametrize("materialized_count", [True, -1, 1.5, "2"])
def test_worker_rejects_invalid_materialized_occurrence_count(materialized_count):
    factory = FakeConnectionFactory(None)

    class InvalidMaterializationCursor(FakeCursor):
        def fetchone(self):
            if self.statement and "materialize_due_occurrences" in self.statement:
                return (materialized_count,)
            return super().fetchone()

    class InvalidMaterializationConnection(FakeConnection):
        def __init__(self, responses):
            super().__init__(responses)
            self.cursor_instance = InvalidMaterializationCursor(responses)

    class InvalidMaterializationFactory(FakeConnectionFactory):
        def __call__(self):
            self.calls += 1
            connection = InvalidMaterializationConnection({
                "claim_backup_run": None,
            })
            self.connections.append(connection)
            return connection

    invalid_factory = InvalidMaterializationFactory(None)
    worker = PostgresBackupWorker(
        invalid_factory,
        lambda context, cancel: "unused",
        FakeCompletionService(),
    )

    with pytest.raises(PostgresBackupWorkerError):
        worker.run_once()
    assert all(connection.closed for connection in invalid_factory.connections)
