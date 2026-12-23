import pytest

from storage.production_boundary import (
    ProductionStorageNotReady,
    ProductionStoragePolicy,
    require_production_storage_ready,
)


@pytest.mark.parametrize(
    "policy, expected_state",
    [
        (ProductionStoragePolicy(required=True, provider_configured=False, tenant_scoped=True, durable=True), "NOT_CONFIGURED"),
        (ProductionStoragePolicy(required=True, provider_configured=True, tenant_scoped=False, durable=True), "UNSAFE_TENANT_SCOPE"),
        (ProductionStoragePolicy(required=True, provider_configured=True, tenant_scoped=True, durable=False), "NOT_DURABLE"),
    ],
)
def test_production_storage_preflight_fails_closed(policy, expected_state):
    with pytest.raises(ProductionStorageNotReady, match=expected_state):
        require_production_storage_ready(policy)


def test_production_storage_preflight_accepts_only_fully_ready_policy():
    policy = ProductionStoragePolicy(
        required=True,
        provider_configured=True,
        tenant_scoped=True,
        durable=True,
    )

    assert require_production_storage_ready(policy)["state"] == "READY"


def test_optional_storage_policy_remains_compatible():
    policy = ProductionStoragePolicy(required=False)

    assert require_production_storage_ready(policy)["state"] == "OPTIONAL"
