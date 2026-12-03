"""Concrete, injectable PostgreSQL/S3/KMS adapters for backup-restore drills.

These adapters perform real operations only when explicitly constructed by the
deployment host with approved clients, credentials and an isolated restore
target. Importing this module or running tests provisions no infrastructure.
"""
from __future__ import annotations

import base64
import hashlib
import os
import subprocess
import tempfile
import stat
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, quote, urlsplit

from security.postgres_backup_restore_orchestrator import (
    BackupArtifact,
    BackupRestoreOrchestrationError,
    DatabaseIdentity,
    IsolatedRestoreEvidence,
    StoredBackupEvidence,
)


CommandRunner = Callable[..., Any]
EnvironmentProvider = Callable[[DatabaseIdentity], Mapping[str, str]]
OffsiteVerifier = Callable[[str, str, str | None], bool]
IntegrityChecker = Callable[[DatabaseIdentity, Mapping[str, str]], bool]
SchemaVersionReader = Callable[[DatabaseIdentity, Mapping[str, str]], str]


def _run_checked(
    runner: CommandRunner,
    command: list[str],
    *,
    env: Mapping[str, str],
    timeout_seconds: int,
    operation: str,
) -> None:
    try:
        result = runner(
            command,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_seconds,
            check=False,
        )
    except Exception as exc:
        raise BackupRestoreOrchestrationError(f"{operation} could not be started") from exc
    if getattr(result, "returncode", None) != 0:
        # Never echo stdout/stderr: a driver or wrapper may include connection
        # details or secrets in diagnostic output.
        raise BackupRestoreOrchestrationError(
            f"{operation} failed with exit code {getattr(result, 'returncode', 'unknown')}"
        )


def _safe_environment(provider: EnvironmentProvider, identity: DatabaseIdentity) -> dict[str, str]:
    values = provider(identity)
    if not isinstance(values, Mapping):
        raise BackupRestoreOrchestrationError("database environment provider must return a mapping")
    if "PGPASSWORD" in values:
        raise BackupRestoreOrchestrationError(
            "PGPASSWORD is forbidden; use a short-lived PGPASSFILE or certificate-based authentication"
        )
    passfile = values.get("PGPASSFILE")
    if passfile is not None:
        if not isinstance(passfile, str):
            raise BackupRestoreOrchestrationError("PGPASSFILE must be a filesystem path")
        passfile_path = Path(passfile)
        if passfile_path.is_symlink() or not passfile_path.is_file():
            raise BackupRestoreOrchestrationError("PGPASSFILE must be an existing regular file")
        if os.name != "nt" and stat.S_IMODE(passfile_path.stat().st_mode) & 0o077:
            raise BackupRestoreOrchestrationError("PGPASSFILE permissions must be restricted to its owner")
    env = os.environ.copy()
    for key, value in values.items():
        if not isinstance(key, str) or not key.startswith("PG") or not isinstance(value, str):
            raise BackupRestoreOrchestrationError("database environment may contain only string PG* variables")
        env[key] = value
    return env


class SubprocessPostgreSQLDumpAdapter:
    """Runs pg_dump custom format without placing credentials in command args."""

    def __init__(
        self,
        environment_provider: EnvironmentProvider,
        *,
        executable: str = "pg_dump",
        runner: CommandRunner = subprocess.run,
        timeout_seconds: int = 3600,
    ) -> None:
        self._environment_provider = environment_provider
        self._executable = executable
        self._runner = runner
        self._timeout_seconds = timeout_seconds

    def dump(self, source: DatabaseIdentity, destination: Path) -> None:
        source.validate("source")
        if destination.exists() and destination.is_symlink():
            raise BackupRestoreOrchestrationError("pg_dump destination must not be a symlink")
        env = _safe_environment(self._environment_provider, source)
        command = [
            self._executable,
            "--format=custom",
            "--no-owner",
            "--no-acl",
            "--host", source.host,
            "--dbname", source.database,
            "--file", str(destination),
        ]
        _run_checked(
            self._runner, command, env=env,
            timeout_seconds=self._timeout_seconds, operation="pg_dump",
        )
        if not destination.is_file() or destination.is_symlink() or destination.stat().st_size <= 0:
            raise BackupRestoreOrchestrationError("pg_dump did not create a non-empty regular file")


