from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import re
import sys
import types
from unittest.mock import patch

import pytest


ROOT = Path(__file__).resolve().parents[1]
SUPERVISOR_PATH = ROOT / "deployment" / "start_controlador_runtime.ps1"
MT5_SUPERVISOR_PATH = ROOT / "deployment" / "start_mt5_runtime.ps1"


def _mt5_quiescence_function() -> str:
    source = SUPERVISOR_PATH.read_text(encoding="utf-8-sig")
    start = source.index("function Test-Mt5ExecutionQuiescent {")
    end = source.index("\nfunction Test-SafeRepairAuthorization", start)
    return source[start:end]


def test_absent_mt5_process_allows_only_controller_recovery():
    function = _mt5_quiescence_function()
    absent_terminal_branch = function.split(
        "if ($terminalProcesses.Count -eq 0) {", 1
    )[1].split("\n    }", 1)[0]
    unverified_terminal_branch = function.split(
        "if ($null -eq $runningTerminal) {", 1
    )[1].split("\n    }", 1)[0]

    assert "$terminalProcesses = @(" in function
    assert "return $true" in absent_terminal_branch
    assert "somente o app.py pode ser reiniciado" in absent_terminal_branch
    assert "sem alterar posições/ordens no broker" in absent_terminal_branch
    assert "return $false" in unverified_terminal_branch
    assert "recuperação bloqueada" in unverified_terminal_branch


def test_windows_process_enumeration_failure_is_not_treated_as_terminal_absence():
    function = _mt5_quiescence_function()

    assert "Get-CimInstance Win32_Process -ErrorAction Stop" in function
    query_failure_branch = function.split("} catch {", 1)[1].split("\n    }", 1)[0]
    assert "return $false" in query_failure_branch


def test_running_mt5_terminal_requires_demo_and_no_nonzero_magic_positions_or_orders():
    function = _mt5_quiescence_function()

    assert 'getattr(account, "trade_mode", None) == demo_mode' in function
    assert "positions is not None" in function
    assert "orders is not None" in function
    assert 'all(int(getattr(position, "magic", -1)) == 0 for position in positions)' in function
    assert 'all(int(getattr(order, "magic", -1)) == 0 for order in orders)' in function
    assert "Manual/external magic=0 positions are preserved" in function
    assert 'state = "BLOCKED"' in function


def _run_embedded_mt5_probe(monkeypatch, tmp_path, *, positions, orders, trade_mode=1):
    function = _mt5_quiescence_function()
    match = re.search(r"\$checkCode = @'\n(.*?)\n'@", function, re.DOTALL)
    assert match is not None
    probe = match.group(1)
    terminal_path = tmp_path / "terminal64.exe"
    fake_mt5 = types.ModuleType("MetaTrader5")
    fake_mt5.ACCOUNT_TRADE_MODE_DEMO = 1
    fake_mt5.initialize = lambda path: True
    fake_mt5.terminal_info = lambda: types.SimpleNamespace(path=str(tmp_path))
    fake_mt5.account_info = lambda: types.SimpleNamespace(trade_mode=trade_mode)
    fake_mt5.positions_get = lambda: positions
    fake_mt5.orders_get = lambda: orders
    fake_mt5.shutdown = lambda: None
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake_mt5)
    output = StringIO()
    with patch.object(sys, "argv", ["mt5-quiescence-check", str(terminal_path)]):
        with redirect_stdout(output):
            with pytest.raises(SystemExit) as exit_result:
                exec(compile(probe, "<mt5-quiescence-check>", "exec"), {})
    return exit_result.value.code, output.getvalue().strip()


def test_mt5_probe_preserves_external_magic_zero_positions_and_orders(monkeypatch, tmp_path):
    external_positions = [types.SimpleNamespace(magic=0) for _ in range(26)]
    external_orders = [types.SimpleNamespace(magic=0)]
    code, state = _run_embedded_mt5_probe(
        monkeypatch, tmp_path, positions=external_positions, orders=external_orders
    )
    assert code == 0
    assert state == "QUIESCENT"


@pytest.mark.parametrize(
    ("positions", "orders"),
    [
        ([types.SimpleNamespace(magic=2609001)], []),
        ([], [types.SimpleNamespace(magic=2609001)]),
        ([types.SimpleNamespace()], []),
        (None, []),
        ([], None),
    ],
)
def test_mt5_probe_blocks_nonzero_or_unverifiable_magic_state(
    monkeypatch, tmp_path, positions, orders
):
    code, state = _run_embedded_mt5_probe(
        monkeypatch, tmp_path, positions=positions, orders=orders
    )
    assert code == 1
    assert state == "BLOCKED"

def test_controller_recovery_terminates_only_owned_app_process_not_process_tree():
    source = SUPERVISOR_PATH.read_text(encoding="utf-8-sig")
    start = source.index("function Stop-ControllerProcess {")
    end = source.index("\n}\n", start) + 3
    stop_function = source[start:end]

    assert "Stop-Process -Id $Process.Id -Force" in stop_function
    assert "$Process.WaitForExit(5000)" in stop_function
    assert "Never use taskkill /T" in stop_function
    assert "taskkill.exe /PID $Process.Id /T /F" not in source
    assert "taskkill.exe /PID $existingController.ProcessId /T /F" not in source


def test_failed_controller_stop_does_not_start_a_second_instance():
    source = SUPERVISOR_PATH.read_text(encoding="utf-8-sig")
    start = source.index("if ($null -ne $existingController) {")
    end = source.index("\n    if ($null -eq $process) {", start)
    existing_instance_flow = source[start:end]

    assert "Stop-ControllerProcess -Process $existingProcess" in existing_instance_flow
    assert "$process = Get-Process -Id $existingController.ProcessId" in existing_instance_flow
    assert "Processo app.py não foi encerrado; nenhuma segunda instância será iniciada." in existing_instance_flow

def test_controller_supervisor_fails_closed_when_windows_process_query_fails():
    source = SUPERVISOR_PATH.read_text(encoding="utf-8-sig")
    start = source.index("$controllerProcessSnapshot = @(Get-CimInstance Win32_Process")
    end = source.index("\n    $existingController =", start)
    query_block = source[source.rfind("    try {", 0, start):end]

    assert "Get-CimInstance Win32_Process -ErrorAction Stop" in query_block
    assert "catch {" in query_block
    assert "evitar uma segunda instância" in query_block
    assert "continue" in query_block
    assert "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue" not in query_block


def test_mt5_supervisor_fails_closed_when_windows_process_query_fails():
    source = MT5_SUPERVISOR_PATH.read_text(encoding="utf-8-sig")
    start = source.index("function Get-ConfiguredMt5Process {")
    end = source.index("\nfunction Get-Mt5AccountSafetyState", start)
    function = source[start:end]

    assert "Get-CimInstance Win32_Process -ErrorAction Stop" in function
    assert "catch {" in function
    assert "evitar instância duplicada" in function
    assert "Write-SupervisorStatus 'ATTENTION'" in function
    assert "throw $reason" in function
    assert "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue" not in function
