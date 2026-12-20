from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from security.postgres_connection_factory import (
    EnvironmentPostgresConnectionFactory,
    PostgresConnectionConfigurationError,
)


class EnvironmentPostgresConnectionFactoryTests(unittest.TestCase):
    def test_requires_verified_tls_and_explicit_shared_database_attestation(self):
        with self.assertRaises(PostgresConnectionConfigurationError):
            EnvironmentPostgresConnectionFactory(
                "host=db.example dbname=controlador user=app sslmode=require",
                shared_database=True,
            )
        with self.assertRaises(PostgresConnectionConfigurationError):
            EnvironmentPostgresConnectionFactory(
                "host=db.example dbname=controlador user=app sslmode=verify-full",
                shared_database=False,
            )
        factory = EnvironmentPostgresConnectionFactory(
            "host=db.example dbname=controlador user=app password=do-not-print sslmode=verify-full",
            shared_database=True,
        )
        self.assertTrue(factory.shared_database)
        self.assertFalse(factory.production_durable)
        self.assertFalse(factory.backup_restore_verified)
        self.assertNotIn("do-not-print", repr(factory))

    def test_environment_factory_requires_dsn_and_shared_database_flag(self):
        with patch.dict("os.environ", {
            "CONTROLADOR_POSTGRES_DSN": "host=db.example dbname=controlador user=app sslmode=verify-full",
            "CONTROLADOR_POSTGRES_SHARED_DATABASE": "1",
            "CONTROLADOR_POSTGRES_CONNECT_TIMEOUT": "5",
        }, clear=True):
            factory = EnvironmentPostgresConnectionFactory.from_environment()
            self.assertTrue(factory.shared_database)
            self.assertFalse(factory.schema_migrations_allowed)
        with patch.dict("os.environ", {
            "CONTROLADOR_POSTGRES_DSN": "host=db.example dbname=controlador user=app sslmode=verify-full",
        }, clear=True):
            with self.assertRaises(PostgresConnectionConfigurationError):
                EnvironmentPostgresConnectionFactory.from_environment()

    def test_loads_signed_restore_envelope_and_public_key_from_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            proof_path = Path(directory) / "restore-proof.json"
            envelope = {
                "payload": {"attestation_id": "restore-001"},
                "signature": base64.b64encode(b"signature").decode("ascii"),
            }
            proof_path.write_text(json.dumps(envelope), encoding="utf-8")
            public_key = base64.b64encode(b"k" * 32).decode("ascii")
            with patch.dict("os.environ", {
                "CONTROLADOR_POSTGRES_DSN": "host=db.example dbname=controlador user=app sslmode=verify-full",
                "CONTROLADOR_POSTGRES_SHARED_DATABASE": "1",
                "CONTROLADOR_POSTGRES_BACKUP_RESTORE_ATTESTATION_FILE": str(proof_path),
                "CONTROLADOR_POSTGRES_BACKUP_RESTORE_PUBLIC_KEY_ID": "backup-key-v1",
                "CONTROLADOR_POSTGRES_BACKUP_RESTORE_PUBLIC_KEY_B64": public_key,
            }, clear=True):
                factory = EnvironmentPostgresConnectionFactory.from_environment()
            self.assertEqual(factory.backup_restore_attestation, envelope)
            self.assertEqual(
                factory.backup_restore_public_keys,
                {"backup-key-v1": b"k" * 32},
            )

    def test_incomplete_restore_proof_configuration_fails_closed(self):
        with patch.dict("os.environ", {
            "CONTROLADOR_POSTGRES_DSN": "host=db.example dbname=controlador user=app sslmode=verify-full",
            "CONTROLADOR_POSTGRES_SHARED_DATABASE": "1",
            "CONTROLADOR_POSTGRES_BACKUP_RESTORE_ATTESTATION_FILE": "/tmp/not-read.json",
            "CONTROLADOR_POSTGRES_BACKUP_RESTORE_PUBLIC_KEY_ID": "backup-key-v1",
        }, clear=True):
            factory = EnvironmentPostgresConnectionFactory.from_environment()
        self.assertIsNone(factory.backup_restore_attestation)
        self.assertEqual(
            factory.durability_attestation_error,
            "IncompleteBackupRestoreProofConfiguration",
        )

    def test_rejects_invalid_application_name_and_timeout(self):
        with self.assertRaises(PostgresConnectionConfigurationError):
            EnvironmentPostgresConnectionFactory(
                "host=db.example dbname=controlador user=app sslmode=verify-full",
                shared_database=True,
                application_name="unsafe name",
            )
        with self.assertRaises(PostgresConnectionConfigurationError):
            EnvironmentPostgresConnectionFactory(
                "host=db.example dbname=controlador user=app sslmode=verify-full",
                shared_database=True,
                connect_timeout=0,
            )


if __name__ == "__main__":
    unittest.main()
