import pytest

from integration.ecosystem_configuration_runtime import (
    ConfiguredEcosystemService,
    READ_ONLY_EXECUTION_MISSION,
)


def test_legacy_operational_service_is_compiled_read_only():
    assert READ_ONLY_EXECUTION_MISSION is True


@pytest.mark.parametrize(
    ("method_name", "kwargs"),
    [
        ("run_mt5_cycle", {"symbol": "EURUSD"}),
        ("close_mt5_position", {"external_id": "external-1"}),
        (
            "reconcile_mt5_cycle",
            {"cycle_id": "cycle-1", "external_id": "external-1"},
        ),
    ],
)
def test_legacy_service_blocks_direct_mt5_mutation_methods_before_runtime_access(
    method_name, kwargs
):
    service = object.__new__(ConfiguredEcosystemService)

    with pytest.raises(PermissionError, match="desabilitados nesta missão somente leitura"):
        getattr(service, method_name)(**kwargs)
