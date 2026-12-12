param(
    [Parameter(Mandatory = $true)]
    [string]$Mt5TerminalPath,
    [string]$ProjectRoot = 'C:\Controlador-trade',
    [string]$PythonExe = 'python',
    [string]$RuntimeDir = '',
    [int]$RestartDelaySeconds = 10,
    [int]$MaxRestartsPerHour = 6,
    [int]$HealthWaitSeconds = 60,
    [int]$HealthPollSeconds = 5,
    [int]$HealthFailureThreshold = 3
)

$ErrorActionPreference = 'Stop'

# This supervisor may start a terminal, but its connected controller remains DEMO-only.
$env:CONTROLADOR_EXECUTION_PROVIDER = 'ic_markets_mt5_demo'
$env:CONTROLADOR_REAL_EXPLICITLY_ENABLED = 'false'
$env:CONTROLADOR_REAL_EXECUTION_ALLOWED = 'false'
$env:CONTROLADOR_REAL_AUDIT_VERIFIED = 'false'
$env:CONTROLADOR_REAL_RISK_APPROVED = 'false'
$ProjectRoot = [System.IO.Path]::GetFullPath($ProjectRoot)

if ($PythonExe -eq 'python' -or $PythonExe -eq 'python.exe') {
    $resolvedPython = Get-Command $PythonExe -ErrorAction SilentlyContinue
    if ($null -eq $resolvedPython -or [string]::IsNullOrWhiteSpace($resolvedPython.Source)) {
        throw "Python não foi encontrado no PATH. Informe -PythonExe com o caminho completo do python.exe."
    }
    $PythonExe = $resolvedPython.Source
} elseif (-not [System.IO.Path]::IsPathRooted($PythonExe)) {
    $projectPython = Join-Path $ProjectRoot $PythonExe
    if (Test-Path -LiteralPath $projectPython -PathType Leaf) {
        $PythonExe = [System.IO.Path]::GetFullPath($projectPython)
    }
}
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    throw "Python não encontrado: $PythonExe"
}
if ([string]::IsNullOrWhiteSpace($RuntimeDir)) {
    $preferredRuntimeDir = Join-Path $ProjectRoot 'deployment\.runtime'
    $legacyRuntimeDir = Join-Path $ProjectRoot '.runtime'
    if (Test-Path -LiteralPath $preferredRuntimeDir -PathType Container) {
        $RuntimeDir = $preferredRuntimeDir
    } elseif (Test-Path -LiteralPath $legacyRuntimeDir -PathType Container) {
        # Keep an existing legacy state directory instead of silently starting empty.
        $RuntimeDir = $legacyRuntimeDir
    } else {
        $RuntimeDir = $preferredRuntimeDir
    }
} elseif (-not [System.IO.Path]::IsPathRooted($RuntimeDir)) {
    $RuntimeDir = Join-Path $ProjectRoot $RuntimeDir
}
$RuntimeDir = [System.IO.Path]::GetFullPath($RuntimeDir)
New-Item -ItemType Directory -Force -Path $RuntimeDir | Out-Null
$env:PYTHONPATH = if ([string]::IsNullOrWhiteSpace($env:PYTHONPATH)) { $ProjectRoot } else { "$ProjectRoot;$($env:PYTHONPATH)" }
Set-Location $ProjectRoot

$logPath = Join-Path $RuntimeDir 'mt5-supervisor.log'
$statusPath = Join-Path $RuntimeDir 'mt5-supervisor-status.json'
$stopPath = Join-Path $RuntimeDir 'mt5.supervisor.stop'
$maintenanceLockPath = Join-Path $RuntimeDir 'maintenance.lock'
$restartHistoryPath = Join-Path $RuntimeDir 'mt5-supervisor-restart-history.json'
$restartTimes = New-Object System.Collections.Generic.List[datetime]
$script:RestartHistoryValid = $true
$script:RestartHistoryError = ''

