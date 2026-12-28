"""Read-only IC Markets MT5 DEMO probe.

This module deliberately exposes no order, position-mutation, or close methods.
It is a first connectivity proof only; it must not be wired to execution routes.
"""
from __future__ import annotations

from dataclasses import dataclass
import argparse
import json
from datetime import datetime, timezone
from typing import Any


class MT5ReadOnlyError(RuntimeError):
    """Raised when a safe read-only MT5 probe cannot be completed."""


@dataclass(frozen=True)
class ICMarketsReadOnlyConfig:
    expected_server: str = "ICMarketsSC-Demo"
    symbol: str = "EURUSD"
    max_quote_age_seconds: int = 30
    terminal_path: str | None = None


@dataclass(frozen=True)
class MT5ReadOnlySnapshot:
    broker_server: str
    account_currency: str
    balance: float
    equity: float
    symbol: str
    bid: float
    ask: float
    quote_time_utc: datetime
    quote_age_seconds: float
    connected: bool
    demo: bool


class ICMarketsMT5ReadOnlyProbe:
    """Read account metadata and one quote from the exact DEMO server only."""

    def __init__(self, config: ICMarketsReadOnlyConfig | None = None, mt5_module: Any = None):
        self.config = config or ICMarketsReadOnlyConfig()
        self._mt5 = mt5_module

    def _module(self) -> Any:
        if self._mt5 is None:
            try:
                import MetaTrader5 as mt5  # type: ignore
            except ImportError as exc:
                raise MT5ReadOnlyError("Pacote MetaTrader5 não instalado neste runtime.") from exc
            self._mt5 = mt5
        return self._mt5

    def read_snapshot(self) -> MT5ReadOnlySnapshot:
        mt5 = self._module()
        initialized = mt5.initialize(path=self.config.terminal_path) if self.config.terminal_path else mt5.initialize()
        if not initialized:
            raise MT5ReadOnlyError(f"Terminal MT5 indisponível: {mt5.last_error()}")
        try:
            terminal = mt5.terminal_info()
            account = mt5.account_info()
            if terminal is None or account is None:
                raise MT5ReadOnlyError("Terminal ou conta MT5 não retornou informações.")
            if not bool(getattr(terminal, "connected", False)):
                raise MT5ReadOnlyError("Terminal MT5 não está conectado ao servidor.")
            server = str(getattr(account, "server", "")).strip()
            if server != self.config.expected_server:
                raise MT5ReadOnlyError("Servidor MT5 diferente do servidor DEMO autorizado para este teste.")
            demo_mode = getattr(mt5, "ACCOUNT_TRADE_MODE_DEMO", None)
            if demo_mode is None or getattr(account, "trade_mode", None) != demo_mode:
                raise MT5ReadOnlyError("A conta não foi confirmada como DEMO; leitura bloqueada.")
            symbol = self.config.symbol.strip()
            if not symbol:
                raise MT5ReadOnlyError("Símbolo vazio.")
            tick = mt5.symbol_info_tick(symbol)
            if tick is None:
                raise MT5ReadOnlyError(f"Sem cotação recebida para {symbol}.")
            bid = float(getattr(tick, "bid", 0.0))
            ask = float(getattr(tick, "ask", 0.0))
            tick_epoch = float(getattr(tick, "time", 0.0))
            if bid <= 0 or ask <= 0 or ask < bid or tick_epoch <= 0:
                raise MT5ReadOnlyError("Cotação inválida.")
            quote_time = datetime.fromtimestamp(tick_epoch, tz=timezone.utc)
            age = (datetime.now(timezone.utc) - quote_time).total_seconds()
            if age < -5 or age > self.config.max_quote_age_seconds:
                raise MT5ReadOnlyError("Cotação fora da janela de atualização permitida.")
            return MT5ReadOnlySnapshot(
                broker_server=server,
                account_currency=str(getattr(account, "currency", "")),
                balance=float(getattr(account, "balance")),
                equity=float(getattr(account, "equity")),
                symbol=symbol,
                bid=bid,
                ask=ask,
                quote_time_utc=quote_time,
                quote_age_seconds=age,
                connected=True,
                demo=True,
            )
        finally:
            mt5.shutdown()


def main() -> int:
    """Run a local, read-only DEMO connectivity check without printing account values."""
    parser = argparse.ArgumentParser(description="Verificação somente leitura do MT5 IC Markets DEMO")
    parser.add_argument("--terminal-path", default=None, help="Caminho opcional do terminal64.exe")
    parser.add_argument("--symbol", default="EURUSD", help="Símbolo a consultar (padrão: EURUSD)")
    args = parser.parse_args()
    try:
        snapshot = ICMarketsMT5ReadOnlyProbe(
            config=ICMarketsReadOnlyConfig(
                expected_server="ICMarketsSC-Demo",
                symbol=args.symbol,
                terminal_path=args.terminal_path,
            )
        ).read_snapshot()
    except MT5ReadOnlyError as exc:
        print(json.dumps({"connected": False, "demo": False, "reason": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps({
        "connected": snapshot.connected,
        "demo": snapshot.demo,
        "server": snapshot.broker_server,
        "account_currency": snapshot.account_currency,
        "account_values_available": snapshot.balance >= 0 and snapshot.equity >= 0,
        "symbol": snapshot.symbol,
        "bid": snapshot.bid,
        "ask": snapshot.ask,
        "quote_time_utc": snapshot.quote_time_utc.isoformat(),
        "quote_age_seconds": round(snapshot.quote_age_seconds, 2),
        "execution": "DISABLED",
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
