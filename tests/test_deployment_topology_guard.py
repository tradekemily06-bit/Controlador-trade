from __future__ import annotations

import unittest

from integration.deployment_topology_guard import validate_single_replica_sqlite_topology


class DeploymentTopologyGuardTests(unittest.TestCase):
    def test_defaults_to_single_replica_and_never_claims_multi_replica_ready(self):
        result = validate_single_replica_sqlite_topology({})
        self.assertEqual(result["deployment_topology"], "SINGLE_HOST_SINGLE_RUNTIME")
        self.assertEqual(result["storage_backend"], "LOCAL_SQLITE")
        self.assertEqual(result["expected_replicas"], 1)
        self.assertFalse(result["multi_replica_ready"])
        self.assertFalse(result["execution_authorized"])

    def test_accepts_explicit_local_sqlite_aliases_only(self):
        for backend in ("sqlite", "local_sqlite", " SQLITE "):
            with self.subTest(backend=backend):
                result = validate_single_replica_sqlite_topology(
                    {"CONTROLADOR_STORAGE_BACKEND": backend}
                )
                self.assertEqual(result["storage_backend"], "LOCAL_SQLITE")

    def test_rejects_remote_access_when_runtime_still_uses_local_sqlite(self):
        for backend in ("sqlite", "local_sqlite", " SQLITE "):
            with self.subTest(backend=backend), self.assertRaisesRegex(
                RuntimeError, "remote access is blocked while the runtime topology is local SQLite"
            ):
                validate_single_replica_sqlite_topology(
                    {"CONTROLADOR_STORAGE_BACKEND": backend},
                    remote_access_required=True,
                )

    def test_remote_access_requirement_must_be_boolean(self):
        with self.assertRaisesRegex(TypeError, "remote_access_required must be a boolean"):
            validate_single_replica_sqlite_topology({}, remote_access_required="true")

    def test_shared_storage_proof_must_be_boolean(self):
        with self.assertRaisesRegex(TypeError, "shared_storage_verified must be a boolean"):
            validate_single_replica_sqlite_topology(
                {"CONTROLADOR_STORAGE_BACKEND": "postgresql"},
                remote_access_required=True,
                shared_storage_verified="true",
            )

    def test_remote_postgres_requires_verified_shared_storage(self):
        with self.assertRaisesRegex(RuntimeError, "requires successful tenant storage"):
            validate_single_replica_sqlite_topology(
                {"CONTROLADOR_STORAGE_BACKEND": "postgresql"},
                remote_access_required=True,
            )

    def test_remote_postgres_accepts_one_replica_only_after_storage_gate(self):
        result = validate_single_replica_sqlite_topology(
            {
                "CONTROLADOR_STORAGE_BACKEND": "postgresql",
                "CONTROLADOR_EXPECTED_REPLICAS": "1",
            },
            remote_access_required=True,
            shared_storage_verified=True,
        )
        self.assertEqual(result["deployment_topology"], "SINGLE_REPLICA_SHARED_POSTGRES")
        self.assertEqual(result["storage_backend"], "POSTGRESQL")
        self.assertEqual(result["expected_replicas"], 1)
        self.assertFalse(result["multi_replica_ready"])
        self.assertFalse(result["execution_authorized"])

    def test_remote_postgres_still_rejects_multiple_replicas(self):
        with self.assertRaisesRegex(RuntimeError, "exactly one runtime replica"):
            validate_single_replica_sqlite_topology(
                {
                    "CONTROLADOR_STORAGE_BACKEND": "postgresql",
                    "CONTROLADOR_EXPECTED_REPLICAS": "2",
                },
                remote_access_required=True,
                shared_storage_verified=True,
            )

    def test_rejects_declared_shared_backend_until_it_is_really_wired(self):
        for backend in ("postgres", "postgresql", "mysql", "redis", ""):
            with self.subTest(backend=backend), self.assertRaisesRegex(
                RuntimeError, "unsupported CONTROLADOR_STORAGE_BACKEND"
            ):
                validate_single_replica_sqlite_topology(
                    {"CONTROLADOR_STORAGE_BACKEND": backend}
                )

    def test_rejects_declared_multiple_replicas_until_shared_storage_exists(self):
        with self.assertRaisesRegex(RuntimeError, "multi-replica startup is blocked"):
            validate_single_replica_sqlite_topology({"CONTROLADOR_EXPECTED_REPLICAS": "2"})

    def test_rejects_invalid_or_non_positive_replica_count(self):
        for value in ("", "many", "0", "-1"):
            with self.subTest(value=value), self.assertRaisesRegex(
                RuntimeError, "must be a positive integer"
            ):
                validate_single_replica_sqlite_topology(
                    {"CONTROLADOR_EXPECTED_REPLICAS": value}
                )