function Load-RestartHistory {
    if (-not (Test-Path -LiteralPath $restartHistoryPath -PathType Leaf)) { return }
    try {
        $rawHistory = Get-Content -LiteralPath $restartHistoryPath -Raw -ErrorAction Stop
        if ([string]::IsNullOrWhiteSpace($rawHistory)) {
            throw 'arquivo de histórico vazio'
        }
        $items = $rawHistory | ConvertFrom-Json -ErrorAction Stop
        foreach ($item in @($items)) {
            $parsedTime = [datetime]::MinValue
            if (-not [datetime]::TryParse([string]$item, [ref]$parsedTime)) {
                throw 'timestamp inválido no histórico de reinícios'
            }
            $restartTimes.Add($parsedTime.ToLocalTime())
        }
        $restartTimes.Sort()
    } catch {
        # Corrupt history must never reset the restart budget and enable retries.
        $script:RestartHistoryValid = $false
        $script:RestartHistoryError = $_.Exception.Message
    }
}

function Save-RestartHistory {
    $values = @($restartTimes | ForEach-Object { $_.ToUniversalTime().ToString('o') })
    $tmp = "$restartHistoryPath.tmp"
    $values | ConvertTo-Json | Set-Content -LiteralPath $tmp -Encoding UTF8
    Move-Item -LiteralPath $tmp -Destination $restartHistoryPath -Force
}

Load-RestartHistory
$finalState = 'STOPPED'
$finalReason = 'Supervisor finalizado.'

function Write-SupervisorLog([string]$Message) {
    Add-Content -LiteralPath $logPath -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $Message"
}

function Write-SupervisorStatus([string]$State, [string]$Reason) {
    $payload = @{
        component = 'mt5'
        state = $State
        reason = $Reason
        observed_at = (Get-Date).ToUniversalTime().ToString('o')
        process_name = [System.IO.Path]::GetFileNameWithoutExtension($Mt5TerminalPath)
        restart_count_last_hour = $restartTimes.Count
    } | ConvertTo-Json -Compress
    $tmp = "$statusPath.tmp"
    Set-Content -LiteralPath $tmp -Value $payload -Encoding UTF8
    Move-Item -LiteralPath $tmp -Destination $statusPath -Force
}

function Test-SafeRepairAuthorization {
    param(
        [string]$Action,
        [int]$AttemptsUsed,
        [int]$MaxAttempts,
        [bool]$RequiresHumanSupervision = $false
    )
    $script:LastRepairAuthorizationDiagnostic = ''
    $now = Get-Date
    while ($restartTimes.Count -gt 0 -and $restartTimes[0] -lt $now.AddHours(-1)) {
        $restartTimes.RemoveAt(0)
    }
    $AttemptsUsed = $restartTimes.Count
    $cooldownElapsed = $true
    if ($restartTimes.Count -gt 0) {
        $cooldownElapsed = (($now - $restartTimes[$restartTimes.Count - 1]).TotalSeconds -ge $RestartDelaySeconds)
    }
    $maintenanceLockClear = -not (Test-Path -LiteralPath $maintenanceLockPath -PathType Leaf)
    $executionQuiescent = $false
    $prevalidated = Test-Path -LiteralPath $Mt5TerminalPath -PathType Leaf
    $touchesExecutionState = $false
    $humanRequired = $RequiresHumanSupervision
    if ($Action -eq 'restart_mt5_terminal') {
        $executionQuiescent = ((Get-Mt5AccountSafetyState) -eq 'DEMO')
        $prevalidated = $executionQuiescent
        $touchesExecutionState = -not $executionQuiescent
        $humanRequired = $humanRequired -or -not $executionQuiescent
    }
    $policyPath = Join-Path $ProjectRoot 'deployment\authorize_self_repair.py'
    if (-not (Test-Path -LiteralPath $policyPath -PathType Leaf)) {
        $script:LastRepairAuthorizationDiagnostic = 'política de autorreparo ausente; reparo bloqueado'
        return $false
    }
    try {
        $policyArgs = @(
            $policyPath,
            '--action', $Action,
            '--attempts-used', [string]$AttemptsUsed,
            '--max-attempts', [string]$MaxAttempts,
            '--local-only', 'true',
            '--reversible', 'true',
            '--deterministic', 'true',
            '--prevalidated', ([string]$prevalidated).ToLowerInvariant(),
            '--external-side-effects', 'false',
            '--touches-execution-state', ([string]$touchesExecutionState).ToLowerInvariant(),
            '--requires-human-supervision', ([string]$humanRequired).ToLowerInvariant(),
            '--cooldown-elapsed', ([string]$cooldownElapsed).ToLowerInvariant(),
            '--maintenance-lock-clear', ([string]$maintenanceLockClear).ToLowerInvariant(),
            '--execution-quiescent', ([string]$executionQuiescent).ToLowerInvariant()
        )
        $policyOutput = & $PythonExe @policyArgs 2>&1
        $policyExitCode = $LASTEXITCODE
        $payload = ([string](@($policyOutput | ForEach-Object { [string]$_ } | Select-Object -Last 1))) | ConvertFrom-Json
        $script:LastRepairAuthorizationDiagnostic = [string]$payload.reason
        return ($policyExitCode -eq 0 -and $payload.allowed -eq $true)
    } catch {
        $script:LastRepairAuthorizationDiagnostic = "falha ao avaliar política de autorreparo: $($_.Exception.Message)"
        return $false
    }
}

