function Invoke-ControlledPreflightProcess {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string]$ArgumentLine,
        [Parameter(Mandatory = $true)][string]$WorkingDirectory,
        [Parameter(Mandatory = $true)][ValidateRange(1, 2147483647)][int]$TimeoutMilliseconds
    )
    $token = [guid]::NewGuid().ToString('N')
    $stdoutPath = Join-Path ([System.IO.Path]::GetTempPath()) "controlador-mt5-preflight-$token.stdout"
    $stderrPath = Join-Path ([System.IO.Path]::GetTempPath()) "controlador-mt5-preflight-$token.stderr"
    $process = $null
    try {
        $process = Start-Process -FilePath $FilePath -ArgumentList $ArgumentLine -WorkingDirectory $WorkingDirectory -NoNewWindow -PassThru -RedirectStandardOutput $stdoutPath -RedirectStandardError $stderrPath
        $completed = $process.WaitForExit($TimeoutMilliseconds)
        $timedOut = -not $completed
        $killExitCode = $null
        if ($timedOut) {
            $taskkillPath = Join-Path $env:SystemRoot 'System32\taskkill.exe'
            if (-not (Test-Path -LiteralPath $taskkillPath -PathType Leaf)) {
                throw 'taskkill.exe não está disponível; encerramento por nome não será tentado.'
            }
            # PID is obtained from this exact Start-Process call; /T targets only its descendants.
            $null = & $taskkillPath /PID ([string]$process.Id) /T /F 2>&1
            $killExitCode = $LASTEXITCODE
            if (-not $process.WaitForExit(5000)) {
                throw "Timeout: não foi possível confirmar o encerramento da árvore do subprocesso PID $($process.Id) (taskkill exit=$killExitCode)."
            }
        }
        $stdout = if (Test-Path -LiteralPath $stdoutPath -PathType Leaf) { Get-Content -LiteralPath $stdoutPath -Raw -ErrorAction SilentlyContinue } else { '' }
        $stderr = if (Test-Path -LiteralPath $stderrPath -PathType Leaf) { Get-Content -LiteralPath $stderrPath -Raw -ErrorAction SilentlyContinue } else { '' }
        return [pscustomobject]@{
            ProcessId = $process.Id
            TimedOut = $timedOut
            ExitCode = if ($timedOut) { $null } else { $process.ExitCode }
            KillExitCode = $killExitCode
            StdOut = [string]$stdout
            StdErr = [string]$stderr
        }
    } finally {
        if ($null -ne $process) { $process.Dispose() }
        Remove-Item -LiteralPath $stdoutPath, $stderrPath -Force -ErrorAction SilentlyContinue
    }
}
