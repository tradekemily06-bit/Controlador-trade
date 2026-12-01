# PostgreSQL storage readiness and durability

## Separate capabilities

A successful PostgreSQL connection proves connectivity, not production durability.
The adapter therefore tracks these independently:

- `shared_database`: the configured connection targets the explicitly attested shared PostgreSQL deployment.
- `production_durable`: the deployment has separately demonstrated its required backup, restore, recovery and operational controls.

The environment connection factory intentionally reports `production_durable = False`
until those controls have been validated. Tenant storage adapters may now be
constructed against that database without inventing a durability attestation.
Their `ready_for_production` property remains false until schema initialization
and a true durability attestation are both present.

## Schema connections versus request connections

Tenant storage can receive a separate `schema_connection_factory` for
operator-controlled migrations. This permits future request-scoped connection
wrappers to fail closed outside authenticated request context while keeping
schema migrations on a separately controlled connection.

The schema factory must be a trusted deployment component. It must never be
derived from request headers, JWT claims, tenant IDs supplied by clients, or a
tenant-scoped connection wrapper.

## What this change does not prove

- No production database was connected.
- No backup/restore or disaster-recovery test was run.
- No production durability status is asserted.
- No RLS or identity integration is implied by successful adapter construction.
- No worker, broker, order-execution or REAL capability is enabled.

Do not treat `shared_database = True` as proof of tenant isolation or
`production_durable = True`.


## Signed PostgreSQL backup/restore attestation

The environment connection factory still defaults to `production_durable = False`.
It may report durable readiness only when both environment settings are present:

- `CONTROLADOR_POSTGRES_DURABILITY_ATTESTATION_FILE`: path to a JSON evidence manifest produced by the controlled backup/restore pipeline.
- `CONTROLADOR_POSTGRES_DURABILITY_PUBLIC_KEY`: base64-encoded raw Ed25519 public key, provisioned out-of-band together with the expected signer identity.
- `CONTROLADOR_POSTGRES_DURABILITY_SIGNING_KEY_ARN`: exact full ARN of the one approved asymmetric Ed25519 KMS signing key. The manifest must carry this exact ARN; a different key identity fails closed. The corresponding private key must remain outside the application runtime, in the controlled operations/backup pipeline.

The version-2 signed manifest is bound to the exact PostgreSQL host and database parsed from the TLS-verified DSN, and to the configured KMS signing-key ARN. The application accepts the public key only as an out-of-band configured trust anchor paired with that exact ARN. It must attest successful `pg_dump`, `pg_restore` into a different isolated database, integrity validation, off-site storage, immutable retention and KMS encryption. It also carries the backup checksum, immutable object reference, KMS key reference, issue time and expiry. The signature covers the canonical JSON payload. Invalid, mismatched, incomplete, tampered, expired or missing evidence leaves `production_durable = False`.

The factory re-verifies the manifest whenever durability is queried, so expiry during a long-running process removes the durability claim. The application never receives the signing private key and cannot mint its own durability evidence.

This verifier is a trust boundary, not a backup implementation. It does not run `pg_dump` or `pg_restore`, create an AWS object, or prove that a real deployment has completed a drill. Until the external pipeline actually performs those operations and supplies a valid signed manifest, production durability remains false and migrations that require that attestation remain blocked.

### Required operational evidence

The controlled pipeline must retain, independently of the application:

- source database identity and timestamped `pg_dump` artifact checksum;
- successful restore into a separate, disposable PostgreSQL database;
- schema/object and data integrity validation after restore;
- immutable off-site object reference, retention configuration and KMS key identity;
- sanitized execution logs and a signed, short-lived manifest.

A successful `pg_dump` alone, a successful upload alone, or `pg_restore --list` alone is not a restore drill. The restore must actually complete against the isolated target and pass the integrity checks before signing.


## Operator-run PostgreSQL restore drill

`integration/postgres_backup_restore_drill.py` provides an operator-invoked drill using the PostgreSQL client tools. It requires source and restore PostgreSQL URI DSNs with `sslmode=verify-full`, plus `pg_dump`, `pg_restore`, and psycopg. The restore database must be pre-created on a different PostgreSQL host/cluster from the source, have a different database name, and contain no user tables, views, materialized views, sequences, foreign tables, user-defined functions, custom types, or non-default user schemas.

The drill:

1. Creates a private temporary `.pgpass` file with restrictive permissions rather than placing DSNs/passwords in process arguments.
2. Probes the source and refuses to run if it has no user tables.
3. Refuses to restore into a non-empty target.
4. Runs custom-format `pg_dump`.
5. Executes a real `pg_restore --exit-on-error --single-transaction`; it never uses `--clean`, drops databases, or overwrites the source.
6. Re-probes the source after `pg_dump` and fails closed if the source table or row counts changed during the backup window.
7. Re-probes the restored database and requires both its user-table inventory and aggregate row count to match the stable source probes.

The result includes a SHA-256 checksum and restore counts, but deliberately reports `offsite_verified=false`, `kms_encryption_verified=false`, and `production_durable_claim_trusted=false`. The archive is a local drill artifact only. It is not uploaded or signed by the application. The operator pipeline must separately transfer it to immutable off-site storage with KMS encryption, verify retention, preserve logs, and have the external signing service issue the short-lived Ed25519 manifest only after all checks pass.

Do not point the restore DSN at a live application database. Use a dedicated disposable restore database with credentials scoped only to that database. The application runtime must not automatically execute this drill.