function Test-Mt5TerminalHealth {
    try {
        $env:PYTHONPATH = if ([string]::IsNullOrWhiteSpace($env:PYTHONPATH)) {
            $ProjectRoot
        } else {
            "$ProjectRoot;$($env:PYTHONPATH)"
        }
        Set-Location $ProjectRoot
        $healthCheckCode = @'
import json, MetaTrader5 as mt5, os, sys
path = sys.argv[1]
reasons = []
try:
    ok = bool(mt5.initialize(path=path))
except Exception as exc:
    print("MT5_HEALTH_DIAGNOSTIC=" + json.dumps({"healthy": False, "initialize": False, "exception": repr(exc)}, ensure_ascii=False))
    raise SystemExit(1)
error = mt5.last_error()
terminal = mt5.terminal_info() if ok else None
account = mt5.account_info() if ok else None
demo_mode = getattr(mt5, "ACCOUNT_TRADE_MODE_DEMO", None)
expected = os.path.normcase(os.path.realpath(path))
actual = os.path.normcase(os.path.realpath(os.path.join(getattr(terminal, "path", ""), os.path.basename(path)))) if terminal else ""
connected = bool(getattr(terminal, "connected", False)) if terminal else False
trade_mode = getattr(account, "trade_mode", None) if account else None
if not ok: reasons.append("initialize_false")
if ok and terminal is None: reasons.append("terminal_info_missing")
if terminal is not None and not connected: reasons.append("terminal_not_connected")
if terminal is not None and actual != expected: reasons.append("configured_terminal_path_mismatch")
if account is None: reasons.append("account_info_missing")
if demo_mode is None: reasons.append("demo_mode_constant_missing")
elif account is not None and trade_mode != demo_mode: reasons.append("account_not_confirmed_demo")
healthy = bool(ok and terminal is not None and connected and actual == expected and account is not None and demo_mode is not None and trade_mode == demo_mode)
print("MT5_HEALTH_DIAGNOSTIC=" + json.dumps({
    "healthy": healthy, "initialize": ok, "last_error": repr(error),
    "terminal_connected": connected, "terminal_reported_path": getattr(terminal, "path", None) if terminal else None,
    "expected_path": expected, "actual_path": actual, "account_info_present": account is not None,
    "trade_mode": trade_mode, "demo_mode": demo_mode, "reasons": reasons
}, ensure_ascii=False))
try:
    mt5.shutdown()
except Exception:
    pass
raise SystemExit(0 if healthy else 1)
'@
        $encodedHealthCode = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($healthCheckCode))
        $oneLineHealthCode = "import base64;exec(compile(base64.b64decode('$encodedHealthCode'),'<mt5-health>','exec'))"
        $healthOutput = & $PythonExe -c $oneLineHealthCode $Mt5TerminalPath 2>&1
        $healthExitCode = $LASTEXITCODE
        $script:LastMt5HealthDiagnostic = (@($healthOutput | ForEach-Object { [string]$_ }) -join ' ')
        return ($healthExitCode -eq 0)
    } catch {
        $script:LastMt5HealthDiagnostic = "Falha ao executar diagnóstico MT5: $($_.Exception.Message)"
        return $false
    }
}

