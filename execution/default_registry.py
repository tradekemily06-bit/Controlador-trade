from __future__ import annotations

from typing import Any

from core.kill_switch import KillSwitch
from execution.broker_registry import BrokerRegistry
from execution.gateway import ExecutionGateway
from execution.icmarkets_mt5_demo_adapter import ICMarketsMT5DemoAdapter, ICMarketsMT5DemoConfig, ICMarketsMT5RealAdapter

IC_MARKETS_MT5_DEMO = "ic_markets_mt5_demo"
IC_MARKETS_MT5_REAL = "ic_markets_mt5_real"


def build_demo_registry(*, mt5_module: Any = None, symbol: str | None = None) -> BrokerRegistry:
    """Build the broker registry used by the DEMO execution boundary.

    Registration is local and side-effect free. The adapter is read-only: it may
    report availability and read broker state, but every execution request is
    rejected before MT5 initialization.
    """
    registry = BrokerRegistry()
    registry.register(
        IC_MARKETS_MT5_DEMO,
        ICMarketsMT5DemoAdapter(
            ICMarketsMT5DemoConfig(symbol=symbol),
            mt5_module=mt5_module,
        ),
    )
    return registry


def build_ic_markets_mt5_demo_gateway(
    *,
    mt5_module: Any = None,
    symbol: str | None = None,
    kill_switch: KillSwitch | None = None,
) -> ExecutionGateway:
    """Compose the IC Markets MT5 DEMO adapter behind the safety gateway.

    Construction is side-effect free. The returned gateway wraps a read-only
    adapter whose execution method always rejects requests; no order can be sent.
    """
    registry = build_demo_registry(mt5_module=mt5_module, symbol=symbol)
    adapter = registry.get(IC_MARKETS_MT5_DEMO)
    return ExecutionGateway(adapter, kill_switch or KillSwitch())


def build_real_registry(*, mt5_module: Any = None, symbol: str | None = None) -> BrokerRegistry:
    """Build the explicit MT5 REAL broker registry for RealExecutionGateway."""
    registry = BrokerRegistry()
    registry.register(
        IC_MARKETS_MT5_REAL,
        ICMarketsMT5RealAdapter(
            ICMarketsMT5DemoConfig(symbol=symbol),
            mt5_module=mt5_module,
        ),
    )
    return registry
