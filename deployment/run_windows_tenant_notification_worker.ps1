param(
    [Parameter(Mandatory = $true)][string]$ProjectRoot,
    [Parameter(Mandatory = $true)][string]$PythonExe,
    [Parameter(Mandatory = $true)][string]$RuntimeDir,
    [Parameter(Mandatory = $true)][string]$HostFactory
)
$ErrorActionPreference = 'Stop'
$ProjectRoot = [System.IO.Path]::GetFullPath($ProjectRoot)
$RuntimeDir = [System.IO.Path]::GetFullPath($RuntimeDir)
$PythonExe = [System.IO.Path]::GetFullPath($PythonExe)
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) { throw "Python não encontrado: $PythonExe" }
if (-not (Test-Path -LiteralPath (Join-Path $ProjectRoot 'integration\windows_tenant_notification_worker_host.py') -PathType Leaf)) {
    throw 'Bridge Windows do worker não encontrada no projeto.'
}
$env:PYTHONPATH = if ([string]::IsNullOrWhiteSpace($env:PYTHONPATH)) { $ProjectRoot } else { "$ProjectRoot;$env:PYTHONPATH" }
$env:CONTROLADOR_TENANT_NOTIFICATION_HOST_FACTORY = $HostFactory
$env:CONTROLADOR_TENANT_NOTIFICATION_HEALTH_FILE = Join-Path $RuntimeDir 'worker-health.json'
$env:CONTROLADOR_TENANT_NOTIFICATION_STOP_FILE = Join-Path $RuntimeDir 'worker.stop'
Set-Location -LiteralPath $ProjectRoot
& $PythonExe -m integration.windows_tenant_notification_worker_host
exit $LASTEXITCODE