function Get-ConfiguredMt5Process {
    # Fail closed if multiple matching instances make ownership ambiguous.
    $configuredPath = [System.IO.Path]::GetFullPath($Mt5TerminalPath)
    try {
        $processSnapshot = @(Get-CimInstance Win32_Process -ErrorAction Stop)
    } catch {
        $reason = "Não foi possível enumerar processos do Windows; inicialização do MT5 bloqueada para evitar instância duplicada: $($_.Exception.Message)"
        Write-SupervisorStatus 'ATTENTION' $reason
        Write-SupervisorLog $reason
        throw $reason
    }
    $candidates = @($processSnapshot |
        Where-Object {
            $_.Name -ieq ([System.IO.Path]::GetFileName($configuredPath)) -and
            -not [string]::IsNullOrWhiteSpace($_.ExecutablePath) -and
            [string]::Equals(
                [System.IO.Path]::GetFullPath($_.ExecutablePath),
                $configuredPath,
                [System.StringComparison]::OrdinalIgnoreCase
            )
        })
    if ($candidates.Count -gt 1) {
        $reason = 'Mais de uma instância corresponde ao terminal MT5 configurado; estado ambíguo, nenhuma instância será encerrada.'
        Write-SupervisorStatus 'FAILED' $reason
        throw $reason
    }
    if ($candidates.Count -eq 0) { return $null }
    return Get-Process -Id $candidates[0].ProcessId -ErrorAction SilentlyContinue
}

function Get-Mt5AccountSafetyState {
    # A terminal may be stopped automatically only when its configured account is explicitly confirmed DEMO.
    try {
        $accountCheckCode = @'
import MetaTrader5 as mt5, os, sys
path = sys.argv[1]
state = "UNKNOWN"
try:
    ok = mt5.initialize(path=path)
    terminal = mt5.terminal_info() if ok else None
    account = mt5.account_info() if ok else None
    demo_mode = getattr(mt5, "ACCOUNT_TRADE_MODE_DEMO", None)
    expected = os.path.normcase(os.path.realpath(path))
    actual = os.path.normcase(os.path.realpath(os.path.join(getattr(terminal, "path", ""), os.path.basename(path)))) if terminal else ""
    positions = mt5.positions_get() if ok and account is not None else None
    orders = mt5.orders_get() if ok and account is not None else None
    if ok and terminal is not None and actual == expected and account is not None and demo_mode is not None:
        if getattr(account, "trade_mode", None) != demo_mode:
            state = "NON_DEMO"
        elif positions is None or orders is None:
            state = "UNKNOWN"
        elif len(positions) > 0 or len(orders) > 0:
            state = "DEMO_WITH_OPEN_TRADES"
        else:
            state = "DEMO"
finally:
    mt5.shutdown()
print(state)
'@
        $encodedAccountCode = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($accountCheckCode))
        $oneLineAccountCode = "import base64;exec(compile(base64.b64decode('$encodedAccountCode'),'<mt5-account-safety>','exec'))"
        $result = & $PythonExe -c $oneLineAccountCode $Mt5TerminalPath 2>$null
        if ($LASTEXITCODE -ne 0) { return 'UNKNOWN' }
        $state = [string]($result | Select-Object -Last 1)
        if ($state.Trim() -in @('DEMO', 'DEMO_WITH_OPEN_TRADES', 'NON_DEMO', 'UNKNOWN')) { return $state.Trim() }
        return 'UNKNOWN'
    } catch {
        return 'UNKNOWN'
    }
}

