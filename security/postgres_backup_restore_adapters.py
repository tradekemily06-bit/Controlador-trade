"""Concrete PostgreSQL, S3 Object Lock and AWS KMS adapters.

The adapters perform provider operations but never provision resources or choose
credentials. Credentials and connection settings are injected by the deployment.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, urlsplit
import base64

from security.postgres_backup_restore_orchestrator import (
    BackupArtifact,
    BackupRestoreOrchestrationError,
    DatabaseIdentity,
    DatabaseSecurityEvidence,
    IsolatedRestoreEvidence,
    StoredBackupEvidence,
)


def _is_windows() -> bool:
    return os.name == "nt"


def _checked_pg_environment(
    identity: DatabaseIdentity,
    resolver: Callable[[DatabaseIdentity], Mapping[str, str]],
    *,
    passfile_acl_verifier: Callable[[Path], bool] | None = None,
) -> dict[str, str]:
    identity.validate("PostgreSQL")
    values = dict(resolver(identity))
    if "PGPASSWORD" in values:
        raise BackupRestoreOrchestrationError("database passwords must be supplied only through a restricted PGPASSFILE")
    allowed_environment = {
        "PGHOST", "PGDATABASE", "PGSSLMODE", "PGSSLROOTCERT", "PGPASSFILE",
        "PGUSER", "PGPORT", "PGAPPNAME", "PGCONNECT_TIMEOUT",
    }
    unsupported = set(values) - allowed_environment
    if unsupported:
        raise BackupRestoreOrchestrationError(
            "PostgreSQL resolver returned unsupported environment keys: " + ", ".join(sorted(unsupported))
        )
    if values.get("PGHOST") != identity.host or values.get("PGDATABASE") != identity.database:
        raise BackupRestoreOrchestrationError("PostgreSQL credential resolver returned a different database")
    if values.get("PGSSLMODE") != "verify-full":
        raise BackupRestoreOrchestrationError("PostgreSQL connections must use sslmode=verify-full")
    root_cert = values.get("PGSSLROOTCERT")
    if not root_cert or not Path(root_cert).is_file() or Path(root_cert).is_symlink():
        raise BackupRestoreOrchestrationError("a trusted PostgreSQL TLS root certificate is required")
    passfile = values.get("PGPASSFILE")
    if not passfile:
        raise BackupRestoreOrchestrationError("PGPASSFILE must be injected; passwords are never command arguments")
    pass_path = Path(passfile)
    if pass_path.is_symlink() or not pass_path.is_file():
        raise BackupRestoreOrchestrationError("PostgreSQL passfile is unavailable or unsafe")
    if _is_windows():
        if not callable(passfile_acl_verifier):
            raise BackupRestoreOrchestrationError(
                "Windows PostgreSQL passfile requires a host-provided restrictive ACL verifier"
            )
        try:
            acl_is_restricted = passfile_acl_verifier(pass_path)
        except Exception as exc:
            raise BackupRestoreOrchestrationError("Windows PostgreSQL passfile ACL verification failed") from exc
        if acl_is_restricted is not True:
            raise BackupRestoreOrchestrationError(
                "Windows PostgreSQL passfile ACL must restrict access to the approved service identity"
            )
    elif pass_path.stat().st_mode & 0o077:
        raise BackupRestoreOrchestrationError("PostgreSQL passfile permissions must be 0600 or stricter")
    minimal_environment = {
        "PATH": os.environ.get("PATH", ""),
        "LANG": os.environ.get("LANG", "C"),
        "LC_ALL": os.environ.get("LC_ALL", "C"),
    }
    if os.name == "nt":
        for name in ("SYSTEMROOT", "COMSPEC", "TEMP", "TMP"):
            if name in os.environ:
                minimal_environment[name] = os.environ[name]
    return {**minimal_environment, **values}


def _run_command(
    args: list[str],
    *,
    env: Mapping[str, str],
    timeout_seconds: int,
    runner: Callable[..., Any],
) -> None:
    result = runner(
        args,
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )
    if getattr(result, "returncode", 1) != 0:
        # Do not include stdout/stderr: client tools may echo sensitive connection data.
        raise BackupRestoreOrchestrationError(f"{Path(args[0]).name} failed with exit code {result.returncode}")


class SubprocessPostgreSQLDumpAdapter:
    """Run pg_dump custom format using injected libpq environment credentials."""

    def __init__(
        self,
        environment_resolver: Callable[[DatabaseIdentity], Mapping[str, str]],
        *,
        executable: str = "pg_dump",
        timeout_seconds: int = 7200,
        runner: Callable[..., Any] = subprocess.run,
        passfile_acl_verifier: Callable[[Path], bool] | None = None,
    ) -> None:
        if not callable(environment_resolver):
            raise ValueError("PostgreSQL environment resolver is required")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or timeout_seconds < 1:
            raise ValueError("timeout_seconds must be a positive integer")
        self.environment_resolver = environment_resolver
        self.executable = shutil.which(executable) or executable
        self.timeout_seconds = timeout_seconds
        self.runner = runner
        self.passfile_acl_verifier = passfile_acl_verifier

    def dump(self, source: DatabaseIdentity, destination: Path) -> None:
        env = _checked_pg_environment(
            source, self.environment_resolver, passfile_acl_verifier=self.passfile_acl_verifier
        )
        destination = Path(destination)
        if destination.exists() and destination.is_symlink():
            raise BackupRestoreOrchestrationError("pg_dump destination must not be a symlink")
        args = [
            self.executable, "--format=custom", "--no-owner", "--no-acl",
            "--host", source.host, "--dbname", source.database,
            "--file", str(destination),
        ]
        _run_command(args, env=env, timeout_seconds=self.timeout_seconds, runner=self.runner)
        if not destination.is_file() or destination.stat().st_size <= 0:
            raise BackupRestoreOrchestrationError("pg_dump did not create a non-empty dump")


class S3ObjectLockKMSAdapter:
    """Upload an exact version with COMPLIANCE retention and verify it by read-back."""

    def __init__(self, s3_client: Any, *, bucket: str, key_prefix: str, source_region: str) -> None:
        if not bucket or not key_prefix or key_prefix.startswith("/") or ".." in Path(key_prefix).parts:
            raise ValueError("a bucket and safe object prefix are required")
        for method in ("get_bucket_versioning", "head_bucket", "get_object_lock_configuration", "put_object", "head_object", "get_object"):
            if not callable(getattr(s3_client, method, None)):
                raise TypeError(f"S3 client must implement {method}")
        if not isinstance(source_region, str) or not source_region.strip():
            raise ValueError("the PostgreSQL source region is required to prove offsite storage")
        self.client = s3_client
        self.source_region = source_region
        self.bucket = bucket
        self.key_prefix = key_prefix.rstrip("/")

    @staticmethod
    def _digest(stream: Any) -> str:
        digest = hashlib.sha256()
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        return digest.hexdigest()

    def upload_and_verify(
        self,
        artifact: BackupArtifact,
        *,
        kms_key_ref: str,
        retain_until: datetime,
    ) -> StoredBackupEvidence:
        if not Path(artifact.path).is_file() or Path(artifact.path).is_symlink():
            raise BackupRestoreOrchestrationError("backup artifact is unavailable or unsafe")
        if not kms_key_ref.startswith("arn:"):
            raise BackupRestoreOrchestrationError("a full KMS key ARN is required")
        bucket_head = self.client.head_bucket(Bucket=self.bucket)
        response_headers = bucket_head.get("ResponseMetadata", {}).get("HTTPHeaders", {})
        location = next((value for key, value in response_headers.items() if str(key).lower() == "x-amz-bucket-region"), None)
        if not isinstance(location, str) or not location.strip():
            raise BackupRestoreOrchestrationError("S3 HeadBucket did not return the bucket region")
        bucket_region = location.strip().lower()
        if bucket_region == self.source_region.strip().lower():
            raise BackupRestoreOrchestrationError("S3 backup bucket must be in a different region from the PostgreSQL source")
        arn_parts = kms_key_ref.split(":")
        if (
            len(arn_parts) != 6
            or arn_parts[0] != "arn"
            or arn_parts[2] != "kms"
            or not arn_parts[3]
            or not arn_parts[5].startswith("key/")
        ):
            raise BackupRestoreOrchestrationError("SSE-KMS encryption requires a full regional KMS key ARN")
        if arn_parts[3].lower() != bucket_region:
            raise BackupRestoreOrchestrationError("SSE-KMS encryption key must be in the same region as the S3 bucket")
        versioning = self.client.get_bucket_versioning(Bucket=self.bucket)
        if versioning.get("Status") != "Enabled":
            raise BackupRestoreOrchestrationError("S3 bucket versioning must be enabled")
        lock = self.client.get_object_lock_configuration(Bucket=self.bucket)
        if lock.get("ObjectLockConfiguration", {}).get("ObjectLockEnabled") != "Enabled":
            raise BackupRestoreOrchestrationError("S3 Object Lock must be enabled on the bucket")
        key = f"{self.key_prefix}/{artifact.sha256}.dump"
        with Path(artifact.path).open("rb") as body:
            response = self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=body,
                ContentLength=artifact.size,
                IfNoneMatch="*",
                Metadata={"sha256": artifact.sha256},
                ServerSideEncryption="aws:kms",
                SSEKMSKeyId=kms_key_ref,
                ObjectLockMode="COMPLIANCE",
                ObjectLockRetainUntilDate=retain_until,
            )
        version_id = response.get("VersionId")
        if not isinstance(version_id, str) or not version_id or version_id == "null":
            raise BackupRestoreOrchestrationError("S3 did not return a non-null object version")
        head = self.client.head_object(Bucket=self.bucket, Key=key, VersionId=version_id)
        if (
            head.get("VersionId") != version_id
            or head.get("ServerSideEncryption") != "aws:kms"
            or head.get("SSEKMSKeyId") != kms_key_ref
            or head.get("ObjectLockMode") != "COMPLIANCE"
            or head.get("Metadata", {}).get("sha256") != artifact.sha256
            or head.get("ContentLength") != artifact.size
        ):
            raise BackupRestoreOrchestrationError("S3 object metadata read-back did not match the uploaded artifact")
        actual_retention = head.get("ObjectLockRetainUntilDate")
        if not isinstance(actual_retention, datetime) or actual_retention.tzinfo is None:
            raise BackupRestoreOrchestrationError("S3 did not return a timezone-aware COMPLIANCE retention date")
        if actual_retention < retain_until:
            raise BackupRestoreOrchestrationError("S3 COMPLIANCE retention is shorter than requested")
        downloaded = self.client.get_object(Bucket=self.bucket, Key=key, VersionId=version_id)
        body_stream = downloaded.get("Body")
        if body_stream is None:
            raise BackupRestoreOrchestrationError("S3 exact-version read-back returned no body")
        try:
            actual_digest = self._digest(body_stream)
        finally:
            close = getattr(body_stream, "close", None)
            if callable(close):
                close()
        if actual_digest != artifact.sha256:
            raise BackupRestoreOrchestrationError("S3 exact-version content checksum mismatch")
        return StoredBackupEvidence(
            object_ref=f"s3://{self.bucket}/{key}?versionId={version_id}",
            kms_key_ref=kms_key_ref,
            backup_sha256=actual_digest,
            offsite_verified=True,
            immutable_retention_verified=True,
            kms_encryption_verified=True,
            object_lock_mode="COMPLIANCE",
            retention_until=actual_retention,
        )


class S3IsolatedPostgreSQLRestoreAdapter:
    """Restore an exact S3 object version into an injected isolated PostgreSQL target.

    The deployment must provide application-specific integrity and schema checks.
    Merely completing pg_restore is deliberately not treated as an integrity proof.
    """

    def __init__(
        self,
        s3_client: Any,
        environment_resolver: Callable[[DatabaseIdentity], Mapping[str, str]],
        *,
        integrity_verifier: Callable[[Any, str], bool],
        schema_version_provider: Callable[[Any], str],
        database_evidence_provider: Callable[[DatabaseIdentity], Mapping[str, str]],
        executable: str = "pg_restore",
        timeout_seconds: int = 7200,
        runner: Callable[..., Any] = subprocess.run,
        clock: Callable[[], datetime] | None = None,
        passfile_acl_verifier: Callable[[Path], bool] | None = None,
    ) -> None:
        if not callable(environment_resolver):
            raise ValueError("PostgreSQL environment resolver is required")
        if not callable(integrity_verifier) or not callable(schema_version_provider):
            raise ValueError("database integrity and schema-version verifiers are mandatory")
        if not callable(database_evidence_provider):
            raise ValueError("live PostgreSQL cluster and security-inventory evidence provider is mandatory")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or timeout_seconds < 1:
            raise ValueError("timeout_seconds must be a positive integer")
        self.client = s3_client
        self.environment_resolver = environment_resolver
        self.integrity_verifier = integrity_verifier
        self.schema_version_provider = schema_version_provider
        self.database_evidence_provider = database_evidence_provider
        self.executable = shutil.which(executable) or executable
        self.timeout_seconds = timeout_seconds
        self.runner = runner
        self.clock = clock or (lambda: datetime.now().astimezone())
        self.passfile_acl_verifier = passfile_acl_verifier

    def capture_source_evidence(self, source: DatabaseIdentity) -> DatabaseSecurityEvidence:
        """Capture source cluster identity and RLS/security inventory before pg_dump."""
        source.validate("source")
        evidence = self.database_evidence_provider(source)
        if not isinstance(evidence, Mapping):
            raise BackupRestoreOrchestrationError("source database evidence provider returned an invalid result")
        system_identifier = evidence.get("system_identifier")
        inventory_digest = evidence.get("security_inventory_sha256")
        if (
            isinstance(system_identifier, bool)
            or not isinstance(system_identifier, (str, int))
            or not str(system_identifier).isdigit()
            or int(system_identifier) <= 0
            or not isinstance(inventory_digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", inventory_digest)
        ):
            raise BackupRestoreOrchestrationError("source database cluster/security inventory evidence is invalid")
        return DatabaseSecurityEvidence(
            system_identifier=str(int(system_identifier)),
            security_inventory_sha256=inventory_digest,
        )

    def restore_and_verify(
        self,
        object_ref: str,
        target: DatabaseIdentity,
        expected_sha256: str,
        *,
        source_evidence: DatabaseSecurityEvidence,
    ) -> IsolatedRestoreEvidence:
        parsed = urlsplit(object_ref)
        versions = parse_qs(parsed.query, keep_blank_values=True).get("versionId", [])
        if parsed.scheme != "s3" or not parsed.netloc or not parsed.path.lstrip("/") or len(versions) != 1 or not versions[0] or versions[0] == "null":
            raise BackupRestoreOrchestrationError("restore requires an exact non-null S3 object version")
        env = _checked_pg_environment(
            target, self.environment_resolver, passfile_acl_verifier=self.passfile_acl_verifier
        )
        response = self.client.get_object(
            Bucket=parsed.netloc, Key=parsed.path.lstrip("/"), VersionId=versions[0]
        )
        body = response.get("Body")
        if body is None:
            raise BackupRestoreOrchestrationError("S3 restore source has no body")
        fd, filename = tempfile.mkstemp(prefix="controlador-restore-", suffix=".dump")
        os.close(fd)
        dump_path = Path(filename)
        try:
            digest = hashlib.sha256()
            with dump_path.open("wb") as output:
                while True:
                    chunk = body.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            if digest.hexdigest() != expected_sha256:
                raise BackupRestoreOrchestrationError("downloaded S3 version checksum does not match the manifest")
            args = [
                self.executable, "--exit-on-error", "--single-transaction", "--no-owner", "--no-acl",
                "--host", target.host, "--dbname", target.database, str(dump_path),
            ]
            _run_command(args, env=env, timeout_seconds=self.timeout_seconds, runner=self.runner)
            import psycopg
            connection_kwargs = {
                "host": target.host,
                "dbname": target.database,
                "user": env.get("PGUSER"),
                "port": env.get("PGPORT"),
                "passfile": env["PGPASSFILE"],
                "sslmode": env["PGSSLMODE"],
                "sslrootcert": env["PGSSLROOTCERT"],
            }
            connection_kwargs = {key: value for key, value in connection_kwargs.items() if value is not None}
            with psycopg.connect(**connection_kwargs) as connection:
                connection.execute("SELECT 1").fetchone()
                if self.integrity_verifier(connection, expected_sha256) is not True:
                    raise BackupRestoreOrchestrationError("restored database integrity verification failed")
                schema_version = self.schema_version_provider(connection)
            if not isinstance(schema_version, str) or not schema_version.strip():
                raise BackupRestoreOrchestrationError("restored database schema version is unavailable")
            completed = self.clock()
            if completed.tzinfo is None or completed.utcoffset() is None:
                raise BackupRestoreOrchestrationError("restore clock must be timezone-aware")
            restored_evidence = self.database_evidence_provider(target)
            if not isinstance(restored_evidence, Mapping):
                raise BackupRestoreOrchestrationError("restored database evidence provider returned an invalid result")
            restore_system_identifier = restored_evidence.get("system_identifier")
            restored_inventory_digest = restored_evidence.get("security_inventory_sha256")
            if (
                isinstance(restore_system_identifier, bool)
                or not isinstance(restore_system_identifier, (str, int))
                or not str(restore_system_identifier).isdigit()
                or int(restore_system_identifier) <= 0
                or not isinstance(restored_inventory_digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", restored_inventory_digest)
            ):
                raise BackupRestoreOrchestrationError("restored database cluster/security inventory evidence is invalid")
            if (
                not isinstance(source_evidence, DatabaseSecurityEvidence)
                or not source_evidence.system_identifier.isdigit()
                or int(source_evidence.system_identifier) <= 0
                or not re.fullmatch(r"[0-9a-f]{64}", source_evidence.security_inventory_sha256)
            ):
                raise BackupRestoreOrchestrationError("source database security evidence is invalid")
            return IsolatedRestoreEvidence(
                target=target,
                completed_at=completed,
                pg_restore_verified=True,
                integrity_verified=True,
                isolated_restore_verified=True,
                schema_version=schema_version,
                source_system_identifier=source_evidence.system_identifier,
                restore_system_identifier=str(int(restore_system_identifier)),
                source_security_inventory_sha256=source_evidence.security_inventory_sha256,
                restored_security_inventory_sha256=restored_inventory_digest,
            )
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
            dump_path.unlink(missing_ok=True)


class AWSKMSManifestSigner:
    """Ed25519 signer backed by AWS KMS; private key material never leaves KMS."""

    def __init__(self, kms_client: Any, *, key_arn: str) -> None:
        if not isinstance(key_arn, str) or not key_arn.startswith("arn:"):
            raise ValueError("a full AWS KMS signing key ARN is required")
        if not callable(getattr(kms_client, "sign", None)):
            raise TypeError("KMS client must implement sign")
        self.client = kms_client
        self.key_arn = key_arn

    def sign_ed25519(self, canonical_payload: bytes) -> str:
        if not isinstance(canonical_payload, bytes) or not canonical_payload:
            raise ValueError("canonical signing payload must be non-empty bytes")
        response = self.client.sign(
            KeyId=self.key_arn,
            Message=canonical_payload,
            MessageType="RAW",
            SigningAlgorithm="ED25519_SHA_512",
        )
        signature = response.get("Signature")
        if not isinstance(signature, (bytes, bytearray)) or len(signature) != 64:
            raise BackupRestoreOrchestrationError("KMS did not return a valid Ed25519 signature")
        return base64.b64encode(bytes(signature)).decode("ascii")
