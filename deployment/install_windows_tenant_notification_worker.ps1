param(
    [Parameter(Mandatory = $true)][string]$ProjectRoot,
    [Parameter(Mandatory = $true)][string]$PythonExe,
    [Parameter(Mandatory = $true)][string]$HostFactory,
    [string]$RuntimeDir = (Join-Path $env:ProgramData 'ControladorTrade\notification-worker'),
    [string]$TaskPrefix = 'ControladorTrading',
    [string]$ServiceAccount = 'NT AUTHORITY\LOCAL SERVICE'
)
$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Execute uma única vez em PowerShell elevado para registrar as tarefas e ACLs.'
}
$ProjectRoot = [System.IO.Path]::GetFullPath($ProjectRoot)
$PythonExe = [System.IO.Path]::GetFullPath($PythonExe)
$RuntimeDir = [System.IO.Path]::GetFullPath($RuntimeDir)
if (-not (Test-Path -LiteralPath $ProjectRoot -PathType Container)) { throw "ProjectRoot não encontrado: $ProjectRoot" }
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) { throw "Python não encontrado: $PythonExe" }
if ([string]::IsNullOrWhiteSpace($ServiceAccount) -or $ServiceAccount -in @('SYSTEM', 'NT AUTHORITY\SYSTEM', 'BUILTIN\Administrators', 'Administrators')) {
    throw 'A conta do worker deve ser uma identidade de serviço não administrativa (LOCAL SERVICE por padrão ou identidade de serviço aprovada).'
}
if ($HostFactory -notmatch '^[A-Za-z_]\w*(\.[A-Za-z_]\w*)*:[A-Za-z_]\w*$') { throw 'HostFactory deve ser module.path:callable.' }
$runner = Join-Path $ProjectRoot 'deployment\run_windows_tenant_notification_worker.ps1'
$monitor = Join-Path $ProjectRoot 'deployment\monitor_windows_tenant_notification_worker.ps1'
$bridge = Join-Path $ProjectRoot 'integration\windows_tenant_notification_worker_host.py'
foreach ($file in @($runner, $monitor, $bridge)) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "Arquivo obrigatório ausente: $file" }
}
$env:PYTHONPATH = if ([string]::IsNullOrWhiteSpace($env:PYTHONPATH)) { $ProjectRoot } else { "$ProjectRoot;$env:PYTHONPATH" }
$check = "import importlib; m,a='$($HostFactory.Split(':')[0])','$($HostFactory.Split(':')[1])'; assert callable(getattr(importlib.import_module(m),a))"
& $PythonExe -c $check
if ($LASTEXITCODE -ne 0) { throw 'A fábrica do host não pôde ser importada. Nenhuma tarefa foi registrada.' }

New-Item -ItemType Directory -Force -Path $RuntimeDir | Out-Null
# Do not recursively grant access to the whole repository: it may contain local
# configuration or developer-only files. Install code and Python in an approved
# read-only shared location already readable by the selected service identity.
if ($ProjectRoot -match '^[A-Za-z]:\\Users\\[^\\]+(\\|$)' -or $ProjectRoot -match '^[A-Za-z]:\\Documents and Settings\\[^\\]+(\\|$)') {
    throw 'ProjectRoot está dentro de um perfil de usuário. Instale o código em uma pasta compartilhada protegida (por exemplo, Program Files).'
}
if ($PythonExe -match '^[A-Za-z]:\\Users\\[^\\]+(\\|$)' -or $PythonExe -match '^[A-Za-z]:\\Documents and Settings\\[^\\]+(\\|$)') {
    throw 'Python está dentro de um perfil de usuário. Use uma instalação compartilhada acessível à conta de serviço.'
}
& icacls.exe $RuntimeDir /inheritance:r /grant "$($ServiceAccount):(OI)(CI)M" 'SYSTEM:(OI)(CI)F' 'BUILTIN\Administrators:(OI)(CI)F' /T /C | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Não foi possível aplicar ACL restrita ao diretório de runtime.' }

$eventSource = 'ControladorTrade-NotificationWorker'
if (-not [System.Diagnostics.EventLog]::SourceExists($eventSource)) { New-EventLog -LogName Application -Source $eventSource }
$workerName = "$TaskPrefix-NotificationWorker"
$monitorName = "$TaskPrefix-NotificationWorker-Health"
$workerArgs = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + $runner + '" -ProjectRoot "' + $ProjectRoot + '" -PythonExe "' + $PythonExe + '" -RuntimeDir "' + $RuntimeDir + '" -HostFactory "' + $HostFactory + '"'
$monitorArgs = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + $monitor + '" -RuntimeDir "' + $RuntimeDir + '"'
$workerAction = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $workerArgs
$monitorAction = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $monitorArgs
$workerPrincipal = New-ScheduledTaskPrincipal -UserId $ServiceAccount -LogonType ServiceAccount -RunLevel Limited
$monitorPrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$startup = New-ScheduledTaskTrigger -AtStartup
$monitorTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1) -RepetitionDuration (New-TimeSpan -Days 3650)
$workerSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -RestartCount 10 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
$monitorSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2)
Register-ScheduledTask -TaskName $workerName -Action $workerAction -Trigger $startup -Principal $workerPrincipal -Settings $workerSettings -Description 'Worker independente de notificações tenant-aware do Controlador Trade.' -Force | Out-Null
Register-ScheduledTask -TaskName $monitorName -Action $monitorAction -Trigger @($startup,$monitorTrigger) -Principal $monitorPrincipal -Settings $monitorSettings -Description 'Monitor independente do heartbeat do worker de notificações.' -Force | Out-Null
Start-ScheduledTask -TaskName $workerName
Start-ScheduledTask -TaskName $monitorName
Write-Host "Tarefas instaladas: $workerName e $monitorName"
Write-Host "Conta do worker: $ServiceAccount; monitor: SYSTEM; estado gravado em $RuntimeDir"
Write-Host 'O worker só ficará saudável quando a fábrica real do host conectar os serviços autorizados.'
Write-Host 'O Event Log Application recebe eventos 7101 (degradado/obsoleto) e 7102 (recuperado).'
