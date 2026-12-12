param([string]$ProjectRoot='C:\Controlador-trade',[string]$PythonExe='python',[string]$RuntimeDir='',[string]$OutputDir='')
$ErrorActionPreference='Stop'
$ProjectRoot=[System.IO.Path]::GetFullPath($ProjectRoot)
if($PythonExe -eq 'python' -or $PythonExe -eq 'python.exe'){$resolvedPython=Get-Command $PythonExe -ErrorAction SilentlyContinue;if($null -eq $resolvedPython -or [string]::IsNullOrWhiteSpace($resolvedPython.Source)){throw "Python não foi encontrado no PATH. Informe -PythonExe com o caminho completo do python.exe."};$PythonExe=$resolvedPython.Source}
if(-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)){throw "Python não encontrado: $PythonExe"}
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
if([string]::IsNullOrWhiteSpace($OutputDir)){$OutputDir=Join-Path $ProjectRoot '.runtime-backups'}
New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
$timestamp=Get-Date -Format 'yyyyMMdd-HHmmss'; $backup=Join-Path $OutputDir "controlador-runtime-$timestamp.zip"
Set-Location $ProjectRoot
& $PythonExe -c "from core.runtime_portability import create_backup; print(create_backup(r'$RuntimeDir',r'$backup'))"
if($LASTEXITCODE -ne 0){throw 'Falha ao criar backup do runtime.'}
