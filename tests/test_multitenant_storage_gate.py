from __future__ import annotations

import pytest

from integration.multitenant_storage_gate import (
    REQUIRED_MULTI_TENANT_STORES,
    validate_multi_tenant_storage_gate,
)


def test_local_simulation_does_not_require_remote_storage_adapters() -> None:
    validate_multi_tenant_storage_gate(required=False, configured_adapters={})


def test_multi_tenant_gate_rejects_missing_adapters_and_names_them() -> None:
    with pytest.raises(RuntimeError, match="SQLite fallback forbidden") as error:
        validate_multi_tenant_storage_gate(
            required=True,
            configured_adapters={"assistant_conversation_storage": object()},
        )

    assert "tenant_oauth_token_storage" in str(error.value)
    assert "tenant_notification_outbox" in str(error.value)


def test_multi_tenant_gate_accepts_presence_of_every_explicit_adapter() -> None:
    adapters = {name: object() for name in REQUIRED_MULTI_TENANT_STORES}
    validate_multi_tenant_storage_gate(
        required=True,
        configured_adapters=adapters,
    )
