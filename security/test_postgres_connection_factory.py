from __future__ import annotations

import os
import stat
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
        self.assertNotIn("do-not-print", repr(factory))

    def test_environment_factory_requires_dsn_and_shared_database_flag(self):
        with patch.dict("os.environ", {
            "CONTROLADOR_POSTGRES_DSN": "host=db.example dbname=controlador user=app sslmode=verify-full",
            "CONTROLADOR_POSTGRES_SHARED_DATABASE": "1",
            "CONTROLADOR_POSTGRES_CONNECT_TIMEOUT": "5",
        }, clear=True):
            factory = EnvironmentPostgresConnectionFactory.from_environment()
            self.assertTrue(factory.shared_database)
        with patch.dict("os.environ", {
            "CONTROLADOR_POSTGRES_DSN": "host=db.example dbname=controlador user=app sslmode=verify-full",
        }, clear=True):
            with self.assertRaises(PostgresConnectionConfigurationError):
                EnvironmentPostgresConnectionFactory.from_environment()

    def test_pg_cli_environment_writes_private_pgpass_without_exposing_password_in_env(self):
        factory = EnvironmentPostgresConnectionFactory(
            "host=db.example port=5432 dbname=controlador user=backup password=secret\\:with\\:colons sslmode=verify-full",
            shared_database=True,
        )
        with tempfile.TemporaryDirectory() as directory:
            environment = factory.pg_cli_environment(directory)
            passfile = Path(environment["PGPASSFILE"])
            self.assertEqual(stat.S_IMODE(passfile.stat().st_mode), 0o600)
            self.assertIn(r"secret\\:with\\:colons", passfile.read_text())
            self.assertNotIn("secret", " ".join(environment.values()))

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
