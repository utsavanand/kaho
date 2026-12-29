param(
    [string]$Python = 'python',
    [string]$VenvPath = (Join-Path $PSScriptRoot '.venv'),
    [switch]$SkipShortcuts
)

$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    if ($env:OS -ne 'Windows_NT') {
        throw 'Kaho requires Windows x64 CPython 3.11-3.13.'
    }
    $VenvPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($VenvPath)
    if (-not $SkipShortcuts -and $VenvPath.TrimEnd('\') -ne (Join-Path $PSScriptRoot '.venv')) {
        throw 'Custom -VenvPath requires -SkipShortcuts; shortcuts use the project .venv.'
    }
    $VenvPython = Join-Path $VenvPath 'Scripts\python.exe'
    $ValidatePython = "import sys, sysconfig, tkinter; assert sys.implementation.name == 'cpython' and sysconfig.get_platform() == 'win-amd64' and (3, 11) <= sys.version_info[:2] <= (3, 13) and not sysconfig.get_config_var('Py_GIL_DISABLED'), 'Use Windows x64 CPython 3.11-3.13 with Tkinter (not ARM64/free-threaded)'; print(str(sys.version_info.major) + str(sys.version_info.minor))"
    if (-not (Test-Path $VenvPython)) {
        & $Python -c $ValidatePython
        if ($LASTEXITCODE -ne 0) { throw 'A compatible Python installation was not found.' }
        & $Python -m venv $VenvPath
        if ($LASTEXITCODE -ne 0) { throw 'Could not create the virtual environment.' }
    }
    $PythonTag = & $VenvPython -c $ValidatePython
    if ($LASTEXITCODE -ne 0) { throw 'The existing environment needs Windows x64 CPython 3.11-3.13 with Tkinter. It was not changed.' }
    $Lock = Join-Path $PSScriptRoot "requirements-windows-py$PythonTag.lock"
    if (-not (Test-Path $Lock)) { throw "Missing runtime lock: $Lock" }
    & $VenvPython (Join-Path $PSScriptRoot 'tools\lock_windows.py') --check
    if ($LASTEXITCODE -ne 0) { throw 'Runtime lock verification failed.' }
    & $VenvPython -m pip --disable-pip-version-check install --require-hashes --only-binary=:all: --timeout 60 --retries 10 -r $Lock
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    & $VenvPython -m pip check
    if ($LASTEXITCODE -ne 0) { throw 'Installed dependencies are inconsistent.' }
    $SpeechArchitecture = & $VenvPython -c "from windows_speech import native_architecture; print(native_architecture())"
    if ($LASTEXITCODE -ne 0) { throw 'Could not detect the native system architecture.' }
    if ($SpeechArchitecture -eq 'arm64') {
        Write-Host 'ARM64 PC detected. Preparing native speech helpers using pinned build tools.'
        & $VenvPython (Join-Path $PSScriptRoot 'tools\speech_benchmark\build.py') --runtime-only --fetch
        if ($LASTEXITCODE -ne 0) { throw 'Native speech setup failed. No settings were changed.' }
        Write-Host 'Preparing the native ARM64 rewrite engine (same cached Qwen model).'
        & $VenvPython (Join-Path $PSScriptRoot 'tools\rewrite_runtime\build.py') --fetch
        if ($LASTEXITCODE -ne 0) { throw 'Native rewrite setup failed. No settings were changed.' }
    }
    Write-Host "Speech engine: Automatic ($SpeechArchitecture). Existing explicit preferences are preserved."
    if (-not $SkipShortcuts) {
        & (Join-Path $PSScriptRoot 'create-windows-shortcuts.ps1')
        Write-Host 'Installed. Open Kaho from Start or your desktop. The speech model downloads on first launch.'
    }
    else {
        Write-Host "Installed verified runtime into $VenvPath (shortcuts skipped)."
    }
}
finally {
    Pop-Location
}
