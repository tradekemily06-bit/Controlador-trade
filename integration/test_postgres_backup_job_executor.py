from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from threading import Event

import pytest

from integration import postgres_backup_job_executor as executor_module
from integration.postgres_backup_job_executor import (
    PostgresBackupJobExecutorError,
    PostgresOffsiteBackupJobExecutor,
)


SOURCE_DSN = "postgresql://backup_user:secret@source.db.example.test:5432/controlador?sslmode=verify-full"
SIGNING_ARN = "arn:aws:kms:sa-east-1:111122223333:key/durability-signing"
RESTORE_ARN = "arn:aws:kms:sa-east-1:111122223333:key/restore-attestor"
DIGEST = "a" * 64


class FakeDrill:
    source_dsn = SOURCE_DSN

    def __init__(self, report, cancellation_event=None):
        self.report = report
        self.cancellation_event = cancellation_event
        self.calls = []

    def run(self, *, backup_id):
        self.calls.append(backup_id)
        if self.cancellation_event is not None:
            self.cancellation_event.set()
        return self.report


class FakeBody:
    def __init__(self, payload):
        self.payload = payload

    def read(self, limit):
        return self.payload[:limit]

    def close(self):
        pass


class FakeS3:
    def __init__(self):
        self.put_args = None
        self.payload = None

    def put_object(self, **kwargs):
        self.put_args = kwargs
        self.payload = kwargs["Body"]
        return {"VersionId": "manifest-version-1"}

    def head_object(self, **kwargs):
        return {
            "VersionId": kwargs["VersionId"],
            "ContentLength": len(self.payload),
            "ServerSideEncryption": "aws:kms",
            "SSEKMSKeyId": self.put_args["SSEKMSKeyId"],
            "ObjectLockMode": "COMPLIANCE",
            "ObjectLockRetainUntilDate": self.put_args["ObjectLockRetainUntilDate"],
            "Metadata": self.put_args["Metadata"],
        }

    def get_object(self, **kwargs):
        return {"Body": FakeBody(self.payload)}


class FakePublisher:
    def __init__(self):
        self.calls = []

    def publish(self, archive_path, *, backup_id):
        self.calls.append((archive_path, backup_id))
        return {
            "status": "OFFSITE_BACKUP_VERIFIED",
            "bucket": "private-backups",
            "object_key": "controlador/backup.dump",
            "version_id": "immutable-v1",
            "object_ref": "s3://private-backups/controlador/backup.dump?versionId=immutable-v1",
            "backup_sha256": DIGEST,
            "backup_size": 1234,
            "offsite_verified": True,
            "kms_encryption_verified": True,
            "immutable_retention_verified": True,
            "kms_key_ref": "arn:aws:kms:sa-east-1:111122223333:key/data-encryption",
            "object_lock_mode": "COMPLIANCE",
            "retention_until": "2027-01-01T00:00:00+00:00",
        }


def restore_report():
    return {
        "status": "RESTORE_DRILL_PASSED",
        "attestation": {
            "key_arn": RESTORE_ARN,
            "signature_b64": "c2lnbmF0dXJl",
            "payload_sha256": DIGEST,
        },
        "production_durable_claim_trusted": False,
        "restore_target_isolated": True,
        "restore_target_host": "restore.db.example.test",
        "restore_target_database": "controlador_restore",
        "restore_completed_at": datetime.now(timezone.utc).isoformat(),
        "backup_file": "/tmp/backup.dump",
        "backup_sha256": DIGEST,
    }


def make_executor(tmp_path, drill, publisher):
    return PostgresOffsiteBackupJobExecutor(
        lambda job: drill,
        lambda job: publisher,
        source_dsn=SOURCE_DSN,
        expected_signing_key_arn=SIGNING_ARN,
        manifest_path_factory=lambda backup_id: tmp_path / f"{backup_id}.json",
        s3_client=FakeS3(),
        expected_restore_attestor_key_arn=RESTORE_ARN,
        restore_attestor_kms_client=object(),
        kms_client=object(),
    )


