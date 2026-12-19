# Run with powershell.exe -NoProfile -File tests\test_restart.ps1 (or pwsh).
# All Windows process/network operations are mocked; no real processes are stopped.
$ErrorActionPreference = 'Stop'
$source = Join-Path (Split-Path -Parent $PSScriptRoot) 'restart.ps1'
$tempDir = Join-Path ([IO.Path]::GetTempPath()) ('importer-restart-test-' + [guid]::NewGuid())
New-Item -ItemType Directory -Path $tempDir | Out-Null
$originalLocation = Get-Location

function New-TestProcess($Id, $ParentId, $CommandLine, $Name = 'python.exe', $ExecutablePath = '') {
    [pscustomobject]@{ ProcessId = $Id; ParentProcessId = $ParentId; CommandLine = $CommandLine; Name = $Name; ExecutablePath = $ExecutablePath }
}
function Assert-True($Condition, $Message) {
    if (-not $Condition) { throw "Assertion failed: $Message" }
}
function Get-CimInstance {
    param($ClassName, $Filter, $ErrorAction)
    if ($Filter -match 'ProcessId = (\d+)') {
        $global:restartTestState.Processes | Where-Object { $_.ProcessId -eq [int]$Matches[1] }
    } else { $global:restartTestState.Processes }
}
function Get-NetTCPConnection {
    param($State, $ErrorAction)
    if ($global:restartTestState.QueryFails) { throw 'network provider failed' }
    if ($global:restartTestState.ListenerId) {
        # Include an unrelated listening port to verify filtering by target port.
        [pscustomobject]@{ LocalPort = $global:restartTestState.Port; State = 'Listen'; OwningProcess = $global:restartTestState.ListenerId }
    }
    [pscustomobject]@{ LocalPort = 54321; State = 'Listen'; OwningProcess = 999 }
    [pscustomobject]@{ LocalPort = $global:restartTestState.Port; State = 'TimeWait'; OwningProcess = 0 }
}
function Get-Process {
    param($Id, $ErrorAction)
    $global:restartTestState.Processes | Where-Object { $_.ProcessId -eq $Id }
}
function taskkill.exe {
    param($PidFlag, [int]$TreeId, $TreeFlag, $ForceFlag)
    Assert-True ($PidFlag -eq '/PID' -and $TreeFlag -eq '/T' -and $ForceFlag -eq '/F') 'stop the entire tree'
    $global:restartTestState.Killed += $TreeId
    if ($global:restartTestState.KillFails) { $global:LASTEXITCODE = 1; return }
    $removed = @($TreeId)
    do {
        $children = @($global:restartTestState.Processes | Where-Object { $_.ParentProcessId -in $removed -and $_.ProcessId -notin $removed } | Select-Object -ExpandProperty ProcessId)
        $removed += $children
    } while ($children.Count)
    $global:restartTestState.Processes = @($global:restartTestState.Processes | Where-Object { $_.ProcessId -notin $removed })
    if ($global:restartTestState.ListenerId -in $removed) { $global:restartTestState.ListenerId = 0 }
    $global:LASTEXITCODE = 0
}
function Start-Sleep { param($Milliseconds) }

try {
    # Avoid exiting the test runner; the restart behavior is otherwise unchanged.
    $scriptText = [IO.File]::ReadAllText($source).Replace('exit $LASTEXITCODE', 'return')
    [IO.File]::WriteAllText((Join-Path $tempDir 'restart.ps1'), $scriptText)
    [IO.File]::WriteAllText((Join-Path $tempDir 'start.ps1'), @'
param($Port)
$global:restartTestStartedPort = $Port
$global:LASTEXITCODE = 0
'@)
    $launcher = '"' + $tempDir + '\.venv\Scripts\python.exe" -m uvicorn app.main:app --port 18990'
    $relative = '.\.venv\Scripts\python.exe -m uvicorn app.main:app --port 18990'
    $worker = 'C:\Python311\python.exe -c "from multiprocessing.spawn import spawn_main; spawn_main()"'
    $cases = @(
        @{ Name = 'free port'; Processes = @(); ListenerId = 0; ExpectedKills = @() },
        @{ Name = 'venv launcher and inherited socket'; Processes = @((New-TestProcess 100 900 $launcher), (New-TestProcess 101 100 $relative)); ListenerId = 101; ExpectedKills = @(100) },
        @{ Name = 'reload worker and relative launcher'; Processes = @((New-TestProcess 200 900 ($relative + ' --reload')), (New-TestProcess 201 200 $worker)); ListenerId = 201; ExpectedKills = @(200) },
        @{ Name = 'orphan launcher without listener'; Processes = @((New-TestProcess 300 900 $launcher)); ListenerId = 0; ExpectedKills = @(300) },
        @{ Name = 'custom port'; Port = 19000; Processes = @((New-TestProcess 400 900 ($relative.Replace('18990', '19000')))); ListenerId = 400; ExpectedKills = @(400) },
        @{ Name = 'unrelated port owner'; Processes = @((New-TestProcess 500 900 'other-service.exe' 'other-service.exe')); ListenerId = 500; ExpectedKills = @(); Error = 'PID=500; ParentPID=900; Name=other-service.exe' },
        @{ Name = 'access denied'; Processes = @((New-TestProcess 600 900 $relative)); ListenerId = 600; ExpectedKills = @(600); KillFails = $true; Error = 'run restart.bat as Administrator' },
        @{ Name = 'network query fails'; Processes = @(); ListenerId = 0; ExpectedKills = @(); QueryFails = $true; Error = 'network provider failed' },
        @{ Name = 'wrong port launcher'; Processes = @((New-TestProcess 700 900 ($launcher.Replace('18990', '189900')))); ListenerId = 0; ExpectedKills = @() }
    )
    foreach ($case in $cases) {
        $global:restartTestState = @{ Processes = $case.Processes; ListenerId = $case.ListenerId; Port = 18990; Killed = @(); KillFails = $case.KillFails; QueryFails = $case.QueryFails }
        if ($case.Port) { $global:restartTestState.Port = $case.Port }
        $global:restartTestStartedPort = 0
        $failure = $null
        try { & (Join-Path $tempDir 'restart.ps1') -Port $global:restartTestState.Port } catch { $failure = $_ }
        if ($case.Error) {
            Assert-True ($null -ne $failure -and $failure.ToString().Contains($case.Error)) "$($case.Name): expected diagnostic '$($case.Error)', got '$failure'"
            Assert-True ($global:restartTestStartedPort -eq 0) "$($case.Name): do not start after failure"
        } else {
            Assert-True ($null -eq $failure) "$($case.Name): unexpected failure '$failure'"
            Assert-True ($global:restartTestStartedPort -eq $global:restartTestState.Port) "$($case.Name): start requested port"
        }
        Assert-True (($global:restartTestState.Killed -join ',') -eq ($case.ExpectedKills -join ',')) "$($case.Name): expected kills $($case.ExpectedKills), got $($global:restartTestState.Killed)"
        Write-Host "PASS: $($case.Name)"
    }
} finally {
    Set-Location $originalLocation
    Remove-Item -LiteralPath $tempDir -Recurse -Force
    Remove-Variable restartTestState, restartTestStartedPort -Scope Global -ErrorAction SilentlyContinue
}
