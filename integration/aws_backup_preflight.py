from __future__ import annotations

"""Read-only AWS readiness probe for the PostgreSQL offsite backup path."""

import json
import sys
from datetime import datetime, timezone

from integration.aws_offsite_backup import build_aws_postgres_offsite_backup_service_from_environment


def aws_backup_preflight(*, sts_client=None) -> dict[str, object]:
    service = build_aws_postgres_offsite_backup_service_from_environment()
    kms = service.key_manager.readiness_report()
    s3 = service.object_store.readiness_report()
    if sts_client is None:
        import boto3
        sts_client = boto3.client("sts")
    identity = sts_client.get_caller_identity()
    arn = identity.get("Arn")
    account = identity.get("Account")
    if not isinstance(arn, str) or not arn or not isinstance(account, str) or not account:
        raise RuntimeError("AWS STS did not return a valid workload identity")
    checks = {
        "kms_enabled": kms.get("health_check_passed") is True,
        "kms_rotation": kms.get("key_rotation_verified") is True,
        "s3_object_lock_versioning_sse_kms": s3.get("health_check_passed") is True,
    }
    return {
        "status": "READY_FOR_BACKUP_TEST" if all(checks.values()) else "NOT_READY",
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "aws_account": account,
        "workload_identity_arn": arn,
        "checks": checks,
        "kms": kms,
        "s3": s3,
        "backup_restore_verified": False,
        "production_durable_claim_trusted": False,
    }


def main() -> int:
    try:
        report = aws_backup_preflight()
    except Exception as exc:
        print(json.dumps({
            "status": "FAILED",
            "error_class": type(exc).__name__,
            "message": str(exc)[:300],
        }, sort_keys=True), file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] == "READY_FOR_BACKUP_TEST" else 2


if __name__ == "__main__":
    raise SystemExit(main())
