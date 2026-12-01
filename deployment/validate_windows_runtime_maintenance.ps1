param(
    [string]$ProjectRoot = 'C:\Controlador-trade',
    [string]$PythonExe = 'python',
    [string]$RuntimeDir = '',
    [string]$EvidenceDir = '',
    [string]$TaskPrefix = 'ControladorTrading',
    [int]$StopWaitSeconds = 120,
    [int]$StartWaitSeconds = 120,
    [switch]$ConfirmHostMaintenance
)

$ErrorActionPreference = 'Stop'
if (-not $ConfirmHostMaintenance) {
    throw 'Operação interrompida. Revise o runbook e execute novamente com -ConfirmHostMaintenance.'
}

$ProjectRoot = [System.IO.Path]::GetFullPath($ProjectRoot)
if ([string]::IsNullOrWhiteSpace($RuntimeDir)) {
    $RuntimeDir = Join-Path $ProjectRoot '.runtime'
} elseif (-not [System.IO.Path]::IsPathRooted($RuntimeDir)) {
    $RuntimeDir = Join-Path $ProjectRoot $RuntimeDir
}
$RuntimeDir = [System.IO.Path]::GetFullPath($RuntimeDir)
if ([string]::IsNullOrWhiteSpace($EvidenceDir)) {
    $EvidenceDir = Join-Path (Split-Path -Parent $RuntimeDir) 'runtime-evidence'
}
$EvidenceDir = [System.IO.Path]::GetFullPath($EvidenceDir)
if ($EvidenceDir.StartsWith($RuntimeDir + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase) -or
    $RuntimeDir.StartsWith($EvidenceDir + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase) -or
    $EvidenceDir -eq $RuntimeDir) {
    throw 'EvidenceDir precisa ser separada do RuntimeDir.'
}
if (-not (Test-Path -LiteralPath $ProjectRoot -PathType Container)) { throw "Projeto não encontrado: $ProjectRoot" }
if (-not (Test-Path -LiteralPath $RuntimeDir -PathType Container)) { throw "Runtime não encontrado: $RuntimeDir" }
if ($PythonExe -eq 'python' -or $PythonExe -eq 'python.exe') {
    $resolved = Get-Command $PythonExe -ErrorAction SilentlyContinue
    if ($null -eq $resolved -or [string]::IsNullOrWhiteSpace($resolved.Source)) { throw 'Python não encontrado no PATH.' }
    $PythonExe = $resolved.Source
} elseif (-not [IO.Path]::IsPathRooted($PythonExe)) {
    $candidate = Join-Path $ProjectRoot $PythonExe
    if (Test-Path -LiteralPath $candidate -PathType Leaf) { $PythonExe = [IO.Path]::GetFullPath($candidate) }
}
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) { throw "Python não encontrado: $PythonExe" }