class S3ObjectLockImmutableStoreAdapter:
    """Uploads a versioned KMS-encrypted COMPLIANCE object and reads it back."""

    def __init__(
        self,
        s3_client: Any,
        *,
        bucket: str,
        key_prefix: str,
        region: str,
        offsite_verifier: OffsiteVerifier,
        expected_bucket_owner: str | None = None,
    ) -> None:
        if not bucket or not key_prefix.strip("/") or not region:
            raise ValueError("bucket, key_prefix and region are required")
        if not callable(offsite_verifier):
            raise ValueError("an independent offsite verifier is required")
        self._s3 = s3_client
        self._bucket = bucket
        self._prefix = key_prefix.strip("/")
        self._region = region
        self._offsite_verifier = offsite_verifier
        self._expected_bucket_owner = expected_bucket_owner

    def upload_and_verify(
        self, artifact: BackupArtifact, *, kms_key_ref: str, retain_until: datetime
    ) -> StoredBackupEvidence:
        if not artifact.path.is_file() or artifact.path.is_symlink():
            raise BackupRestoreOrchestrationError("backup artifact is not a safe regular file")
        digest = hashlib.sha256()
        size = 0
        with artifact.path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                digest.update(chunk)
        if size != artifact.size or digest.hexdigest() != artifact.sha256:
            raise BackupRestoreOrchestrationError("backup artifact changed before S3 upload")

        key = f"{self._prefix}/{artifact.sha256}.dump"
        kwargs: dict[str, Any] = {
            "Bucket": self._bucket,
            "Key": key,
            "ServerSideEncryption": "aws:kms",
            "SSEKMSKeyId": kms_key_ref,
            "ObjectLockMode": "COMPLIANCE",
            "ObjectLockRetainUntilDate": retain_until,
            "Metadata": {"sha256": artifact.sha256},
        }
        if self._expected_bucket_owner:
            kwargs["ExpectedBucketOwner"] = self._expected_bucket_owner
        with artifact.path.open("rb") as stream:
            kwargs["Body"] = stream
            uploaded = self._s3.put_object(**kwargs)
        version_id = uploaded.get("VersionId")
        if not isinstance(version_id, str) or not version_id or version_id == "null":
            raise BackupRestoreOrchestrationError("S3 did not return an immutable object version")

        read_kwargs: dict[str, Any] = {
            "Bucket": self._bucket, "Key": key, "VersionId": version_id,
        }
        if self._expected_bucket_owner:
            read_kwargs["ExpectedBucketOwner"] = self._expected_bucket_owner
        head = self._s3.head_object(**read_kwargs)
        body_response = self._s3.get_object(**read_kwargs)
        body = body_response["Body"]
        read_digest = hashlib.sha256()
        read_size = 0
        try:
            while chunk := body.read(1024 * 1024):
                read_size += len(chunk)
                read_digest.update(chunk)
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
        if read_size != artifact.size or read_digest.hexdigest() != artifact.sha256:
            raise BackupRestoreOrchestrationError("S3 version read-back checksum mismatch")

        object_lock_mode = head.get("ObjectLockMode")
        retention_until_read = head.get("ObjectLockRetainUntilDate")
        kms_key_read = head.get("SSEKMSKeyId")
        encryption = head.get("ServerSideEncryption")
        metadata = head.get("Metadata") or {}
        offsite_verified = self._offsite_verifier(
            self._bucket, self._region, self._expected_bucket_owner
        ) is True
        return StoredBackupEvidence(
            object_ref=f"s3://{self._bucket}/{key}?versionId={quote(version_id, safe='')}",
            kms_key_ref=str(kms_key_read or ""),
            backup_sha256=read_digest.hexdigest(),
            offsite_verified=offsite_verified,
            immutable_retention_verified=(
                object_lock_mode == "COMPLIANCE"
                and isinstance(retention_until_read, datetime)
                and retention_until_read >= retain_until
            ),
            kms_encryption_verified=(
                encryption == "aws:kms"
                and kms_key_read == kms_key_ref
                and metadata.get("sha256") == artifact.sha256
            ),
            object_lock_mode=str(object_lock_mode or ""),
            retention_until=retention_until_read,
        )


