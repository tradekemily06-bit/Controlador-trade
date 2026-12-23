from __future__ import annotations

import unittest

from storage.production_boundary import (
    ProductionStorageNotReady,
    ProductionStoragePolicy,
    require_production_storage_ready,
)


class ProductionStoragePolicyTests(unittest.TestCase):
    def test_remote_storage_is_not_ready_by_default(self) -> None:
        policy = ProductionStoragePolicy(required=True)

        self.assertEqual(policy.status()["state"], "NOT_CONFIGURED")
        with self.assertRaises(ProductionStorageNotReady):
            require_production_storage_ready(policy)

    def test_provider_without_tenant_isolation_fails_closed(self) -> None:
        policy = ProductionStoragePolicy(
            required=True,
            provider_configured=True,
            tenant_scoped=False,
            durable=True,
        )

        self.assertEqual(policy.status()["state"], "UNSAFE_TENANT_SCOPE")
        with self.assertRaises(ProductionStorageNotReady):
            require_production_storage_ready(policy)

    def test_non_durable_provider_fails_closed(self) -> None:
        policy = ProductionStoragePolicy(
            required=True,
            provider_configured=True,
            tenant_scoped=True,
            durable=False,
        )

        self.assertEqual(policy.status()["state"], "NOT_DURABLE")
        with self.assertRaises(ProductionStorageNotReady):
            require_production_storage_ready(policy)

    def test_ready_policy_reports_readiness_without_claiming_authentication(self) -> None:
        policy = ProductionStoragePolicy(
            required=True,
            provider_configured=True,
            tenant_scoped=True,
            durable=True,
        )

        status = require_production_storage_ready(policy)

        self.assertEqual(status["state"], "READY")
        self.assertEqual(status["tenant_scope"], "ENFORCED")
        self.assertEqual(status["durability"], "DURABLE")

    def test_optional_policy_does_not_block_startup(self) -> None:
        policy = ProductionStoragePolicy(required=False)

        status = require_production_storage_ready(policy)

        self.assertEqual(status["state"], "OPTIONAL")


if __name__ == "__main__":
    unittest.main()
