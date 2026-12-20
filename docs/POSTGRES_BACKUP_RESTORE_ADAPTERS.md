# Concrete PostgreSQL backup and restore adapters

The reusable coordinator remains \`security/postgres_backup_restore_orchestrator.py\`.
Concrete adapters live in \`security/postgres_backup_restore_adapters.py\`:

- \`SubprocessPostgreSQLDumpAdapter\`: runs \`pg_dump --format=custom\`, with credentials supplied through an injected libpq environment resolver. It requires \`sslmode=verify-full\`, a trusted root certificate and a restricted \`PGPASSFILE\`; on Windows it additionally requires a host-injected ACL verifier that proves only the approved service identity can read the file; credentials are never command-line arguments. On Windows, unit tests simulate the platform boundary and prove that missing, broad, or unverifiable ACL evidence blocks pg_dump/pg_restore; the deployment must still supply a real ACL verifier.
- \`S3ObjectLockKMSAdapter\`: requires an enabled versioned bucket with Object Lock, rejects a bucket in the same region as the source database using the `x-amz-bucket-region` response header from `HeadBucket`, uploads using SSE-KMS and COMPLIANCE retention, then reads back the exact version, metadata, retention and complete object bytes before returning evidence.
- \`S3IsolatedPostgreSQLRestoreAdapter\`: captures source cluster identity and RLS/security inventory before \`pg_dump\`, downloads the exact S3 version, verifies SHA-256, runs \`pg_restore\` against the explicitly supplied target, connects to that target over verified TLS and requires deployment-supplied integrity, schema-version, and live database-evidence callbacks. The restored cluster ID must differ from the source, and the restored security-inventory digest must match the pre-dump source digest.
- \`AWSKMSManifestSigner\`: signs canonical manifest bytes using an asymmetric Ed25519 KMS key (\`ECC_NIST_EDWARDS25519\`) and \`ED25519_SHA_512\` with \`MessageType=RAW\`. The KMS private key is never exported.

## Composition contract

The deployment must inject:
- PostgreSQL environment resolver keyed by the exact \`DatabaseIdentity\`; it must return matching \`PGHOST\` and \`PGDATABASE\`, \`PGSSLMODE=verify-full\`, \`PGSSLROOTCERT\`, and a restricted \`PGPASSFILE\`;
- on Windows, a host-provided \`passfile_acl_verifier(Path) -> bool\` passed to both PostgreSQL adapters. It must inspect the effective file ACL (including inherited entries) and return true only when access is restricted to the approved service identity and required system administrators/SYSTEM principals; unknown, broad, or unverifiable grants (including inherited grants to unapproved principals) must return false. The adapter fails closed if the verifier is absent, raises, or returns anything other than true;
- S3 and KMS clients built from the deployment's approved AWS identity/region;
- a source region distinct from the S3 bucket region; the symmetric SSE-KMS encryption key ARN must be in the bucket region (the Ed25519 manifest-signing key is a separate asymmetric key);
- an isolated restore target with a different host and database from the source;
- application-specific integrity and schema-version callbacks for the restored database;
- a `database_evidence_provider(DatabaseIdentity)` callback that opens the named database over verified TLS and returns its live `system_identifier` plus a SHA-256 fingerprint of RLS/security catalog state (policies, roles, memberships, ownership, ACLs and default privileges). The coordinator captures source evidence before `pg_dump`, then captures restored-target evidence after `pg_restore`; missing, malformed, changed, or same-cluster evidence blocks the manifest;
- trusted Ed25519 public keys for manifest verification.

Example (credentials, clients, identities and callbacks intentionally supplied by the host):

\`\`\`python
from security.postgres_backup_restore_adapters import (
    AWSKMSManifestSigner,
    S3IsolatedPostgreSQLRestoreAdapter,
    S3ObjectLockKMSAdapter,
    SubprocessPostgreSQLDumpAdapter,
)
from security.postgres_backup_restore_orchestrator import (
    DatabaseIdentity,
    run_postgres_backup_restore_drill,
)

dump = SubprocessPostgreSQLDumpAdapter(\n    pg_environment_for,\n    passfile_acl_verifier=verify_restrictive_pgpass_acl,  # mandatory on Windows\n)
store = S3ObjectLockKMSAdapter(
    s3_client,
    bucket=approved_backup_bucket,
    key_prefix="controlador/postgres",
    source_region=source_region,
)
restore = S3IsolatedPostgreSQLRestoreAdapter(
    s3_client,
    pg_environment_for,
    integrity_verifier=verify_application_data,
    schema_version_provider=read_schema_version,
    database_evidence_provider=read_live_cluster_and_security_inventory,
    passfile_acl_verifier=verify_restrictive_pgpass_acl,  # mandatory on Windows
)
signer = AWSKMSManifestSigner(kms_client, key_arn=manifest_signing_key_arn)

run_postgres_backup_restore_drill(
    source=DatabaseIdentity(source_host, source_database),
    restore_target=DatabaseIdentity(isolated_host, isolated_database),
    dump_adapter=dump,
    object_store=store,
    restore_adapter=restore,
    manifest_signer=signer,
    manifest_public_key=trusted_manifest_public_key,
    manifest_path=manifest_output_path,
    kms_key_ref=backup_encryption_key_arn,
    signing_key_ref=manifest_signing_key_arn,
)
\`\`\`

This code does not create buckets, enable Object Lock, create keys, grant IAM, provision PostgreSQL, or spend money. Bucket versioning/Object Lock and key policies must already be configured by an authorized operator. The source and isolated target identities and the AWS clients must be obtained from the deployment, never from an HTTP request.

## What tests prove

The unit tests use fake S3/KMS clients and a fake process runner to check request parameters, exact-version read-back, checksum, COMPLIANCE mode, offsite region enforcement, TLS configuration and safe credential injection. These tests validate adapter behavior, not AWS account behavior.

The operational proof still requires a controlled run against the actual source PostgreSQL, a different-region versioned Object Lock bucket, real KMS encryption/signing keys, and an isolated PostgreSQL restore target. Only the signed manifest generated by that run can be accepted as production durability evidence.

## Operator-only off-site pipeline

The separate operator pipeline in `integration/postgres_offsite_backup_pipeline.py` uses `PostgresBackupRestoreDrill` and `S3PostgresBackupPublisher`. The publisher now requires an explicitly injected PostgreSQL `source_region`, reads the bucket region from S3 and refuses same-region storage; it also requires the symmetric KMS key ARN to match the bucket region. Its object key includes the artifact SHA-256 so different backup bytes cannot race on the same backup ID/name key. It verifies the returned object version by reading that exact version back and hashing its bytes.

This operator pipeline remains intentionally non-attesting: it returns `production_durable_claim_trusted=false` and `manifest_signed=false`. It is not a substitute for the externally signed manifest produced by `run_postgres_backup_restore_drill` with the concrete adapters above, and it is not yet wired to an automatic PostgreSQL-native scheduler.
