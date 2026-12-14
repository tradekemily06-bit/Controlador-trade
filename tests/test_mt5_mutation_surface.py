from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
MT5_MUTATION_CALL = re.compile(r"\b(?:order_send|order_check)\s*\(", re.IGNORECASE)


def _production_python_files():
    excluded_parts = {"tests", "test", "__pycache__"}
    for path in ROOT.rglob("*.py"):
        relative = path.relative_to(ROOT)
        if any(part in excluded_parts for part in relative.parts):
            continue
        if path.name.startswith("test_"):
            continue
        if any(part.startswith(".") for part in relative.parts):
            continue
        yield path


def test_no_production_python_path_references_mt5_order_submission():
    violations = []
    for path in _production_python_files():
        source = path.read_text(encoding="utf-8")
        if MT5_MUTATION_CALL.search(source):
            violations.append(str(path.relative_to(ROOT)))
    assert violations == [], (
        "MT5 order APIs are forbidden in the current read-only phase: "
        + ", ".join(violations)
    )


def test_mt5_adapters_contain_no_order_mutation_api():
    source = (
        ROOT / "execution" / "icmarkets_mt5_demo_adapter.py"
    ).read_text(encoding="utf-8")
    assert "order_send" not in source
    assert "order_check" not in source


def test_order_check_entrypoint_is_disabled_without_mt5_initialization():
    source = (
        ROOT / "execution" / "mt5_demo_order_check.py"
    ).read_text(encoding="utf-8")
    assert "MetaTrader5" not in source
    assert "mt5.initialize" not in source
    assert "ORDER_CHECK=BLOCKED" in source
    assert "MT5_INITIALIZED=False" in source
    assert "mt5.order_check(" not in source


def test_legacy_physical_validation_and_close_entrypoints_are_disabled():
    physical = (
        ROOT / "execution" / "mt5_demo_physical_validation.py"
    ).read_text(encoding="utf-8")
    close = (
        ROOT / "execution" / "mt5_demo_close_first_position.py"
    ).read_text(encoding="utf-8")
    assert "MetaTrader5" not in physical
    assert "ORDER_SUBMISSION=False" in physical
    assert "MetaTrader5" not in close
    assert "order_send" not in close
    assert "POSITION_MUTATION=False" in physical
    assert "POSITION_MUTATION=False" in close


def test_remote_mt5_executor_cannot_dispatch_or_contact_the_bridge():
    source = (
        ROOT / "execution" / "remote_mt5_bridge.py"
    ).read_text(encoding="utf-8")
    assert "self._bridge.execute_demo" not in source
    assert "self._bridge.health()" not in source


def test_mql5_expert_has_no_order_or_position_mutation_surface():
    source = (
        ROOT / "mql5" / "Experts" / "ControladorTrading" / "Controlador-Trading.mq5"
    ).read_text(encoding="utf-8")
    forbidden = (
        "OrderSend(",
        "PositionClose(",
        "PositionModify(",
        "TRADE_ACTION_DEAL",
        "TRADE_ACTION_PENDING",
        "TRADE_ACTION_SLTP",
        '"/api/runtime/cycle"',
        '"/api/runtime/close"',
    )
    violations = [token for token in forbidden if token in source]
    assert violations == [], (
        "MQL5 must remain read-only; forbidden dispatch/mutation surface: "
        + ", ".join(violations)
    )


def test_mql_and_windows_deployment_sources_have_no_mt5_mutation_api():
    forbidden = re.compile(
        r"\b(?:order_send|order_check|OrderSend|PositionClose|PositionModify)\s*\("
        r"|\bTRADE_ACTION_(?:DEAL|PENDING|SLTP|REMOVE)\b",
        re.IGNORECASE,
    )
    candidates = list(ROOT.rglob("*.mq5")) + list(ROOT.rglob("*.mqh"))
    candidates += list((ROOT / "deployment").rglob("*.ps1"))
    violations = []
    for path in candidates:
        source = path.read_text(encoding="utf-8-sig")
        if forbidden.search(source):
            violations.append(str(path.relative_to(ROOT)))
    assert violations == [], (
        "MQL/PowerShell sources must not expose MT5 order/position mutation APIs: "
        + ", ".join(violations)
    )
