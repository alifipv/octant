# OCTANT launcher — paper trading only.
# Usage: .\run.ps1 [--port 8765] [--no-browser] [--data-dir <path>]
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

$python = Get-Command python -ErrorAction SilentlyContinue
if ($python) {
    & $python.Source -m octant.server @args
    exit $LASTEXITCODE
}

$py = Get-Command py -ErrorAction SilentlyContinue
if ($py) {
    & $py.Source -3 -m octant.server @args
    exit $LASTEXITCODE
}

Write-Host ""
Write-Host "Python 3.10 or newer was not found on PATH." -ForegroundColor Yellow
Write-Host "Install Python from https://www.python.org/downloads/ and run this script again."
exit 1
