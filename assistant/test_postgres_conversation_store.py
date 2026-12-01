from __future__ import annotations

import unittest

from assistant.postgres_conversation_store import PostgresAssistantConversationStore
from security.tenant_context import TenantContext


class _SharedFactory:
    shared_database = True
    production_durable = False

    def __call__(self):
        raise AssertionError("connection must not be opened without durability attestation")


class PostgresAssistantConversationStoreBoundaryTests(unittest.TestCase):
    def test_scope_requires_verified_tenant_context_not_identity_string(self):
        store = PostgresAssistantConversationStore(_SharedFactory())
        context = TenantContext(tenant_id="tenant-a", subject_id="alice")

        tenant_id, subject_id, owner_hash = store._scope(context)

        self.assertEqual(tenant_id, "tenant-a")
        self.assertEqual(subject_id, "alice")
        self.assertEqual(len(owner_hash), 64)
        with self.assertRaises(TypeError):
            store._scope("tenant:tenant-a:subject:alice")

    def test_remote_history_connection_fails_closed_without_durability_attestation(self):
        store = PostgresAssistantConversationStore(_SharedFactory())
        store._ready = True

        with self.assertRaisesRegex(RuntimeError, "durability attestation"):
            store._connect()


if __name__ == "__main__":
    unittest.main()