$taskName = "$TaskPrefix-Controlador"
$task = Get-ScheduledTask -TaskName $taskName -ErrorAction Stop
$taskInfo = Get-ScheduledTaskInfo -TaskName $taskName -ErrorAction Stop
New-Item -ItemType Directory -Force -Path $EvidenceDir | Out-Null
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$evidencePath = Join-Path $EvidenceDir "controlador-host-validation-$stamp.json"
$backupOutput = Join-Path $EvidenceDir "backup-validation-$stamp"
New-Item -ItemType Directory -Force -Path $backupOutput | Out-Null
$statusPath = Join-Path $RuntimeDir 'controlador-supervisor-status.json'
$stopPath = Join-Path $RuntimeDir 'controlador.supervisor.stop'
$maintenancePath = Join-Path $RuntimeDir 'maintenance.lock'
$startupLog = Join-Path $RuntimeDir 'controlador-startup.log'
$appStdout = Join-Path $RuntimeDir 'controlador-app.stdout.log'
$appStderr = Join-Path $RuntimeDir 'controlador-app.stderr.log'
$report = [ordered]@{
    schema = 'controlador-host-maintenance-validation/v1'
    started_at = (Get-Date).ToUniversalTime().ToString('o')
    project_root = $ProjectRoot
    runtime_dir = $RuntimeDir
    evidence_dir = $EvidenceDir
    task_name = $taskName
    initial_task_state = [string]$task.State
    initial_task_last_run = $taskInfo.LastRunTime.ToString('o')
    initial_task_last_result = $taskInfo.LastTaskResult
    git_commit = $null
    initial_supervisor = $null
    stop = 'NOT_RUN'
    backup_validation = 'NOT_RUN'
    restart = 'NOT_RUN'
    startup_validation = 'NOT_RUN'
    final_task_state = $null
    runtime_log_hashes = @{}
    runtime_log_checks = @{}
    result = 'FAIL'
    notes = @(
        'A restauração foi testada somente em diretório isolado; o runtime original não foi sobrescrito.',
        'A validação não prova resistência a perda de energia, falha física do disco ou reboot.',
        'REAL permanece bloqueado; nenhuma rota de ordem é chamada.'
    )
}
$maintenanceCreated = $false
$stopRequested = $false
$restartAttempted = $false