## Operator-run encrypted S3 publication

`integration/postgres_s3_backup_publisher.py` publishes an already-created PostgreSQL dump using the AWS SDK default credential chain (for example, a short-lived workload role); static AWS access keys are not accepted as constructor inputs or stored by this component. The operator must configure the bucket, a full KMS key ARN and an explicit retention period.

Before uploading, the publisher requires bucket versioning and S3 Object Lock to be enabled. The upload requests SSE-KMS, COMPLIANCE retention, and S3 SHA-256 transport checksums. It reads object metadata back and verifies the version ID, encryption algorithm, exact KMS key ARN, COMPLIANCE retention deadline and content length. It then downloads that exact immutable version and computes SHA-256 over the returned bytes locally. This full-content read-back is intentional: S3 SHA-256 checksums for multipart objects are composite checksums, not the direct SHA-256 of the complete archive. A mismatch fails closed. It returns an immutable version-specific S3 object reference.

This publisher is intentionally separate from the backup/restore drill: it does not connect to PostgreSQL, does not prove that the dump can be restored, does not create or sign the durability manifest, and always returns `production_durable_claim_trusted=false` and `manifest_signed=false`. The external controlled signing service must combine independently verified source identity, completed isolated restore/integrity evidence and the S3 publication receipt before issuing the Ed25519 manifest. Unit tests use a fake S3 client; they are not evidence of a real AWS upload.

AWS permissions must be scoped to the designated bucket and KMS key. The runtime application must not receive the backup publisher role or signing private key. Do not run this publisher until an operator has provisioned an Object Lock-enabled bucket, KMS key, role policy and retention policy.


### Combined operator sequence

`integration/postgres_offsite_backup_pipeline.py` composes the two operator steps in the required order: it first runs the complete local `pg_dump` plus actual isolated `pg_restore` drill, then uploads that exact archive to S3, and finally requires the S3-reported SHA-256 to match the restore-tested archive. It refuses to upload if restore fails and refuses to return combined success if the off-site checksum, KMS encryption or immutable retention checks fail.

The combined report records which evidence checks passed but still explicitly sets `production_durable_claim_trusted=false` and `manifest_signed=false`. A trusted external signer remains a separate required control. These components have automated mock tests only until an operator provisions AWS and a disposable PostgreSQL restore target and runs the sequence against real infrastructure.


### External AWS KMS Ed25519 signing boundary

`security/postgres_durability_kms_signer.py` adds the controlled-pipeline signing adapter. It accepts only a combined report where the actual restore drill, integrity checks, S3 upload, KMS encryption and COMPLIANCE retention are all explicitly true and where the restore-tested and uploaded SHA-256 values match. It derives the source host/database from a TLS `verify-full` DSN and refuses a restore target equal to the source database.

The signer requires an enabled AWS KMS asymmetric key with `KeySpec=ECC_NIST_EDWARDS25519`, `KeyUsage=SIGN_VERIFY`, and an exact `KeyMetadata.Arn` match to the configured expected signing-key ARN. Before signing, it independently reads the precise S3 `VersionId`, checks SSE-KMS key identity and COMPLIANCE retention, downloads that version, and recomputes the full-file SHA-256 against the restore-tested archive. The signer role therefore needs read-only `s3:GetObjectVersion` and `s3:GetObjectRetention` on the backup prefix; it still has no S3 write/delete or data-key permissions. It calls KMS `Sign` with `ED25519_SHA_512` and `MessageType=RAW`, verifies the returned signature locally against the KMS public key, and writes a short-lived manifest with mode 0600 using create-only semantics. The app receives only the raw public key and manifest; the KMS private key never leaves KMS. The signing role must be separate from the application role and restricted to the dedicated signing key.

The manifest signer is implemented and has mocked cryptographic integration tests, but it has not been run against an actual AWS KMS key. Creating/configuring the KMS key and IAM role, executing the real PostgreSQL + S3 + restore sequence, and independently verifying the issued manifest remain operational acceptance steps. Do not set `production_durable=true` merely because the signer code exists.
\n\nThe signer independently revalidates S3 object evidence, but the restore drill report is supplied by the controlled operator pipeline. Protect that pipeline execution identity and its logs; this software-only validation does not substitute for a real isolated restore run.\n

### Separate authenticated restore-drill identity

The isolated restore runner can attach a compact KMS-signed receipt to its successful drill report through `restore_attestor`. The receipt binds the backup ID and SHA-256, archive size, source/restored table inventory, restored row count, and the restore target identity. The attestor uses its own Ed25519 KMS key, distinct from the final durability-manifest signing key.

The final manifest signer requires `expected_restore_attestor_key_arn` and a KMS verification client. It checks the exact key ARN and key configuration, retrieves the public key from KMS, and verifies the signature over the canonical receipt before accepting the restore report. A changed report, receipt signed by another key, missing receipt, or incomplete table inventory fails closed. The final signer role is verify-only on the restore-attestor key; it cannot sign restore receipts. The restore-runner attestor role has no S3 permissions and cannot sign the final manifest.

The operator must configure the isolated runner to inject a `restore_attestor` callback that calls `sign_restore_drill_receipt_with_kms` using the dedicated restore-attestor workload role. The final signer must be configured with the exact expected restore-attestor key ARN and a KMS client authorized only for DescribeKey/GetPublicKey on that key. This is a software boundary; the trust still depends on protecting the restore-runner workload identity and ensuring the attestor callback is invoked only after the actual restore and inventory comparison.
