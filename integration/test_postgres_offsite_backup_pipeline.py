from __future__ import annotations

from integration.postgres_offsite_backup_pipeline import (
    PostgresOffsiteBackupPipelineError,
    run_postgres_offsite_backup_pipeline,
)


class FakeDrill:
    def __init__(self, report):
        self.report = report
        self.called = False
        self.source_dsn = "postgresql://backup:secret@db.example.test/controlador?sslmode=verify-full"

    def run(self, *, backup_id):
        self.called = True
        return self.report


class FakePublisher:
    def __init__(self, report):
        self.report = report
        self.called = False

    def publish(self, archive_path, *, backup_id):
        self.called = True
        assert archive_path == "/secure/backups/test.dump"
        return self.report


def _drill_report():
    return {
        "status": "RESTORE_DRILL_PASSED",
        "backup_file": "/secure/backups/test.dump",
        "backup_sha256": "a" * 64,
        "restore_target_host": "restore.db.example.test",
        "restore_target_isolated": True,
        "production_durable_claim_trusted": False,
        "attestation": {"key_arn": "arn:aws:kms:region:account:key/restore", "signature_b64": "c2ln", "payload_sha256": "a" * 64},
    }


def _publish_report():
    return {
        "status": "OFFSITE_BACKUP_VERIFIED",
        "backup_sha256": "a" * 64,
        "offsite_verified": True,
        "kms_encryption_verified": True,
        "immutable_retention_verified": True,
    }


def test_pipeline_restores_before_upload_and_keeps_durability_unattested():
    drill = FakeDrill(_drill_report())
    publisher = FakePublisher(_publish_report())

    report = run_postgres_offsite_backup_pipeline(drill, publisher, backup_id="drill-001")

    assert drill.called and publisher.called
    assert report["status"] == "RESTORE_AND_OFFSITE_BACKUP_VERIFIED"
    assert report["pg_restore_verified"] is True
    assert report["offsite_verified"] is True
    assert report["production_durable_claim_trusted"] is False
    assert report["manifest_signed"] is False


def test_pipeline_never_uploads_when_restore_fails():
    drill = FakeDrill({"status": "FAILED"})
    publisher = FakePublisher(_publish_report())

    try:
        run_postgres_offsite_backup_pipeline(drill, publisher, backup_id="drill-002")
    except PostgresOffsiteBackupPipelineError:
        pass
    else:
        raise AssertionError("expected restore failure")
    assert publisher.called is False


def test_pipeline_rejects_checksum_mismatch():
    drill = FakeDrill(_drill_report())
    published = _publish_report()
    published["backup_sha256"] = "b" * 64
    publisher = FakePublisher(published)

    try:
        run_postgres_offsite_backup_pipeline(drill, publisher, backup_id="drill-003")
    except PostgresOffsiteBackupPipelineError as exc:
        assert "checksum" in str(exc)
    else:
        raise AssertionError("expected checksum mismatch")
