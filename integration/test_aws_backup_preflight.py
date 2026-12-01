from __future__ import annotations

import unittest
from unittest.mock import patch

from integration.aws_backup_preflight import aws_backup_preflight


class _Provider:
    def __init__(self, report):
        self.report = report

    def readiness_report(self):
        return self.report


class _Service:
    def __init__(self, kms, s3):
        self.key_manager = _Provider(kms)
        self.object_store = _Provider(s3)


class _Sts:
    def get_caller_identity(self):
        return {"Account": "123456789012", "Arn": "arn:aws:sts::123456789012:assumed-role/backup/worker"}


class AwsBackupPreflightTests(unittest.TestCase):
    def test_reports_ready_but_never_claims_restore_verified(self):
        service = _Service(
            {"health_check_passed": True, "key_rotation_verified": True},
            {"health_check_passed": True},
        )
        with patch(
            "integration.aws_backup_preflight.build_aws_postgres_offsite_backup_service_from_environment",
            return_value=service,
        ):
            report = aws_backup_preflight(sts_client=_Sts())
        self.assertEqual(report["status"], "READY_FOR_BACKUP_TEST")
        self.assertEqual(report["aws_account"], "123456789012")
        self.assertIn("assumed-role/backup/worker", report["workload_identity_arn"])
        self.assertFalse(report["backup_restore_verified"])
        self.assertFalse(report["production_durable_claim_trusted"])

    def test_fails_closed_if_object_lock_or_key_rotation_is_not_verified(self):
        service = _Service(
            {"health_check_passed": True, "key_rotation_verified": False},
            {"health_check_passed": False},
        )
        with patch(
            "integration.aws_backup_preflight.build_aws_postgres_offsite_backup_service_from_environment",
            return_value=service,
        ):
            report = aws_backup_preflight(sts_client=_Sts())
        self.assertEqual(report["status"], "NOT_READY")
        self.assertFalse(report["checks"]["kms_rotation"])
        self.assertFalse(report["checks"]["s3_object_lock_versioning_sse_kms"])