function Read-SupervisorState {
    if (-not (Test-Path -LiteralPath $statusPath -PathType Leaf)) { return $null }
    try { return (Get-Content -LiteralPath $statusPath -Raw | ConvertFrom-Json).state }
    catch { throw "Status do supervisor inválido: $($_.Exception.Message)" }
}
function Wait-SupervisorState([string]$Expected, [int]$Seconds) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    do {
        $state = Read-SupervisorState
        if ($state -eq $Expected) { return $true }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline)
    return $false
}
function Get-HashIfPresent([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    # Logs may be held with restrictive sharing flags by the running service.
    # Their optional hash must never prevent the maintenance workflow.
    try { return (Get-FileHash -LiteralPath $Path -Algorithm SHA256 -ErrorAction Stop).Hash }
    catch { return $null }
}
function Get-LogEvidence([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return [ordered]@{ exists = $false; readable = $false; sha256 = $null; bytes = 0; last_write_utc = $null; error_marker_count = $null; attention_marker_count = $null; read_error = $null }
    }
    $item = $null
    try { $item = Get-Item -LiteralPath $Path -ErrorAction Stop } catch {}
    $hash = Get-HashIfPresent $Path
    $tail = @()
    $readError = $null
    try { $tail = @(Get-Content -LiteralPath $Path -Tail 500 -ErrorAction Stop) }
    catch { $readError = $_.Exception.Message }
    $joined = $tail -join "`n"
    return [ordered]@{
        exists = $true
        readable = ($null -eq $readError)
        sha256 = $hash
        bytes = if ($null -ne $item) { $item.Length } else { $null }
        last_write_utc = if ($null -ne $item) { $item.LastWriteTimeUtc.ToString('o') } else { $null }
        error_marker_count = if ($null -eq $readError) { ([regex]::Matches($joined, '(?im)\b(ERROR|FATAL|Traceback)\b')).Count } else { $null }
        attention_marker_count = if ($null -eq $readError) { ([regex]::Matches($joined, '(?im)\bATTENTION\b')).Count } else { $null }
        read_error = $readError
    }
}

# Accept only two explicit entry states:
# 1) normal maintenance: task Running + supervisor HEALTHY + no stale maintenance marker;
# 2) interrupted maintenance recovery: task Ready + maintenance.lock + supervisor STOPPED,
#    no stop marker, and no listener on the runtime port.
$taskState = [string]$task.State
$hasMaintenanceMarker = Test-Path -LiteralPath $maintenancePath -PathType Leaf
$hasStopMarker = Test-Path -LiteralPath $stopPath -PathType Leaf
$portListeners = @(Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue)
$portIsListening = $portListeners.Count -gt 0
$observedSupervisor = Read-SupervisorState
$resumeInterruptedMaintenance = $false
if ($taskState -eq 'Running') {
    if ($hasMaintenanceMarker -or $hasStopMarker -or $observedSupervisor -ne 'HEALTHY') {
        throw "Estado inicial inconsistente: tarefa Running exige supervisor HEALTHY e ausência dos marcadores de manutenção/parada."
    }
} elseif ($taskState -eq 'Ready') {
    if (-not $hasMaintenanceMarker -or $hasStopMarker -or $observedSupervisor -ne 'STOPPED' -or $portIsListening) {
        throw "Retomada recusada: tarefa Ready exige maintenance.lock, supervisor STOPPED, ausência de marcador de parada e porta 8000 sem listener."
    }
    $resumeInterruptedMaintenance = $true
    $maintenanceCreated = $true
    $report.stop = 'PASS_RESUMED_FROM_FAIL_CLOSED'
} else {
    throw "Estado inicial da tarefa não permitido para manutenção: $taskState."
}

try {
    Push-Location $ProjectRoot
    try { $report.git_commit = (& git rev-parse HEAD 2>$null | Select-Object -First 1) } finally { Pop-Location }
    $report.initial_supervisor = $observedSupervisor
    foreach ($path in @($startupLog, $appStdout, $appStderr)) {
        $name = [IO.Path]::GetFileName($path)
        $report.runtime_log_hashes[$name] = Get-HashIfPresent $path
        $report.runtime_log_checks[$name] = Get-LogEvidence $path
    }

    if (-not $resumeInterruptedMaintenance) {
        # Maintenance marker prevents auto-repair while the supervisor receives its graceful stop request.
        New-Item -ItemType File -Force -Path $maintenancePath | Out-Null
        $maintenanceCreated = $true
        New-Item -ItemType File -Force -Path $stopPath | Out-Null
        $stopRequested = $true
        if (-not (Wait-SupervisorState 'STOPPED' $StopWaitSeconds)) {
            throw "Supervisor não confirmou STOPPED em $StopWaitSeconds segundos. Nenhum processo será encerrado à força."
        }
        $taskDeadline = (Get-Date).AddSeconds(30)
        do {
            $taskAfterStop = Get-ScheduledTask -TaskName $taskName -ErrorAction Stop
            if ([string]$taskAfterStop.State -ne 'Running') { break }
            Start-Sleep -Seconds 1
        } while ((Get-Date) -lt $taskDeadline)
        if ([string]$taskAfterStop.State -eq 'Running') {
            throw "Supervisor escreveu STOPPED, mas a tarefa agendada continuou Running. Manutenção interrompida."
        }
        if (Test-Path -LiteralPath $stopPath -PathType Leaf) {
            throw 'Marcador de parada ainda existe após STOPPED; não vou prosseguir.'
        }
        $report.stop = 'PASS'
    }

    Set-Location $ProjectRoot
    $backupArgs = @('-m','deployment.validate_runtime_backup','--runtime-dir',$RuntimeDir,'--output-dir',$backupOutput)
    & $PythonExe @backupArgs
    if ($LASTEXITCODE -ne 0) { throw "Validação de backup/restauração isolada falhou (exit $LASTEXITCODE)." }
    $backupReport = Get-ChildItem -LiteralPath $backupOutput -Filter 'runtime-validation-report-*.json' -File |
        Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 1
    if ($null -eq $backupReport) { throw 'Relatório da validação de backup não foi encontrado.' }
    $backupData = Get-Content -LiteralPath $backupReport.FullName -Raw | ConvertFrom-Json
    if ($backupData.result -ne 'PASS' -or -not $backupData.manifest_verified -or -not $backupData.source_unchanged -or -not $backupData.isolated_restore_verified) {
        throw 'Relatório de backup não contém todas as confirmações obrigatórias.'
    }
    $report.backup_validation = [ordered]@{
        result = 'PASS'
        report = $backupReport.FullName
        backup = $backupData.backup
        restored_files = $backupData.restored_files
        manifest_verified = $backupData.manifest_verified
        source_unchanged = $backupData.source_unchanged
        isolated_restore_verified = $backupData.isolated_restore_verified
    }

    # Restore original service availability only after isolated backup verification succeeds.
    Remove-Item -LiteralPath $maintenancePath -Force
    $maintenanceCreated = $false
    $restartAttempted = $true
    Start-ScheduledTask -TaskName $taskName
    if (-not (Wait-SupervisorState 'HEALTHY' $StartWaitSeconds)) {
        throw "Supervisor não confirmou HEALTHY em $StartWaitSeconds segundos após reinício."
    }
    $report.restart = 'PASS'

    $startupReportPath = Join-Path $EvidenceDir "post-startup-validation-$stamp.json"
    & $PythonExe -m deployment.validate_runtime_startup --base-url 'http://127.0.0.1:8000' --runtime-dir $RuntimeDir --report $startupReportPath
    if ($LASTEXITCODE -ne 0) { throw "Validação pós-inicialização falhou (exit $LASTEXITCODE)." }
    $startupData = Get-Content -LiteralPath $startupReportPath -Raw | ConvertFrom-Json
    if ($startupData.result -ne 'PASS' -or $startupData.order_routes_called -ne $false) {
        throw 'Relatório pós-inicialização não confirmou PASS/read-only.'
    }
    $report.startup_validation = [ordered]@{ result = 'PASS'; report = $startupReportPath; supervisor_state = $startupData.supervisor_state; mode = $startupData.mode; execution_allowed = $startupData.execution_allowed; real = $startupData.real }
    $report.result = 'PASS'
}
catch {
    $report.error = $_.Exception.Message
    if ($restartAttempted) {
        # A failed restart must not leave an unattended retry loop running.
        try {
            New-Item -ItemType File -Force -Path $maintenancePath | Out-Null
            $maintenanceCreated = $true
            New-Item -ItemType File -Force -Path $stopPath | Out-Null
            [void](Wait-SupervisorState 'STOPPED' 45)
        } catch {
            $report.fail_closed_stop = "Não foi possível confirmar parada segura: $($_.Exception.Message)"
        }
    }
    throw
}
finally {
    $report.finished_at = (Get-Date).ToUniversalTime().ToString('o')
    try { $report.final_task_state = [string](Get-ScheduledTask -TaskName $taskName -ErrorAction Stop).State } catch { $report.final_task_state = 'UNKNOWN' }
    foreach ($path in @($startupLog, $appStdout, $appStderr)) {
        $name = [IO.Path]::GetFileName($path)
        try {
            $report.runtime_log_hashes[$name] = Get-HashIfPresent $path
            $report.runtime_log_checks[$name] = Get-LogEvidence $path
        } catch {
            # Evidence collection is best-effort; it must not suppress the host report.
            $report.runtime_log_hashes[$name] = $null
            $report.runtime_log_checks[$name] = [ordered]@{ exists = $null; readable = $false; sha256 = $null; read_error = $_.Exception.Message }
        }
    }
    $report.evidence_file = $evidencePath
    $report | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath $evidencePath -Encoding UTF8
    if ($maintenanceCreated) {
        Write-Warning "Bloqueio de manutenção mantido em $maintenancePath porque a validação não chegou ao reinício seguro. Não apague sem investigar."
    }
    if ($stopRequested -and -not $restartAttempted -and $report.final_task_state -ne 'Running') {
        Write-Warning 'A tarefa permanece parada após falha; consulte o relatório de evidência antes de qualquer ação.'
    }
}
if ($report.result -ne 'PASS') { exit 1 }
Write-Host "VALIDAÇÃO HOST: PASS. Evidência: $evidencePath"
