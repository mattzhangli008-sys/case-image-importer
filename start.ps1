param([int]$Port = 18990)
$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $scriptDir
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
$python = '.\.venv\Scripts\python.exe'

# A copied venv can still contain a launcher pointing to another machine.
# Check the interpreter itself, not just whether python.exe exists.
$pythonReady = $false
if (Test-Path -LiteralPath $python) {
    try {
        & $python -c 'import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 11) else 1)' *> $null
        $pythonReady = ($LASTEXITCODE -eq 0)
    } catch {
        $pythonReady = $false
    }
}

if (-not $pythonReady) {
    $setupScript = Join-Path $scriptDir '..\setup-python.bat'
    if (-not (Test-Path -LiteralPath $setupScript)) {
        throw 'Python environment is missing or invalid, and ..\setup-python.bat was not found.'
    }
    Write-Host 'Python environment is missing or invalid. Rebuilding it with ..\setup-python.bat ...'
    & $setupScript
    if ($LASTEXITCODE -ne 0) {
        throw 'Python environment setup failed. Install Python 3.11 on this computer and run ..\setup-python.bat; see the setup output above.'
    }
}
& $python -m uvicorn app.main:app --host 127.0.0.1 --port $Port
exit $LASTEXITCODE