class SubprocessPostgreSQLRestoreAdapter:
    """Downloads one exact S3 version, runs pg_restore and verifies the target."""

    def __init__(
        self,
        s3_client: Any,
        environment_provider: EnvironmentProvider,
        *,
        integrity_checker: IntegrityChecker,
        schema_version_reader: SchemaVersionReader,
        executable: str = "pg_restore",
        runner: CommandRunner = subprocess.run,
        timeout_seconds: int = 7200,
        clock: Callable[[], datetime] | None = None,
        expected_bucket_owner: str | None = None,
    ) -> None:
        if not callable(integrity_checker) or not callable(schema_version_reader):
            raise ValueError("target integrity and schema-version verifiers are required")
        self._s3 = s3_client
        self._environment_provider = environment_provider
        self._integrity_checker = integrity_checker
        self._schema_version_reader = schema_version_reader
        self._executable = executable
        self._runner = runner
        self._timeout_seconds = timeout_seconds
        self._clock = clock or (lambda: datetime.now().astimezone())
        self._expected_bucket_owner = expected_bucket_owner

    def restore_and_verify(
        self, object_ref: str, target: DatabaseIdentity, expected_sha256: str
    ) -> IsolatedRestoreEvidence:
        target.validate("restore target")
        parsed = urlsplit(object_ref)
        versions = parse_qs(parsed.query, keep_blank_values=True).get("versionId", [])
        key = parsed.path.lstrip("/")
        if (
            parsed.scheme != "s3" or not parsed.netloc or not key
            or len(versions) != 1 or not versions[0] or versions[0] == "null"
        ):
            raise BackupRestoreOrchestrationError("restore requires an exact versioned S3 object")
        if len(expected_sha256) != 64:
            raise BackupRestoreOrchestrationError("expected backup SHA-256 is malformed")

        kwargs: dict[str, Any] = {
            "Bucket": parsed.netloc, "Key": key, "VersionId": versions[0],
        }
        if self._expected_bucket_owner:
            kwargs["ExpectedBucketOwner"] = self._expected_bucket_owner
        response = self._s3.get_object(**kwargs)
        body = response["Body"]
        fd, filename = tempfile.mkstemp(prefix="controlador-restore-", suffix=".dump")
        path = Path(filename)
        digest = hashlib.sha256()
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as stream:
                while chunk := body.read(1024 * 1024):
                    digest.update(chunk)
                    stream.write(chunk)
                stream.flush()
                os.fsync(stream.fileno())
            close = getattr(body, "close", None)
            if callable(close):
                close()
            if digest.hexdigest() != expected_sha256:
                raise BackupRestoreOrchestrationError("downloaded S3 version checksum mismatch")

            env = _safe_environment(self._environment_provider, target)
            command = [
                self._executable,
                "--exit-on-error",
                "--no-owner",
                "--no-acl",
                "--host", target.host,
                "--dbname", target.database,
                str(path),
            ]
            _run_checked(
                self._runner, command, env=env,
                timeout_seconds=self._timeout_seconds, operation="pg_restore",
            )
            if self._integrity_checker(target, env) is not True:
                raise BackupRestoreOrchestrationError("isolated restore integrity check failed")
            schema_version = self._schema_version_reader(target, env)
            if not isinstance(schema_version, str) or not schema_version.strip():
                raise BackupRestoreOrchestrationError("restored schema version could not be verified")
            completed_at = self._clock()
            return IsolatedRestoreEvidence(
                target=target,
                completed_at=completed_at,
                pg_restore_verified=True,
                integrity_verified=True,
                isolated_restore_verified=True,
                schema_version=schema_version,
            )
        finally:
            path.unlink(missing_ok=True)


class KMSManifestSigner:
    """Uses AWS KMS asymmetric Ed25519 signing; private key never leaves KMS."""

    def __init__(self, kms_client: Any, *, key_arn: str) -> None:
        if not key_arn or not key_arn.startswith("arn:"):
            raise ValueError("a KMS signing key ARN is required")
        self._kms = kms_client
        self._key_arn = key_arn

    def sign_ed25519(self, canonical_payload: bytes) -> str:
        if not isinstance(canonical_payload, bytes) or not canonical_payload:
            raise BackupRestoreOrchestrationError("canonical manifest payload is required")
        if len(canonical_payload) > 4096:
            raise BackupRestoreOrchestrationError("manifest exceeds the KMS asymmetric signing limit")
        response = self._kms.sign(
            KeyId=self._key_arn,
            Message=canonical_payload,
            MessageType="RAW",
            SigningAlgorithm="EDDSA",
        )
        signature = response.get("Signature")
        if not isinstance(signature, (bytes, bytearray)) or not signature:
            raise BackupRestoreOrchestrationError("KMS did not return an Ed25519 signature")
        return base64.b64encode(bytes(signature)).decode("ascii")
