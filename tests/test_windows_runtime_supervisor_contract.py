from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SUPERVISOR_PATH = ROOT / "deployment" / "start_controlador_runtime.ps1"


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
