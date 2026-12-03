param(
    [string]$RuntimeDir = (Join-Path $env:ProgramData 'ControladorTrade\notification-worker'),
    [string]$TaskName = 'ControladorTrading-NotificationWorker',
    [int]$GraceSeconds = 45
)
$ErrorActionPreference = 'Stop'
if ($GraceSeconds -lt 5 -or $GraceSeconds -gt 900) { throw 'GraceSeconds deve ficar entre 5 e 900.' }
$RuntimeDir = [System.IO.Path]::GetFullPath($RuntimeDir)
New-Item -ItemType Directory -Force -Path $RuntimeDir | Out-Null
$stopPath = Join-Path $RuntimeDir 'worker.stop'
Set-Content -LiteralPath $stopPath -Value 'stop' -Encoding ASCII
$deadline = (Get-Date).AddSeconds($GraceSeconds)
do {
    Start-Sleep -Seconds 1
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    if ($task.State -ne 'Running') {
        Remove-Item -LiteralPath $stopPath -Force -ErrorAction SilentlyContinue
        Write-Host 'Worker encerrou cooperativamente.'
        exit 0
    }
} while ((Get-Date) -lt $deadline)
Write-EventLog -LogName Application -Source 'ControladorTrade-NotificationWorker' -EntryType Warning -EventId 7103 -Message 'Worker excedeu a janela de encerramento; solicitando parada pelo Agendador de Tarefas.'
Stop-ScheduledTask -TaskName $TaskName
Write-Warning 'O worker excedeu a janela de encerramento e foi interrompido pelo Agendador de Tarefas.'
exit 2
