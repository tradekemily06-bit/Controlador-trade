$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'mt5_preflight_process.ps1')
$testRoot = Join-Path $env:TEMP ("controlador-preflight-test-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $testRoot -Force | Out-Null
$powerShellExe = Join-Path $PSHOME 'powershell.exe'
$childPidFile = Join-Path $testRoot 'child.pid'
$externalProcess = $null
try {
    $successScript = "Write-Output 'bounded-process-ok'; exit 0"
    $successEncoded = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($successScript))
    $success = Invoke-ControlledPreflightProcess -FilePath $powerShellExe -ArgumentLine "-NoProfile -EncodedCommand $successEncoded" -WorkingDirectory $testRoot -TimeoutMilliseconds 10000
    $successStdOut = [string]$success.StdOut
    if ($success.TimedOut -eq $true -or -not $successStdOut.Contains('bounded-process-ok')) {
        throw ("O teste de conclusão normal falhou: TimedOutType={0}; TimedOut={1}; ExitCode={2}; StdOutLength={3}; StdOut=[{4}]; StdErr=[{5}]" -f $success.TimedOut.GetType().FullName, $success.TimedOut, $success.ExitCode, $successStdOut.Length, $successStdOut, $success.StdErr)
    }

    $sleepScript = 'Start-Sleep -Seconds 30'
    $sleepEncoded = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($sleepScript))
    $externalProcess = Start-Process -FilePath $powerShellExe -ArgumentList "-NoProfile -EncodedCommand $sleepEncoded" -PassThru -WindowStyle Hidden
    $parentScript = '$child = Start-Process -FilePath "' + $powerShellExe + '" -ArgumentList "-NoProfile -EncodedCommand ' + $sleepEncoded + '" -PassThru -WindowStyle Hidden; Set-Content -LiteralPath "' + $childPidFile + '" -Value $child.Id; Start-Sleep -Seconds 30'
    $parentEncoded = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($parentScript))
    $timed = Invoke-ControlledPreflightProcess -FilePath $powerShellExe -ArgumentLine "-NoProfile -EncodedCommand $parentEncoded" -WorkingDirectory $testRoot -TimeoutMilliseconds 2000
    if (-not $timed.TimedOut) { throw 'O subprocesso de teste deveria ter excedido o prazo.' }
    if (-not (Test-Path -LiteralPath $childPidFile -PathType Leaf)) { throw 'O subprocesso descendente não registrou seu PID.' }
    $childProcessId = [int](Get-Content -LiteralPath $childPidFile -Raw)
    Start-Sleep -Milliseconds 500
    if (Get-Process -Id $timed.ProcessId -ErrorAction SilentlyContinue) { throw 'O processo pai permaneceu ativo após timeout.' }
    if (-not (Get-Process -Id $childProcessId -ErrorAction SilentlyContinue)) { throw 'O processo descendente/terminal-like foi encerrado indevidamente.' }
    if ($externalProcess.HasExited) { throw 'Um processo externo não relacionado foi encerrado indevidamente.' }
    Write-Host 'MT5_PREFLIGHT_PROCESS_TEST=PASS'
    Write-Host "OWNED_PARENT_PID=$($timed.ProcessId)"
    Write-Host "OWNED_CHILD_PID=$childProcessId"
    Write-Host "UNRELATED_PROCESS_PID=$($externalProcess.Id);PRESERVED=TRUE"
} finally {
    if ($null -ne $childProcessId) {
        $ownedChild = Get-Process -Id $childProcessId -ErrorAction SilentlyContinue
        if ($null -ne $ownedChild) { $ownedChild.Kill(); $ownedChild.WaitForExit(5000) | Out-Null }
    }
    if ($null -ne $externalProcess -and -not $externalProcess.HasExited) { $externalProcess.Kill(); $externalProcess.WaitForExit(5000) | Out-Null }
    Remove-Item -LiteralPath $testRoot -Recurse -Force -ErrorAction SilentlyContinue
}
