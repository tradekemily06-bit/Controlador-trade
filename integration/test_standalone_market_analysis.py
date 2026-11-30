from __future__ import annotations

from integration.standalone_market_analysis import _verified_provider_health


def _registry(status="CONNECTED", *, selected=True, read_only=True, execution_authorized=False):
    return {
        "providers": [{
            "provider_id": "ctrader_demo",
            "status": status,
            "selected": selected,
            "read_only": read_only,
            "execution_authorized": execution_authorized,
        }]
    }


def test_selected_read_only_provider_requires_recent_connected_heartbeat():
    verified, health = _verified_provider_health(
        lambda: _registry(), "ctrader_demo"
    )
    assert verified is True
    assert health == {
        "status": "CONNECTED",
        "provider_id": "ctrader_demo",
        "read_only": True,
        "heartbeat_verified": True,
    }


def test_registered_but_stale_or_disconnected_provider_is_not_verified():
    for status in ("REGISTERED_NOT_TESTED", "DISCONNECTED", "HEARTBEAT_STALE_OR_UNVERIFIED", "STATUS_ERROR"):
        verified, health = _verified_provider_health(
            lambda status=status: _registry(status), "ctrader_demo"
        )
        assert verified is False
        assert health["status"] == status


def test_unselected_or_execution_capable_provider_is_not_verified():
    assert _verified_provider_health(
        lambda: _registry(selected=False), "ctrader_demo"
    )[0] is False
    assert _verified_provider_health(
        lambda: _registry(execution_authorized=True), "ctrader_demo"
    )[0] is False


def test_provider_status_errors_fail_closed():
    def fail():
        raise RuntimeError("provider status unavailable")

    verified, health = _verified_provider_health(fail, "ctrader_demo")
    assert verified is False
    assert health["status"] == "STATUS_ERROR"