def test_executor_runs_restore_publish_then_kms_signs_manifest(tmp_path, monkeypatch):
    report = restore_report()
    drill = FakeDrill(report)
    publisher = FakePublisher()
    calls = {}

    def fake_signer(**kwargs):
        calls.update(kwargs)
        Path(kwargs["manifest_path"]).write_text("signed", encoding="utf-8")
        return {
            "status": "DURABILITY_MANIFEST_SIGNED",
            "production_durable_claim_trusted": True,
        }

    monkeypatch.setattr(
        executor_module,
        "sign_postgres_durability_manifest_with_kms",
        fake_signer,
    )
    executor = make_executor(tmp_path, drill, publisher)
    job = {"run_id": "f4c6a6a2-8ad3-4c68-9a0d-90c17a2c6a10"}

    manifest_path = executor(job, Event())

    assert manifest_path.manifest_path == tmp_path / f"{job['run_id']}.json"
    assert manifest_path.manifest_path.read_text(encoding="utf-8") == "signed"
    assert manifest_path.attestation_ref.endswith(
        f"/attestations/{job['run_id']}/{manifest_path.manifest_file_sha256}.json"
    )
    assert manifest_path.s3_version_id == "manifest-version-1"
    assert executor._s3_client.put_args["IfNoneMatch"] == "*"
    assert executor._s3_client.put_args["ObjectLockMode"] == "COMPLIANCE"
    assert executor._s3_client.put_args["ServerSideEncryption"] == "aws:kms"
    assert drill.calls == [job["run_id"]]
    assert publisher.calls == [("/tmp/backup.dump", job["run_id"])]
    assert calls["source_dsn"] == SOURCE_DSN
    assert calls["restore_and_offsite_report"]["backup_sha256"] == DIGEST
    assert calls["kms_key_id"] == SIGNING_ARN
    assert calls["expected_signing_key_arn"] == SIGNING_ARN
    assert calls["expected_restore_attestor_key_arn"] == RESTORE_ARN


def test_executor_rejects_lost_lease_before_any_backup_work(tmp_path):
    drill = FakeDrill(restore_report())
    publisher = FakePublisher()
    executor = make_executor(tmp_path, drill, publisher)
    cancellation = Event()
    cancellation.set()

    with pytest.raises(PostgresBackupJobExecutorError, match="before execution"):
        executor({"run_id": "f4c6a6a2-8ad3-4c68-9a0d-90c17a2c6a10"}, cancellation)

    assert drill.calls == []
    assert publisher.calls == []


def test_executor_stops_before_upload_when_lease_is_lost_during_restore(tmp_path):
    report = restore_report()
    cancellation = Event()
    drill = FakeDrill(report, cancellation_event=cancellation)
    publisher = FakePublisher()
    executor = make_executor(tmp_path, drill, publisher)

    with pytest.raises(PostgresBackupJobExecutorError, match="during the restore drill"):
        executor(
            {"run_id": "f4c6a6a2-8ad3-4c68-9a0d-90c17a2c6a10"},
            cancellation,
        )

    assert drill.calls
    assert publisher.calls == []


def test_executor_refuses_existing_manifest_destination(tmp_path, monkeypatch):
    report = restore_report()
    drill = FakeDrill(report)
    publisher = FakePublisher()
    destination = tmp_path / "existing.json"
    destination.write_text("do not overwrite", encoding="utf-8")
    executor = PostgresOffsiteBackupJobExecutor(
        lambda job: drill,
        lambda job: publisher,
        source_dsn=SOURCE_DSN,
        expected_signing_key_arn=SIGNING_ARN,
        manifest_path_factory=lambda backup_id: destination,
        s3_client=FakeS3(),
        expected_restore_attestor_key_arn=RESTORE_ARN,
        restore_attestor_kms_client=object(),
        kms_client=object(),
    )
    monkeypatch.setattr(
        executor_module,
        "sign_postgres_durability_manifest_with_kms",
        lambda **kwargs: pytest.fail("signer must not overwrite an existing manifest"),
    )

    with pytest.raises(PostgresBackupJobExecutorError, match="new regular-file path"):
        executor({"run_id": "f4c6a6a2-8ad3-4c68-9a0d-90c17a2c6a10"}, Event())

    assert destination.read_text(encoding="utf-8") == "do not overwrite"
