param(
    [ValidateRange(1, 65535)]
    [int]$Port = 18990
)

$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$startScript = Join-Path $scriptDir 'start.ps1'

if (-not (Test-Path -LiteralPath $startScript)) {
    throw "Missing start script: $startScript"
}

Set-Location -LiteralPath $scriptDir

function Get-PortListeners {
    # No matching connections is normal; other query failures must not look
    # like a free port (for example when the networking provider is unavailable).
    @(Get-NetTCPConnection -ErrorAction Stop |
        Where-Object { $_.LocalPort -eq $Port -and $_.State -eq 'Listen' })
}

function Test-ImporterLauncher($Process) {
    $commandLine = [string]$Process.CommandLine
    $commandLine -match 'uvicorn(?:\.exe)?"?\s+app\.main:app(?:\s|$)' -and
        $commandLine -match "--port(?:\s+|=)$Port(?:\s|$)"
}

if (-not (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue)) {
    throw 'Get-NetTCPConnection is required to safely restart the importer.'
}

$normalizedRoot = $scriptDir.TrimEnd('\').ToLowerInvariant() + '\'
$processes = @(Get-CimInstance Win32_Process -ErrorAction Stop)
$processById = @{}
foreach ($process in $processes) {
    $processById[[int]$process.ProcessId] = $process
}

# Match both absolute and relative interpreter commands. The Windows venv
# launcher can create a second python.exe whose path points outside the venv.
$processIds = @($processes | Where-Object {
    (Test-ImporterLauncher $_) -and (
        ([string]$_.CommandLine).ToLowerInvariant().Contains($normalizedRoot) -or
        ([string]$_.ExecutablePath).ToLowerInvariant().StartsWith($normalizedRoot)
    )
} | Select-Object -ExpandProperty ProcessId)

foreach ($listener in @(Get-PortListeners)) {
    $candidateId = [int]$listener.OwningProcess
    $visited = @{}
    # A reload worker can have a multiprocessing command line. Walk only its
    # Python/uvicorn ancestors, never the calling PowerShell or service host.
    while ($candidateId -ne $PID -and $processById.ContainsKey($candidateId) -and
        -not $visited.ContainsKey($candidateId)) {
        $visited[$candidateId] = $true
        $candidate = $processById[$candidateId]
        if ($candidate.Name -notmatch '^(pythonw?|uvicorn)\.exe$') { break }
        if (Test-ImporterLauncher $candidate) {
            $processIds += $candidateId
        }
        $candidateId = [int]$candidate.ParentProcessId
    }
}

$processIds = @($processIds | Where-Object { $_ -and $_ -ne $PID } | Sort-Object -Unique)
# Stop outer launchers first so a surviving reload parent cannot recreate its
# worker. taskkill /T also stops children holding inherited listening sockets.
$rootIds = @($processIds | Where-Object {
    $ancestorId = [int]$processById[[int]$_].ParentProcessId
    $visited = @{}
    $hasSelectedAncestor = $false
    while ($processById.ContainsKey($ancestorId) -and -not $visited.ContainsKey($ancestorId)) {
        $visited[$ancestorId] = $true
        if ($processIds -contains $ancestorId) { $hasSelectedAncestor = $true; break }
        $ancestorId = [int]$processById[$ancestorId].ParentProcessId
    }
    -not $hasSelectedAncestor
})

foreach ($processId in $rootIds) {
    if ($null -eq (Get-Process -Id $processId -ErrorAction SilentlyContinue)) { continue }
    Write-Host "Stopping case-image-importer process tree $processId ..."
    try {
        & taskkill.exe /PID $processId /T /F
        if ($LASTEXITCODE -ne 0 -and (Get-Process -Id $processId -ErrorAction SilentlyContinue)) {
            throw "taskkill exited with code $LASTEXITCODE"
        }
    } catch {
        throw "Could not stop process tree ${processId}: $_. If access was denied, run restart.bat as Administrator."
    }
}

foreach ($attempt in 1..40) {
    $listeners = @(Get-PortListeners)
    if ($listeners.Count -eq 0) { break }
    Start-Sleep -Milliseconds 250
}

$listeners = @(Get-PortListeners)
if ($listeners.Count -gt 0) {
    $ownerIds = @($listeners | Select-Object -ExpandProperty OwningProcess -Unique)
    $details = @(foreach ($ownerId in $ownerIds) {
        $owner = Get-CimInstance Win32_Process -Filter "ProcessId = $ownerId" -ErrorAction Stop
        "PID=$ownerId; ParentPID=$($owner.ParentProcessId); Name=$($owner.Name); CommandLine=$($owner.CommandLine)"
    })
    throw "Port $Port is still in use; case-image-importer was not restarted.`n$($details -join "`n")`nCheck the owning application or service. An unrecognized port owner is not stopped automatically."
}

Write-Host "Starting case-image-importer on port $Port ..."
& $startScript -Port $Port
exit $LASTEXITCODE
