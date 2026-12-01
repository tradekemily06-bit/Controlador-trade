from __future__ import annotations

import unittest

from integration.standalone_runtime import _inject_generic_postgres_tenant_stores


class GenericPostgresTenantStoreInjectionTests(unittest.TestCase):
    def test_injects_only_explicitly_enabled_compatible_repositories(self):
        storage = object()
        kwargs = {}
        selected = {
            "tenant_state_storage": True,
            "tenant_provider_connection_storage": True,
            "tenant_decision_memory_storage": False,
            "tenant_timeframe_cycle_storage": True,
        }

        injected = _inject_generic_postgres_tenant_stores(kwargs, storage, selected)

        self.assertEqual(
            injected,
            (
                "tenant_state_storage",
                "tenant_provider_connection_storage",
                "tenant_timeframe_cycle_storage",
            ),
        )
        self.assertIs(kwargs["tenant_state_storage"], storage)
        self.assertIs(kwargs["tenant_provider_connection_storage"], storage)
        self.assertIs(kwargs["tenant_timeframe_cycle_storage"], storage)
        self.assertNotIn("tenant_decision_memory_storage", kwargs)

    def test_does_not_inject_any_repository_without_explicit_flag(self):
        kwargs = {}
        injected = _inject_generic_postgres_tenant_stores(
            kwargs,
            object(),
            {},
        )
        self.assertEqual(injected, ())
        self.assertEqual(kwargs, {})


if __name__ == "__main__":
    unittest.main()
