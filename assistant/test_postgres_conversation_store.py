from __future__ import annotations

import unittest

from assistant.postgres_conversation_store import PostgresAssistantConversationStore
from assistant.conversation_store import AssistantConversationStore
import tempfile
from pathlib import Path
from unittest.mock import patch
from security.tenant_context import TenantContext
from integration.standalone_runtime import StandaloneRuntime


class _SharedFactory:
    shared_database = True
    production_durable = False

    def __call__(self):
        raise AssertionError("connection must not be opened without durability attestation")


class _MutableDurabilityFactory:
    shared_database = True

    def __init__(self):
        self.durable = False

    @property
    def production_durable(self):
        return self.durable

    def __call__(self):
        raise AssertionError("test must not open a database connection")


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


    def test_local_sqlite_store_accepts_context_without_changing_owner_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            store = AssistantConversationStore(Path(directory) / "assistant.sqlite3")
            alice = TenantContext(tenant_id="tenant-a", subject_id="alice")
            bob = TenantContext(tenant_id="tenant-a", subject_id="bob")
            conversation_id = store.append(alice, None, "user", "mensagem privada")
            self.assertEqual(len(store.list(alice)), 1)
            self.assertEqual(store.list(bob), [])
            self.assertEqual(store.history(alice, conversation_id)[0]["content"], "mensagem privada")
            with self.assertRaises(PermissionError):
                store.history(bob, conversation_id)
            self.assertTrue(store.delete(alice, conversation_id))

    def test_durability_attestation_is_rechecked_after_store_initialization(self):
        factory = _MutableDurabilityFactory()
        store = PostgresAssistantConversationStore(factory)
        self.assertFalse(store.production_durable)
        factory.durable = True
        self.assertTrue(store.production_durable)
        factory.durable = False
        self.assertFalse(store.ready_for_production)

    def test_remote_runtime_refuses_silent_sqlite_assistant_fallback(self):
        with patch.dict(
            "os.environ",
            {"CONTROLADOR_REMOTE_ACCESS_REQUIRED": "1"},
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "SQLite fallback is forbidden"):
                StandaloneRuntime.from_environment()
    def test_remote_history_connection_fails_closed_without_durability_attestation(self):
        store = PostgresAssistantConversationStore(_SharedFactory())
        store._ready = True

        with self.assertRaisesRegex(RuntimeError, "durability attestation"):
            store._connect()


if __name__ == "__main__":
    unittest.main()
