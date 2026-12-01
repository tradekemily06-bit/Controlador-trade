# AWS IAM preparation for PostgreSQL durability

This document is a configuration template only. It creates no AWS resources, roles, policies, keys, buckets, or costs. Replace every placeholder and have an AWS administrator review the trust relationship and account boundaries before use.

## Security boundaries

Use four separate workload identities:

1. **Backup publisher role** — used only by the operator-run S3 publisher. It can inspect the designated bucket, upload only under `postgresql/*`, and read back exact object versions/retention. It cannot change bucket configuration, delete objects, or sign manifests.
2. **Durability signer role** — used only by the external signing job after restore and S3 evidence validation. It can read the exact version of the designated backup object and its retention metadata, and can describe, retrieve the public key, and sign with one dedicated Ed25519 KMS key. It has no S3 write/delete access and cannot encrypt/decrypt backup objects directly.
3. **Restore-drill attestor role** — assumed only by the isolated restore runner after `pg_dump`, actual `pg_restore`, and inventory comparison succeed. It can sign the compact restore receipt with a dedicated Ed25519 KMS key. It has no S3 permissions and cannot sign the final durability manifest.
4. **Application runtime role** — receives no S3 backup write permissions and no KMS signing permissions. The application receives only the public verification key and signed manifest.

The PostgreSQL source backup identity and restore-target identity must also be separate database principals. Scope the source principal to the minimum read/backup privileges required by the selected PostgreSQL backup method, and scope the restore principal to the disposable restore database only.

## Placeholder values

- `<ACCOUNT_ID>`: AWS account ID.
- `<REGION>`: bucket and data-encryption KMS key region.
- `<BUCKET_NAME>`: dedicated Object Lock-enabled backup bucket.
- `<DATA_KEY_ID>`: full ARN of the symmetric KMS key used by S3 SSE-KMS.
- `<SIGNING_KEY_ID>`: full ARN of the asymmetric Ed25519 key for the final durability manifest.
- `<RESTORE_ATTESTOR_KEY_ID>`: full ARN of a different asymmetric Ed25519 key used only to authenticate isolated restore-drill receipts.
- `<RESTORE_ATTESTOR_ROLE_ARN>`: exact workload role ARN assumed only by the isolated restore runner.
- `<PUBLISHER_ROLE_ARN>` and `<SIGNER_ROLE_ARN>`: exact workload role ARNs.
- `<WORKLOAD_PRINCIPAL>`: exact OIDC provider or AWS service principal for the approved workload. Do not use a wildcard principal.

## Backup publisher identity policy

Attach this policy only to the dedicated publisher role. The object prefix is deliberately fixed to `postgresql/*`.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "InspectDedicatedBucketControls",
      "Effect": "Allow",
      "Action": [
        "s3:GetBucketVersioning",
        "s3:GetBucketObjectLockConfiguration"
      ],
      "Resource": "arn:aws:s3:::<BUCKET_NAME>"
    },
    {
      "Sid": "UploadAndReadBackPostgresBackupVersions",
      "Effect": "Allow",
      "Action": [
        "s3:PutObject",
        "s3:GetObjectVersion",
        "s3:GetObjectRetention",
        "s3:AbortMultipartUpload",
        "s3:ListMultipartUploadParts"
      ],
      "Resource": "arn:aws:s3:::<BUCKET_NAME>/postgresql/*"
    },
    {
      "Sid": "UseOnlyTheBackupDataKeyThroughS3",
      "Effect": "Allow",
      "Action": [
        "kms:GenerateDataKey",
        "kms:Decrypt"
      ],
      "Resource": "<DATA_KEY_ID>",
      "Condition": {
        "StringEquals": {
          "kms:ViaService": "s3.<REGION>.amazonaws.com"
        },
        "StringLike": {
          "kms:EncryptionContext:aws:s3:arn": [
            "arn:aws:s3:::<BUCKET_NAME>/postgresql/*",
            "arn:aws:s3:::<BUCKET_NAME>"
          ]
        }
      }
    }
  ]
}
```

The publisher calls bucket versioning/Object Lock inspection, uploads with COMPLIANCE retention and SSE-KMS, reads object metadata, and downloads the exact version to verify its full-file SHA-256. S3 multipart SSE-KMS operations require both `kms:GenerateDataKey` and `kms:Decrypt`; read-back also requires decrypt capability. The role deliberately has no `s3:DeleteObject`, `s3:PutBucketVersioning`, `s3:PutBucketObjectLockConfiguration`, `s3:PutObjectLegalHold`, `s3:BypassGovernanceRetention`, or KMS key-administration permissions.

Review the encryption-context condition against the actual S3 Bucket Key setting. If Bucket Keys are enabled, S3 may use the bucket ARN as the encryption context; if disabled, object ARNs are used. Do not broaden the condition without confirming the actual request context.

## Signer identity policy

Attach this policy only to the separate signer role. The signing key must be asymmetric with `KeySpec=ECC_NIST_EDWARDS25519` and `KeyUsage=SIGN_VERIFY`.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ReadExactBackupVersionsAndRetention",
      "Effect": "Allow",
      "Action": [
        "s3:GetObjectVersion",
        "s3:GetObjectRetention"
      ],
      "Resource": "arn:aws:s3:::<BUCKET_NAME>/postgresql/*"
    },
    {
      "Sid": "VerifySeparateRestoreDrillReceipts",
      "Effect": "Allow",
      "Action": ["kms:DescribeKey", "kms:GetPublicKey"],
      "Resource": "<RESTORE_ATTESTOR_KEY_ID>"
    },
    {
      "Sid": "DecryptOnlyThroughS3ForEvidenceReadback",
      "Effect": "Allow",
      "Action": "kms:Decrypt",
      "Resource": "<DATA_KEY_ID>",
      "Condition": {
        "StringEquals": {
          "kms:ViaService": "s3.<REGION>.amazonaws.com"
        },
        "StringLike": {
          "kms:EncryptionContext:aws:s3:arn": [
            "arn:aws:s3:::<BUCKET_NAME>/postgresql/*",
            "arn:aws:s3:::<BUCKET_NAME>"
          ]
        }
      }
    },
    {
      "Sid": "InspectFinalManifestSigningKey",
      "Effect": "Allow",
      "Action": ["kms:DescribeKey", "kms:GetPublicKey"],
      "Resource": "<SIGNING_KEY_ID>"
    },
    {
      "Sid": "SignDurabilityEvidenceWithOneEd25519Key",
      "Effect": "Allow",
      "Action": "kms:Sign",
      "Resource": "<SIGNING_KEY_ID>",
      "Condition": {"StringEquals": {"kms:SigningAlgorithm": "ED25519_SHA_512"}}
    }
  ]
}
```

