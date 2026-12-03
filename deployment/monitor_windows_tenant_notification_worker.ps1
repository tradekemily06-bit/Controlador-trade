param(
    [Parameter(Mandatory = $true)][string]$RuntimeDir,
    [int]$StaleAfterSeconds = 45
)
$ErrorActionPreference = 'Stop'
if ($StaleAfterSeconds -lt 15 -or $StaleAfterSeconds -gt 600) { throw 'StaleAfterSeconds deve ficar entre 15 e 600.' }
$RuntimeDir = [System.IO.Path]::GetFullPath($RuntimeDir)
$healthPath = Join-Path $RuntimeDir 'worker-health.json'
$statePath = Join-Path $RuntimeDir 'monitor-state.json'
$source = 'ControladorTrade-NotificationWorker'
$now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
$healthy = $false
$reason = 'heartbeat ausente'
try {
    if (Test-Path -LiteralPath $healthPath -PathType Leaf) {
        $health = Get-Content -LiteralPath $healthPath -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
        $age = $now - [double]$health.observed_at_unix
        if ($health.schema -ne 1) { $reason = 'schema de heartbeat desconhecido' }
        elseif ($age -lt -5) { $reason = 'heartbeat com relógio futuro' }
        elseif ($age -gt $StaleAfterSeconds) { $reason = "heartbeat obsoleto: $([math]::Round($age,1))s" }
        elseif ($health.state -ne 'RUNNING') { $reason = "worker em estado $($health.state)" }
        elseif ($health.healthy -ne $true -or $health.running -ne $true) { $reason = 'worker não saudável' }
        else { $healthy = $true; $reason = 'worker saudável' }
    }
} catch {
    $reason = "heartbeat inválido: $($_.Exception.GetType().Name)"
}
$previous = $null
if (Test-Path -LiteralPath $statePath -PathType Leaf) {
    try { $previous = (Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json).state } catch { $previous = 'UNKNOWN' }
}
$current = if ($healthy) { 'HEALTHY' } else { 'UNHEALTHY' }
if ($previous -ne $current) {
    if ($healthy) {
        Write-EventLog -LogName Application -Source $source -EntryType Information -EventId 7102 -Message "Notification worker recuperou: $reason"
    } else {
        Write-EventLog -LogName Application -Source $source -EntryType Error -EventId 7101 -Message "Notification worker indisponível: $reason"
    }
}
$payload = @{ state = $current; reason = $reason; observed_at_utc = [DateTimeOffset]::UtcNow.ToString('o') } | ConvertTo-Json -Compress
$tmp = "$statePath.tmp"
Set-Content -LiteralPath $tmp -Value $payload -Encoding UTF8
Move-Item -LiteralPath $tmp -Destination $statePath -Force
if (-not $healthy) { exit 2 }
exit 0
