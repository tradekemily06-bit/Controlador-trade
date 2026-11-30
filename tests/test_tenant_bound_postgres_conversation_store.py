from __future__ import annotations

import pytest

from assistant.tenant_bound_postgres_conversation_store import (
    TenantBoundPostgresAssistantConversationStore,
)
from security.tenant_context import TenantContext


def test_conversation_owner_scope_includes_tenant_and_subject():
    tenant_a = TenantContext("tenant-a", "same-subject")
    tenant_b = TenantContext("tenant-b", "same-subject")
    other_subject = TenantContext("tenant-a", "other-subject")

    owner_a = TenantBoundPostgresAssistantConversationStore._owner(tenant_a)
    assert owner_a != TenantBoundPostgresAssistantConversationStore._owner(tenant_b)
    assert owner_a != TenantBoundPostgresAssistantConversationStore._owner(other_subject)


def test_conversation_owner_rejects_untrusted_identity_string():
    with pytest.raises(PermissionError, match="trusted tenant context"):
        TenantBoundPostgresAssistantConversationStore._owner("same-subject")


def test_conversation_store_binds_calls_to_configured_trusted_subject():
    store = object.__new__(TenantBoundPostgresAssistantConversationStore)
    store.context = TenantContext("tenant-a", "subject-a")

    assert store._bound_context("subject-a") == store.context
    with pytest.raises(PermissionError, match="does not match"):
        store._bound_context("subject-b")
