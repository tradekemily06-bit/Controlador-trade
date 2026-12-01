# Immutable backup storage with S3 Object Lock and KMS

## Implemented adapter

`S3ImmutableBackupStore` writes a backup as a versioned S3 object using:
- S3 bucket versioning;
- S3 Object Lock in COMPLIANCE mode with a caller-selected retention period;
- SSE-KMS with a customer-managed, enabled symmetric KMS key;
- SHA-256 metadata and a mandatory read-back verification of the object version, lock mode, retention date, encryption key, and digest;
- version-specific download and SHA-256 verification during restore reads.

The adapter refuses to report a successful receipt if S3 does not return a version ID or if the read-back metadata differs from the requested protection.

## Deployment requirements

1. Create a dedicated S3 bucket with Object Lock enabled at bucket creation and versioning enabled.
2. Configure bucket policy to deny unencrypted writes and require the designated KMS key.
3. Use a customer-managed symmetric KMS key with tightly scoped key policy and rotation policy.
4. Give the backup service only the minimum required S3 and KMS permissions. Separate backup-writer and restore-reader roles where possible.
5. Prevent application roles from changing bucket retention policy, deleting object versions, or administering the KMS key.
6. Store AWS credentials through workload identity/role assumption, not static keys in source or local files.
7. Define retention, legal hold, recovery-point objective, recovery-time objective, and cross-account/cross-region copy policy with the operator.

## Important limits

Object Lock COMPLIANCE protects a specific object version from deletion or shortening its retention until the retain-until date. It does not itself prove that the backup is complete, consistent, restorable, or independent from a compromised AWS account. The application must create a consistent backup, preserve its manifest, and periodically perform isolated restore drills.

KMS key deletion or loss can make encrypted backups unrecoverable. Key administration, deletion scheduling, rotation, grants, CloudTrail audit, and recovery access must be governed separately. Do not enable production durability status merely because an object upload succeeded.

## Validation boundary

Unit tests use fake S3/KMS clients. They do not validate AWS IAM, bucket policy, Object Lock configuration, KMS key policy, CloudTrail, cross-account replication, or real restore. A live AWS integration test with least-privilege roles and a separate restore account is required before this provider can be considered production-ready.
