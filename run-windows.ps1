$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    throw 'Run .\install-windows.ps1 first.'
}
& $python (Join-Path $PSScriptRoot 'kaho_windows.py') @args
exit $LASTEXITCODE
