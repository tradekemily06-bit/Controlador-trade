param(
    [string]$RuntimeDir = (Join-Path $env:ProgramData 'ControladorTrade\notification-worker'),
    [string]$TaskPrefix = 'ControladorTrading',
    [string]$ServiceAccount = 'NT AUTHORITY\\LOCAL SERVICE',
    [int]$TimeoutSeconds = 180,
    [switch]$ForceRestartDrill
)
$ErrorActionPreference = 'Stop'
if ($TimeoutSeconds -lt 30 -or $TimeoutSeconds -gt 900) { throw 'TimeoutSeconds deve ficar entre 30 e 900.' }
$workerName = "$TaskPrefix-NotificationWorker"
$monitorName = "$TaskPrefix-NotificationWorker-Health"
$runtime = [System.IO.Path]::GetFullPath($RuntimeDir)
$healthPath = Join-Path $runtime 'worker-health.json'
$checks = New-Object System.Collections.Generic.List[object]
function Add-Check([string]$Name, [bool]$Ok, [string]$Detail) {
    $checks.Add([pscustomobject]@{ check = $Name; ok = $Ok; detail = $Detail })
}
$worker = Get-ScheduledTask -TaskName $workerName -ErrorAction SilentlyContinue
$monitor = Get-ScheduledTask -TaskName $monitorName -ErrorAction SilentlyContinue
Add-Check 'worker-task-registered' ($null -ne $worker) $workerName
Add-Check 'monitor-task-registered' ($null -ne $monitor) $monitorName
if ($null -ne $worker) {
    $principalOk = $worker.Principal.UserId -eq 'NT AUTHORITY\LOCAL SERVICE' -and $worker.Principal.RunLevel -eq 'Limited'
    Add-Check 'worker-least-privilege-principal' $principalOk "$($worker.Principal.UserId) / $($worker.Principal.RunLevel)"
    $startupOk = @($worker.Triggers | Where-Object { $_.CimClass.CimClassName -match 'BootTrigger' }).Count -gt 0
    Add-Check 'worker-starts-at-boot' $startupOk 'AtStartup trigger'
    $restartOk = $worker.Settings.RestartCount -ge 1 -and $worker.Settings.RestartInterval.TotalMinutes -le 5
    Add-Check 'worker-restart-policy' $restartOk "RestartCount=$($worker.Settings.RestartCount); interval=$($worker.Settings.RestartInterval)"
}
if ($null -ne $monitor) {
    $monitorPrincipalOk = $monitor.Principal.UserId -eq 'SYSTEM'
    Add-Check 'monitor-runs-independently-as-system' $monitorPrincipalOk $monitor.Principal.UserId
    $monitorBootOk = @($monitor.Triggers | Where-Object { $_.CimClass.CimClassName -match 'BootTrigger' }).Count -gt 0
    Add-Check 'monitor-starts-at-boot' $monitorBootOk 'AtStartup trigger'
}
if (Test-Path -LiteralPath $healthPath -PathType Leaf) {
    try {
        $health = Get-Content -LiteralPath $healthPath -Raw | ConvertFrom-Json
        $age = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - [double]$health.observed_at_unix
        $healthy = $health.state -eq 'RUNNING' -and $health.healthy -eq $true -and $age -le 45
        Add-Check 'worker-health-heartbeat' $healthy "state=$($health.state); age=$([math]::Round($age,1))s; pid=$($health.pid)"
    } catch { Add-Check 'worker-health-heartbeat' $false $_.Exception.GetType().Name }
} else {
    Add-Check 'worker-health-heartbeat' $false 'heartbeat ainda não existe'
}
if ($ForceRestartDrill) {
    if ($null -eq $worker -or -not (Test-Path -LiteralPath $healthPath -PathType Leaf)) {
        throw 'Não é possível executar o drill sem a tarefa e o heartbeat inicial.'
    }
    $before = Get-Content -LiteralPath $healthPath -Raw | ConvertFrom-Json
    $oldPid = [int]$before.pid
    if ($oldPid -le 0 -or -not (Get-Process -Id $oldPid -ErrorAction SilentlyContinue)) {
        throw 'PID do worker não está ativo; drill abortado sem encerrar processo.'
    }
    Write-Warning "DRILL DESTRUTIVO: encerrando à força apenas o processo worker PID $oldPid."
    Stop-Process -Id $oldPid -Force
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $recovered = $false
    do {
        Start-Sleep -Seconds 3
        try {
            $current = Get-Content -LiteralPath $healthPath -Raw | ConvertFrom-Json
            if ([int]$current.pid -ne $oldPid -and $current.state -eq 'RUNNING' -and $current.healthy -eq $true) {
                $recovered = $true
                break
            }
        } catch {}
    } while ((Get-Date) -lt $deadline)
    Add-Check 'forced-kill-auto-restart' $recovered "old_pid=$oldPid; new_pid=$(if ($current) { $current.pid } else { 'unknown' })"
}
$checks | Format-Table -AutoSize
$failed = @($checks | Where-Object { -not $_.ok })
if ($failed.Count -gt 0) { exit 2 }
exit 0