The final signer first verifies the restore report signature with the separately pinned restore-attestor KMS key; altered report fields, an unexpected key ARN, invalid signatures or incomplete inventory fail closed. The final signer uses `MessageType=RAW` with `ED25519_SHA_512` for the final manifest. Before signing, it independently calls `HeadObject`, `GetObjectRetention`, and `GetObject` for the exact `VersionId`, hashes the downloaded bytes, and compares the actual KMS key ARN, COMPLIANCE retention, size and SHA-256 with the restore-tested archive. The role receives only `s3:GetObjectVersion` and `s3:GetObjectRetention` on `postgresql/*`, plus `kms:Decrypt` on the one data key only through S3 and only with the bucket/prefix encryption context, because S3 must decrypt the exact version for read-back. Do not grant S3 write/delete, `kms:GenerateDataKey`, or IAM administration. Confirm the actual Bucket Key encryption context before deployment. The restore-drill result is still supplied by the controlled operator pipeline and must be protected by that pipeline’s execution boundary.


## Restore-drill attestor identity policy

Attach this policy only to the isolated restore runner after it has completed the actual restore and inventory comparison. The restore-attestor key must be a different KMS key from the final manifest signing key.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "SignOnlyRestoreDrillReceipts",
      "Effect": "Allow",
      "Action": ["kms:DescribeKey", "kms:GetPublicKey"],
      "Resource": "<RESTORE_ATTESTOR_KEY_ID>"
    },
    {
      "Sid": "SignOnlyRestoreDrillReceiptsWithEd25519",
      "Effect": "Allow",
      "Action": "kms:Sign",
      "Resource": "<RESTORE_ATTESTOR_KEY_ID>",
      "Condition": {"StringEquals": {"kms:SigningAlgorithm": "ED25519_SHA_512"}}
    }
  ]
}
```

The restore runner invokes `sign_restore_drill_receipt_with_kms` only after a successful drill. The receipt signs a canonical, bounded set of fields: backup ID, SHA-256, archive size, source/restored table counts, restored row count, restore target database/host, provider and success status. The final signer independently checks the receipt signature against the separately configured restore-attestor key ARN and its KMS public key. The restore-attestor role has no S3 permissions and cannot sign the final durability manifest.

The final signer role also receives `kms:DescribeKey` and `kms:GetPublicKey` on the exact restore-attestor key ARN so it can verify receipts, but it must not have `kms:Sign` on that key. Keep its existing final-manifest `kms:Sign` permission scoped only to `<SIGNING_KEY_ID>`.

## Key policies and trust policies

The identity policies above are not sufficient by themselves if the KMS key policy does not authorize the roles. Add only the publisher role to the symmetric data key policy for the required data-key/decrypt operations. Add the final signer role to the final-manifest key for Describe/GetPublicKey/Sign, and to the restore-attestor key for Describe/GetPublicKey only. Add the restore-attestor role to the restore-attestor key for Describe/GetPublicKey/Sign. Never grant the final signer role Sign on the restore-attestor key, or the restore-attestor role Sign on the final-manifest key. Preserve approved key-administration principals separately. Never grant the application runtime role permission to sign.

The role trust policy must name the exact workload principal and constrain the approved OIDC issuer, audience, and repository/environment subject (or the exact AWS service and source ARN for a service role). The exact values depend on where the operator pipeline will run and are intentionally not guessed here. Do not use `Principal: "*"`, broad `sts:AssumeRole` trust, or long-lived access keys.

## Isolated restore-runner OIDC trust boundary

For a GitHub Actions implementation, use a dedicated GitHub Environment named `postgres-restore-drill` and make the AWS restore-attestor role trust only that environment subject. The following is a template for the role trust policy; it is not an active AWS policy and does not create the environment or role.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "TrustOnlyProtectedRestoreDrillEnvironment",
      "Effect": "Allow",
      "Principal": {
        "Federated": "arn:aws:iam::<ACCOUNT_ID>:oidc-provider/token.actions.githubusercontent.com"
      },
      "Action": "sts:AssumeRoleWithWebIdentity",
      "Condition": {
        "StringEquals": {
          "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
          "token.actions.githubusercontent.com:sub": "repo:tradekemily06-bit/Controlador-trade:environment:postgres-restore-drill"
        }
      }
    }
  ]
}
```

