from __future__ import annotations

import pytest

from integration.standalone_runtime import (
    _build_legacy_notification_outbox,
    _select_assistant_conversation_store,
    _select_ecosystem_state_store,
    _select_local_fiscal_repositories,
    _select_tenant_state_storage,
)
from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_context import TenantContext
from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState
from security.tenant_storage import TenantStorageBoundary


class InMemoryTenantStorage(TenantStorageBoundary):
    production_durable = False

    def get(self, context, key):
        return None

    def put(self, context, key, value):
        pass

    def delete(self, context, key):
        pass


def test_remote_fiscal_runtime_does_not_create_global_sqlite_fallback(tmp_path):
    runtime_dir = tmp_path / "remote-runtime"

    selected = _select_local_fiscal_repositories(
        runtime_dir,
        shared_storage_required=True,
    )

    assert selected == (None, None, None, None)
    assert not runtime_dir.exists()


def test_fiscal_runtime_selection_requires_explicit_boolean(tmp_path):
    with pytest.raises(TypeError, match="must be a boolean"):
        _select_local_fiscal_repositories(
            tmp_path / "invalid-runtime",
            shared_storage_required=1,
        )

    assert not (tmp_path / "invalid-runtime").exists()


def test_runtime_storage_selection_defaults_to_existing_sqlite(tmp_path):
    sqlite = SQLiteTenantStorage(tmp_path / "tenant-state.sqlite3")
    assert _select_tenant_state_storage(sqlite) is sqlite


class InMemoryAssistantConversationStore:
    ready_for_production = True

    def __init__(self):
        self.initialized = False

    def initialize_schema(self):
        self.initialized = True

    def list(self, context):
        return []

    def history(self, context, conversation_id, limit=30):
        return []

    def append(self, context, conversation_id, role, content):
        return "conversation-id"

    def delete(self, context, conversation_id):
        return True


def test_shared_storage_mode_rejects_missing_assistant_conversation_store(tmp_path):
    runtime_dir = tmp_path / "remote-runtime"

    with pytest.raises(RuntimeError, match="SQLite fallback is forbidden"):
        _select_assistant_conversation_store(
            runtime_dir,
            None,
            shared_storage_required=True,
        )

    assert not runtime_dir.exists()


def test_local_simulation_keeps_sqlite_assistant_conversation_store(tmp_path):
    runtime_dir = tmp_path / "local-runtime"

    store = _select_assistant_conversation_store(
        runtime_dir,
        None,
        shared_storage_required=False,
    )

    assert store.__class__.__name__ == "AssistantConversationStore"
    assert (runtime_dir / "assistant-conversations.sqlite3").is_file()


def test_shared_storage_mode_initializes_injected_assistant_store(tmp_path):
    injected = InMemoryAssistantConversationStore()

    selected = _select_assistant_conversation_store(
        tmp_path / "remote-runtime",
        injected,
        shared_storage_required=True,
    )

    assert selected is injected
    assert injected.initialized is True


def test_shared_assistant_store_rejects_missing_durability_attestation(tmp_path):
    class UnattestedStore(InMemoryAssistantConversationStore):
        ready_for_production = False

    with pytest.raises(RuntimeError, match="attest production durability"):
        _select_assistant_conversation_store(
            tmp_path / "remote-runtime",
            UnattestedStore(),
            shared_storage_required=True,
        )


def test_assistant_conversation_storage_gate_rejects_non_boolean(tmp_path):
    with pytest.raises(TypeError, match="shared_storage_required must be a boolean"):
        _select_assistant_conversation_store(
            tmp_path / "invalid-runtime",
            None,
            shared_storage_required=1,
        )


def test_shared_storage_mode_does_not_create_legacy_sqlite_notification_outbox(tmp_path):
    runtime_dir = tmp_path / "remote-runtime"

    outbox = _build_legacy_notification_outbox(
        runtime_dir,
        shared_storage_required=True,
    )

    assert outbox is None
    assert not runtime_dir.exists()


def test_local_simulation_keeps_legacy_sqlite_notification_outbox(tmp_path):
    runtime_dir = tmp_path / "local-runtime"

    outbox = _build_legacy_notification_outbox(
        runtime_dir,
        shared_storage_required=False,
    )

    assert outbox is not None
    assert (runtime_dir / "notification-outbox.sqlite3").is_file()


def test_legacy_notification_outbox_storage_gate_requires_boolean(tmp_path):
    with pytest.raises(TypeError, match="shared_storage_required must be a boolean"):
        _build_legacy_notification_outbox(
            tmp_path / "invalid-runtime",
            shared_storage_required=1,
        )


def test_shared_storage_mode_rejects_missing_tenant_state_storage():
    with pytest.raises(TypeError, match="SQLite fallback is forbidden"):
        _select_tenant_state_storage(None)


def test_runtime_accepts_injected_storage_with_complete_atomic_contract(tmp_path):
    sqlite_for_other_repositories = object()
    injected = SQLiteTenantStorage(tmp_path / "injected-tenant-state.sqlite3")
    selected = _select_tenant_state_storage(sqlite_for_other_repositories, injected)
    assert selected is injected

    state = TenantScopedEcosystemState(selected)
    context = TenantContext("tenant-a", "subject-a")
    assert state.append_notification(
        context, {"notification_id": "evt-1", "title": "Teste"}
    )
    assert state.load_notifications(context) == [
        {"notification_id": "evt-1", "title": "Teste"}
    ]
    assert state.readiness()["production_ready"] is False


def test_runtime_rejects_injected_storage_without_atomic_batch_and_index_operations():
    with pytest.raises(TypeError, match="TenantAtomicListStorage"):
        _select_tenant_state_storage(None, InMemoryTenantStorage())


def test_remote_runtime_does_not_create_global_ecosystem_state_sqlite(tmp_path):
    runtime_dir = tmp_path / "remote-runtime"

    store = _select_ecosystem_state_store(
        runtime_dir,
        shared_storage_required=True,
    )

    assert store is None
    assert not runtime_dir.exists()


def test_local_simulation_keeps_global_ecosystem_state_sqlite(tmp_path):
    runtime_dir = tmp_path / "local-runtime"

    store = _select_ecosystem_state_store(
        runtime_dir,
        shared_storage_required=False,
    )

    assert store.__class__.__name__ == "EcosystemStateStore"
    assert (runtime_dir / "ecosystem-state.sqlite3").is_file()


def test_ecosystem_state_storage_gate_requires_boolean(tmp_path):
    with pytest.raises(TypeError, match="shared_storage_required must be a boolean"):
        _select_ecosystem_state_store(
            tmp_path / "invalid-runtime",
            shared_storage_required=1,
        )
