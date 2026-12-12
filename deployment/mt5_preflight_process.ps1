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
        if ($completed) {
            # Complete stream/exit bookkeeping after the bounded wait already succeeded.
            $process.WaitForExit()
            $process.Refresh()
        }
        if ($timedOut) {
            # Kill only the Python preflight process represented by this owned Process handle.
            # Do not kill its process tree: MetaTrader5.initialize may have started or attached
            # a terminal process that must remain alive for the independent MT5 supervisor.
            $process.Kill()
            if (-not $process.WaitForExit(5000)) {
                throw "Timeout: não foi possível confirmar o encerramento do subprocesso de pré-verificação PID $($process.Id)."
            }
        }
        $stdout = if (Test-Path -LiteralPath $stdoutPath -PathType Leaf) { Get-Content -LiteralPath $stdoutPath -Raw -ErrorAction SilentlyContinue } else { '' }
        $stderr = if (Test-Path -LiteralPath $stderrPath -PathType Leaf) { Get-Content -LiteralPath $stderrPath -Raw -ErrorAction SilentlyContinue } else { '' }
        $exitCode = $null
        if (-not $timedOut) {
            $process.Refresh()
            $exitCode = $process.ExitCode
            if ($null -eq $exitCode) {
                throw "O subprocesso PID $($process.Id) terminou, mas o código de saída não pôde ser obtido."
            }
        }
        return [pscustomobject]@{
            ProcessId = $process.Id
            TimedOut = $timedOut
            ExitCode = $exitCode
            KillExitCode = $killExitCode
            StdOut = [string]$stdout
            StdErr = [string]$stderr
        }
    } finally {
        if ($null -ne $process) { $process.Dispose() }
        Remove-Item -LiteralPath $stdoutPath, $stderrPath -Force -ErrorAction SilentlyContinue
    }
}