Before trusting this subject, configure the GitHub Environment so that:
- only the protected restore workflow and approved protected branch can deploy to it;
- required reviewers are enabled, self-review is disabled, and bypass is disabled where available;
- the job uses a fresh, isolated runner with no application runtime credentials and no general-purpose deployment permissions;
- the job obtains only the restore-attestor role through short-lived OIDC credentials, and the role session is limited to the restore drill;
- the signing step runs only after the runner itself has completed `pg_dump`, the isolated `pg_restore`, and the full inventory comparison;
- the runner is destroyed after the job and does not persist database credentials, archives, or KMS session material.

Do not use a pull-request-controlled workflow as the trusted restore signer. Protect the workflow file and its referenced scripts with branch protection and review. If the restore drill is hosted outside GitHub Actions, replace the OIDC provider and exact subject with that workload's dedicated identity and source restrictions; do not reuse the example principal.

This boundary is a prerequisite, not proof that it has been deployed. The KMS signature authenticates the receipt and key identity; it does not independently observe PostgreSQL. The trustworthiness of the receipt still depends on the isolated runner and its protected execution path.

## Provisioning and acceptance checklist

- [ ] Dedicated general-purpose S3 bucket created with Object Lock enabled at creation time and versioning enabled.
- [ ] Bucket default encryption and the publisher's explicit SSE-KMS key agree.
- [ ] Retention duration approved; COMPLIANCE retention is irreversible for the retained period.
- [ ] Publisher role trust and identity policy reviewed; no delete, bucket-admin, key-admin, or signing privileges.
- [ ] Symmetric data key enabled; key policy permits only the publisher workload for S3 data-key/decrypt operations.
- [ ] Separate Ed25519 final-manifest signing key enabled; only final signer workload can sign.
- [ ] Different Ed25519 restore-attestor key enabled; only isolated restore runner can sign restore receipts; final signer has verify-only permissions.
- [ ] Signer role has only read access to exact backup versions/retention, cannot write or delete S3 backups, and publisher role cannot sign manifests.
- [ ] Separate disposable PostgreSQL restore host/cluster exists, with distinct database and credentials.
- [ ] Source and restore DSNs use `sslmode=verify-full`; CA roots and network routes are verified.
- [ ] Real drill completes `pg_dump`, actual `pg_restore`, and integrity comparison before S3 upload.
- [ ] Exact uploaded S3 version is read back and verified for bytes, KMS key, version ID, and COMPLIANCE retention.
- [ ] External signer creates a short-lived manifest; application verifier independently validates signature, database identity, expiry, and evidence fields.
- [ ] Only after all above pass may readiness report `production_durable=true`.

## Operational cautions

Object Lock COMPLIANCE cannot be shortened or bypassed for the protected version during its retention period. Confirm retention, legal, residency, and cost requirements before provisioning. Do not test against production data until access, data minimization, restore isolation, and deletion obligations are approved.

No resources have been provisioned and no live AWS/PostgreSQL operation is implied by this template.

## Official AWS references

- [S3 API permissions](https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-with-s3-policy-actions.html)
- [S3 Object Lock](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock.html)
- [Object Lock permissions and retention visibility](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock-managing.html)
- [S3 multipart upload and KMS permissions](https://docs.aws.amazon.com/AmazonS3/latest/userguide/mpuoverview.html)
- [KMS Ed25519 key specifications](https://docs.aws.amazon.com/kms/latest/developerguide/symm-asymm-choose-key-spec.html)
- [KMS Sign API](https://docs.aws.amazon.com/kms/latest/APIReference/API_Sign.html)
