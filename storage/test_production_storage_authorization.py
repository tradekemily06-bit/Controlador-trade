from __future__ import annotations

import unittest

from storage.production_boundary import ProductionStoragePolicy


class ProductionStorageAuthorizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = ProductionStoragePolicy(
            required=True,
            provider_configured=True,
            tenant_scoped=True,
            durable=True,
        )

    def test_remote_read_requires_authenticated_tenant(self) -> None:
        self.assertFalse(self.policy.authorize_read(authenticated=False, tenant_id="tenant-a"))
        self.assertFalse(self.policy.authorize_read(authenticated=True, tenant_id=None))
        self.assertFalse(self.policy.authorize_read(authenticated=True, tenant_id="  "))
        self.assertTrue(self.policy.authorize_read(authenticated=True, tenant_id="tenant-a"))

    def test_remote_write_requires_authenticated_tenant(self) -> None:
        self.assertFalse(self.policy.authorize_write(authenticated=False, tenant_id="tenant-a"))
        self.assertFalse(self.policy.authorize_write(authenticated=True, tenant_id=None))
        self.assertFalse(self.policy.authorize_write(authenticated=True, tenant_id="  "))
        self.assertTrue(self.policy.authorize_write(authenticated=True, tenant_id="tenant-a"))

    def test_optional_local_policy_preserves_local_mode(self) -> None:
        optional = ProductionStoragePolicy(required=False)
        self.assertTrue(optional.authorize_read(authenticated=False, tenant_id=None))
        self.assertTrue(optional.authorize_write(authenticated=False, tenant_id=None))


if __name__ == "__main__":
    unittest.main()