function Stop-Mt5Process {
    param(
        [System.Diagnostics.Process]$Process,
        [switch]$ControlledStop
    )
    if ($null -eq $Process -or $Process.HasExited) { return $true }
    $accountSafetyState = Get-Mt5AccountSafetyState
    if ($accountSafetyState -notin @('DEMO', 'DEMO_WITH_OPEN_TRADES') -or
        ($accountSafetyState -eq 'DEMO_WITH_OPEN_TRADES' -and -not $ControlledStop)) {
        $reason = "MT5 não será encerrado automaticamente: conta, posições ou ordens não confirmadas em estado seguro (estado=$accountSafetyState)."
        Write-SupervisorLog $reason
        Write-SupervisorStatus 'ATTENTION' $reason
        return $false
    }

    if (-not $ControlledStop) {
        if (-not (Test-SafeRepairAuthorization -Action 'restart_mt5_terminal' -AttemptsUsed $restartTimes.Count -MaxAttempts $MaxRestartsPerHour)) {
            $reason = "Reparo automático do MT5 bloqueado pela política: $script:LastRepairAuthorizationDiagnostic"
            Write-SupervisorLog $reason
            Write-SupervisorStatus 'ATTENTION' $reason
            return $false
        }
    }

    if ($ControlledStop) {
        Write-SupervisorLog "Parada controlada solicitada; terminal confirmado DEMO (estado=$accountSafetyState)."
    } else {
        Write-SupervisorLog "MT5 DEMO sem posições/ordens abertas não passou no health gate; política autorizou encerramento do PID $($Process.Id)."
    }
    & taskkill.exe /PID $Process.Id /T /F 2>$null | Out-Null
    Start-Sleep -Seconds 3
    return $true
}

function Wait-Mt5Health {
    param([int]$WaitSeconds)
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-Path -LiteralPath $stopPath -PathType Leaf) { return $false }
        if (Test-Mt5TerminalHealth) { return $true }
        Start-Sleep -Seconds $HealthPollSeconds
    }
    return $false
}

if (-not (Test-Path -LiteralPath $Mt5TerminalPath -PathType Leaf)) {
    $finalState = 'FAILED'
    $finalReason = 'MT5 terminal não encontrado.'
    Write-SupervisorStatus $finalState $finalReason
    throw "MT5 terminal não encontrado: $Mt5TerminalPath"
}

