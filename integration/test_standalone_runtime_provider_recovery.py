from __future__ import annotations

from integration.standalone_runtime import _recover_startup_provider_connections


class FakeProviderConnectionService:
    def __init__(self) -> None:
        self.contexts = []

    def reconnect_available(self, context):
        self.contexts.append(context)
        return [{"status": "RECONNECTED", "execution_authorized": False}]


class FakeCTraderAccountService:
    def __init__(self) -> None:
        self.contexts = []

    def reconnect_available(self, context):
        self.contexts.append(context)
        return [{"status": "RECONNECTED", "execution_authorized": False}]


class FakeTokenVault:
    def __init__(self) -> None:
        self.calls = 0

    def list_refresh_owners(self, *, limit: int):
        self.calls += 1
        assert limit == 100
        return ["tenant-a:subject-a"]


class FakeRefreshWorker:
    def __init__(self) -> None:
        self.owners = []

    def register_owner(self, owner):
        self.owners.append(owner)


def test_remote_startup_defers_provider_recovery_without_enumerating_tenants():
    context = object()
    providers = FakeProviderConnectionService()
    ctrader = FakeCTraderAccountService()
    vault = FakeTokenVault()
    worker = FakeRefreshWorker()

    provider_status, ctrader_status = _recover_startup_provider_connections(
        remote_required=True,
        local_context=context,
        provider_connection_service=providers,
        ctrader_account_service=ctrader,
        ctrader_token_vault=vault,
        oauth_refresh_worker=worker,
    )

    expected = "RECOVERY_DEFERRED_VERIFIED_TENANT_CONTEXT_REQUIRED"
    assert provider_status == [{"status": expected, "execution_authorized": False}]
    assert ctrader_status == [{"status": expected, "execution_authorized": False}]
    assert providers.contexts == []
    assert ctrader.contexts == []
    assert vault.calls == 0
    assert worker.owners == []


def test_local_startup_recovers_only_the_explicit_local_owner():
    context = object()
    providers = FakeProviderConnectionService()
    ctrader = FakeCTraderAccountService()
    vault = FakeTokenVault()
    worker = FakeRefreshWorker()

    provider_status, ctrader_status = _recover_startup_provider_connections(
        remote_required=False,
        local_context=context,
        provider_connection_service=providers,
        ctrader_account_service=ctrader,
        ctrader_token_vault=vault,
        oauth_refresh_worker=worker,
    )

    assert provider_status[0]["status"] == "RECONNECTED"
    assert ctrader_status[0]["status"] == "RECONNECTED"
    assert providers.contexts == [context]
    assert ctrader.contexts == [context]
    assert vault.calls == 1
    assert worker.owners == ["tenant-a:subject-a"]


def test_local_startup_without_ctrader_workers_does_not_require_token_vault():
    context = object()
    providers = FakeProviderConnectionService()

    provider_status, ctrader_status = _recover_startup_provider_connections(
        remote_required=False,
        local_context=context,
        provider_connection_service=providers,
        ctrader_account_service=None,
        ctrader_token_vault=None,
        oauth_refresh_worker=None,
    )

    assert provider_status[0]["status"] == "RECONNECTED"
    assert ctrader_status == []
    assert providers.contexts == [context]