Write-SupervisorLog 'Supervisor MT5 iniciado.'
while (-not (Test-Path -LiteralPath $stopPath -PathType Leaf)) {
    if (-not $script:RestartHistoryValid) {
        $reason = "Histórico de reinícios inválido; recuperação automática bloqueada até correção manual: $script:RestartHistoryError"
        Write-SupervisorLog $reason
        Write-SupervisorStatus 'ATTENTION' $reason
        while (-not (Test-Path -LiteralPath $stopPath -PathType Leaf)) {
            Start-Sleep -Seconds 30
        }
        $finalState = 'STOPPED'
        $finalReason = 'Parada controlada após bloqueio por histórico de reinícios inválido.'
        break
    }
    $processName = [System.IO.Path]::GetFileNameWithoutExtension($Mt5TerminalPath)
    $process = Get-ConfiguredMt5Process

    if ($null -ne $process) {
        Write-SupervisorStatus 'STARTING' 'Processo MT5 encontrado; validando conexão do terminal e conta DEMO.'
        if (Wait-Mt5Health -WaitSeconds $HealthWaitSeconds) {
            Write-SupervisorStatus 'HEALTHY' 'MT5 em execução, terminal conectado e conta DEMO confirmada.'
            $healthFailures = 0
            while (-not $process.HasExited) {
                if (Test-Path -LiteralPath $stopPath -PathType Leaf) {
                    Write-SupervisorLog 'Parada controlada detectada enquanto o MT5 estava saudável.'
                    if (Stop-Mt5Process -Process $process -ControlledStop) {
                        break
                    }
                    Write-SupervisorLog 'Parada controlada bloqueada por segurança; supervisor continuará monitorando.'
                    Remove-Item -LiteralPath $stopPath -Force -ErrorAction SilentlyContinue
                    Start-Sleep -Seconds 30
                    continue
                }
                if (Test-Mt5TerminalHealth) {
                    $healthFailures = 0
                } else {
                    $healthFailures++
                    Write-SupervisorLog "Health do MT5 falhou ($healthFailures/$HealthFailureThreshold) enquanto o processo permanecia ativo."
                    if ($healthFailures -ge $HealthFailureThreshold) {
                        if (-not [string]::IsNullOrWhiteSpace($script:LastMt5HealthDiagnostic)) {
                        Write-SupervisorLog "Diagnóstico do health gate MT5: $script:LastMt5HealthDiagnostic"
                    }
                    Write-SupervisorLog 'Health do MT5 permaneceu indisponível; iniciando recuperação supervisionada.'
                        if (Stop-Mt5Process -Process $process) {
                            break
                        }
                        $healthFailures = 0
                        Start-Sleep -Seconds 30
                        continue
                    }
                }
                Start-Sleep -Seconds $HealthPollSeconds
            }
            if (Test-Path -LiteralPath $stopPath -PathType Leaf) { break }
        } else {
            if (Test-Path -LiteralPath $stopPath -PathType Leaf) { break }
            if (-not [string]::IsNullOrWhiteSpace($script:LastMt5HealthDiagnostic)) {
                Write-SupervisorLog "Diagnóstico do health gate MT5: $script:LastMt5HealthDiagnostic"
            }
            if (-not (Stop-Mt5Process -Process $process)) {
                Start-Sleep -Seconds 30
                continue
            }
        }
    }

    $now = Get-Date
    while ($restartTimes.Count -gt 0 -and $restartTimes[0] -lt $now.AddHours(-1)) {
        $restartTimes.RemoveAt(0)
    }

    if ($restartTimes.Count -ge $MaxRestartsPerHour) {
        Write-SupervisorLog "Limite de reinícios atingido ($MaxRestartsPerHour/h). MT5 entra em espera controlada; o supervisor continuará ativo."
        $finalState = 'RECOVERING'
        $finalReason = 'RESTART_LIMIT_EXCEEDED; aguardando cooldown para nova tentativa'
        Write-SupervisorStatus $finalState $finalReason

        # Keep supervision alive without retrying in a tight loop. Resume when
        # the oldest restart falls outside the one-hour rolling window.
        $retryAt = $restartTimes[0].AddHours(1)
        while ((Get-Date) -lt $retryAt) {
            if (Test-Path -LiteralPath $stopPath -PathType Leaf) { break }
            $remainingSeconds = [int][Math]::Ceiling(($retryAt - (Get-Date)).TotalSeconds)
            if ($remainingSeconds -le 0) { break }
            Start-Sleep -Seconds ([Math]::Min(60, $remainingSeconds))
        }
        if (Test-Path -LiteralPath $stopPath -PathType Leaf) {
            $finalState = 'STOPPED'
            $finalReason = 'Parada controlada durante espera de recuperação.'
            break
        }
        continue
    }

    if (-not (Test-SafeRepairAuthorization -Action 'start_mt5_terminal' -AttemptsUsed $restartTimes.Count -MaxAttempts $MaxRestartsPerHour)) {
        $reason = "Inicialização automática do MT5 bloqueada pela política: $script:LastRepairAuthorizationDiagnostic"
        Write-SupervisorLog $reason
        Write-SupervisorStatus 'ATTENTION' $reason
        Start-Sleep -Seconds 30
        continue
    }
    Write-SupervisorLog 'MT5 não está saudável; política autorizou inicialização/reinício controlado.'
    Start-Process -FilePath $Mt5TerminalPath -WorkingDirectory (Split-Path -Parent $Mt5TerminalPath) | Out-Null
    $restartTimes.Add($now)
    Save-RestartHistory
    Write-SupervisorStatus 'STARTING' 'MT5 iniciado pelo supervisor; aguardando health gate DEMO.'

    if (Wait-Mt5Health -WaitSeconds $HealthWaitSeconds) {
        Write-SupervisorLog 'MT5 saudável: terminal conectado e conta DEMO confirmada.'
        Write-SupervisorStatus 'HEALTHY' 'MT5 em execução, terminal conectado e conta DEMO confirmada.'
        $healthFailures = 0
        $processAfterStart = Get-ConfiguredMt5Process
        while ($null -ne $processAfterStart -and -not $processAfterStart.HasExited) {
            if (Test-Path -LiteralPath $stopPath -PathType Leaf) {
                Write-SupervisorLog 'Parada controlada detectada enquanto o MT5 estava saudável.'
                if (Stop-Mt5Process -Process $processAfterStart -ControlledStop) {
                    break
                }
                Write-SupervisorLog 'Parada controlada bloqueada por segurança; supervisor continuará monitorando.'
                Remove-Item -LiteralPath $stopPath -Force -ErrorAction SilentlyContinue
                Start-Sleep -Seconds 30
                continue
            }
            if (Test-Mt5TerminalHealth) {
                $healthFailures = 0
            } else {
                $healthFailures++
                Write-SupervisorLog "Health do MT5 falhou ($healthFailures/$HealthFailureThreshold) enquanto o processo permanecia ativo."
                if ($healthFailures -ge $HealthFailureThreshold) {
                    if (-not [string]::IsNullOrWhiteSpace($script:LastMt5HealthDiagnostic)) {
                        Write-SupervisorLog "Diagnóstico do health gate MT5: $script:LastMt5HealthDiagnostic"
                    }
                    Write-SupervisorLog 'Health do MT5 permaneceu indisponível; iniciando recuperação supervisionada.'
                    if (Stop-Mt5Process -Process $processAfterStart) {
                        break
                    }
                    $healthFailures = 0
                    Start-Sleep -Seconds 30
                    continue
                }
            }
            Start-Sleep -Seconds $HealthPollSeconds
            $processAfterStart = Get-ConfiguredMt5Process
        }
        if (Test-Path -LiteralPath $stopPath -PathType Leaf) { break }
        if ($null -ne $processAfterStart -and -not $processAfterStart.HasExited) { continue }
    }

    $processAfterStart = Get-ConfiguredMt5Process
    if ($null -ne $processAfterStart) {
        if (-not (Stop-Mt5Process -Process $processAfterStart)) {
            Start-Sleep -Seconds 30
            continue
        }
    }
    if (-not [string]::IsNullOrWhiteSpace($script:LastMt5HealthDiagnostic)) {
        Write-SupervisorLog "Diagnóstico do health gate MT5: $script:LastMt5HealthDiagnostic"
    }
    Write-SupervisorLog "MT5 não alcançou o health gate em $HealthWaitSeconds s; nova tentativa após backoff."
    Write-SupervisorStatus 'RECOVERING' 'MT5 sem health DEMO; nova tentativa após backoff.'
    Start-Sleep -Seconds $RestartDelaySeconds
}

if (Test-Path -LiteralPath $stopPath -PathType Leaf) {
    Write-SupervisorLog 'Parada controlada solicitada pelo marcador do runtime.'
    Remove-Item -LiteralPath $stopPath -Force -ErrorAction SilentlyContinue
}
Write-SupervisorStatus $finalState $finalReason
