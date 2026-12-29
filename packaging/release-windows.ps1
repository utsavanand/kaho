# Build locally; no upload, user installation, active .venv, or machine changes.
[CmdletBinding()]
param(
    [string]$Python,
    [switch]$Sign,
    [string]$CertificateThumbprint,
    [string]$SignTool,
    [string]$TimestampServer = 'http://timestamp.digicert.com'
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$root = Split-Path -Parent $PSScriptRoot

function Invoke-Checked {
    param([string]$Executable, [string[]]$Arguments)
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Executable exited with code $LASTEXITCODE" }
}

function Invoke-Smoke {
    param([string]$Executable, [string]$Report)
    $previousPath, $previousPythonPath, $previousPythonHome = $env:PATH, $env:PYTHONPATH, $env:PYTHONHOME
    try {
        $env:PATH = "$env:SystemRoot\System32;$env:SystemRoot"
        $env:PYTHONPATH = $null
        $env:PYTHONHOME = $null
        $process = Start-Process -FilePath $Executable -ArgumentList @('--self-test', "`"$Report`"") `
            -WorkingDirectory (Split-Path -Parent $Executable) -PassThru
        if (-not $process.WaitForExit(120000)) {
            Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
            throw 'Frozen self-test timed out.'
        }
        if ($process.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $Report)) {
            throw "Frozen self-test failed; see $Report"
        }
        $reportData = Get-Content -LiteralPath $Report -Raw | ConvertFrom-Json
        if ($reportData.ok -ne $true) { throw "Frozen self-test report did not pass: $Report" }
    } finally {
        $env:PATH, $env:PYTHONPATH, $env:PYTHONHOME = $previousPath, $previousPythonPath, $previousPythonHome
    }
}

if (-not $Python) {
    $Python = (& py -3.12 -I -c 'import sys; print(sys.executable)').Trim()
    if ($LASTEXITCODE -ne 0) { throw 'Install Windows x64 CPython 3.12 with Tcl/Tk first.' }
}
Invoke-Checked $Python @('-I', '-c', @'
import struct, sys, tkinter
assert sys.platform == "win32" and sys.version_info[:2] == (3, 12)
assert struct.calcsize("P") == 8 and sys.prefix == sys.base_prefix, "Use base x64 Python, not an active venv"
'@)

$versionSource = Get-Content -LiteralPath (Join-Path $root 'windows_features.py') -Raw
$version = [regex]::Match($versionSource, '(?m)^VERSION = "([A-Za-z0-9._-]+)"').Groups[1].Value
if (-not $version) { throw 'Could not read the Windows application version.' }
$status = 'unsigned'
if ($Sign) {
    if (-not $CertificateThumbprint -or -not $SignTool -or -not (Test-Path -LiteralPath $SignTool -PathType Leaf)) {
        throw 'Signing requires -CertificateThumbprint and an existing -SignTool path.'
    }
    $certificate = Get-Item -LiteralPath "Cert:\CurrentUser\My\$CertificateThumbprint" -ErrorAction Stop
    if (-not $certificate.HasPrivateKey -or $certificate.NotAfter -le (Get-Date)) {
        throw 'Signing requires an unexpired current-user certificate with a private key.'
    }
    $status = 'signed-launcher'
} elseif ($CertificateThumbprint -or $SignTool) {
    throw 'Signing parameters require -Sign; refusing an accidentally unsigned release.'
}

$label = "Kaho-$version-x64-$status"
$release = Join-Path $root 'build-release\windows'
$archive = Join-Path $release "$label.zip"
$package = Join-Path $release $label
if ((Test-Path -LiteralPath $archive) -or (Test-Path -LiteralPath $package)) {
    throw "Release output already exists; move it aside before rebuilding: $package"
}
$work = Join-Path $root ("build-windows\build-" + [guid]::NewGuid().ToString('N'))
$venv = Join-Path $work 'venv'
$pythonBuild = Join-Path $venv 'Scripts\python.exe'
$oldIcon = $env:KAHO_WINDOWS_ICON
$oldConfig = $env:PYINSTALLER_CONFIG_DIR
$oldTemp = $env:TEMP
$oldTmp = $env:TMP
$complete = $false
$sourceHashes = @{}
foreach ($source in @('kaho_windows.py', 'windows_capture.py', 'windows_desktop.py',
        'windows_features.py', 'windows_ui.py', 'windows_smoke.py', 'windows_speech.py', 'windows_rewrite.py', 'cloud.py')) {
    $sourceHashes[$source] = (Get-FileHash -LiteralPath (Join-Path $root $source)).Hash.ToLowerInvariant()
}
try {
    $null = New-Item -ItemType Directory -Path $work, $release -Force
    # Keep every tool's transient output inside this invocation's owned directory.
    $env:TEMP = $env:TMP = $work
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $work 'pyinstaller-cache'
    Invoke-Checked $Python @('-I', '-m', 'venv', $venv)
    Invoke-Checked $pythonBuild @('-I', '-m', 'pip', '--isolated', 'install',
        '--disable-pip-version-check', '--no-cache-dir', '--only-binary=:all:', '--require-hashes',
        '-r', (Join-Path $root 'requirements-windows-py312.lock'),
        '-r', (Join-Path $PSScriptRoot 'requirements-windows-build.lock'))
    Invoke-Checked $pythonBuild @('-I', '-m', 'pip', '--isolated', 'check')
    Invoke-Checked $pythonBuild @('-I', (Join-Path $root 'tools\speech_benchmark\build.py'),
        '--runtime-only', '--fetch')
    Invoke-Checked $pythonBuild @('-I', (Join-Path $root 'tools\rewrite_runtime\build.py'), '--fetch')
    $assets = Join-Path $work 'assets'
    Invoke-Checked $pythonBuild @('-I', (Join-Path $PSScriptRoot 'windows-build-assets.py'), $root, $assets)
    $env:KAHO_WINDOWS_ICON = Join-Path $assets 'Kaho.ico'
    Invoke-Checked $pythonBuild @('-I', '-m', 'PyInstaller',
        (Join-Path $PSScriptRoot 'Kaho-windows.spec'), '--noconfirm', '--clean',
        '--distpath', (Join-Path $work 'dist'), '--workpath', (Join-Path $work 'analysis'))
    foreach ($source in $sourceHashes.Keys) {
        if ((Get-FileHash -LiteralPath (Join-Path $root $source)).Hash -ne $sourceHashes[$source]) {
            throw "Source changed during the build; rebuild a consistent snapshot: $source"
        }
    }
    $built = Join-Path $work 'dist\Kaho'
    Copy-Item -LiteralPath (Join-Path $root 'LICENSE') -Destination $built
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'WINDOWS-PORTABLE.txt') -Destination $built
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'portable-shortcut.ps1') -Destination $built
    Copy-Item -LiteralPath (Join-Path $assets 'THIRD-PARTY-NOTICES') -Destination $built -Recurse
    Copy-Item -LiteralPath (Join-Path $root 'requirements-windows-py312.lock') -Destination $built
    $executable = Join-Path $built 'Kaho.exe'
    if ($Sign) {
        Invoke-Checked $SignTool @('sign', '/sha1', $CertificateThumbprint, '/fd', 'SHA256',
            '/tr', $TimestampServer, '/td', 'SHA256', $executable)
        Invoke-Checked $SignTool @('verify', '/pa', $executable)
        if ((Get-AuthenticodeSignature -LiteralPath $executable).Status -ne 'Valid') {
            throw 'Launcher Authenticode validation failed.'
        }
    }
    @{
        version = $version
        platform = 'Windows x64'
        python = (& $pythonBuild -I -c 'import platform; print(platform.python_version())')
        launcher_signing = $status
        runtime_lock_sha256 = (Get-FileHash (Join-Path $root 'requirements-windows-py312.lock')).Hash.ToLowerInvariant()
        build_lock_sha256 = (Get-FileHash (Join-Path $PSScriptRoot 'requirements-windows-build.lock')).Hash.ToLowerInvariant()
        source_sha256 = $sourceHashes
        bundled_speech_or_rewrite_weights = $false
        note = 'CPU preview; dependency VAD assets included; no user profile, keys or downloaded models.'
    } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $built 'BUILD-INFO.json') -Encoding UTF8
    Invoke-Smoke $executable (Join-Path $work 'frozen-smoke.json')
    $hashLines = Get-ChildItem -LiteralPath $built -File -Recurse | Sort-Object FullName | ForEach-Object {
        $relative = $_.FullName.Substring($built.Length + 1).Replace('\', '/')
        '{0}  {1}' -f (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant(), $relative
    }
    $hashLines | Set-Content -LiteralPath (Join-Path $built 'SHA256SUMS.txt') -Encoding ASCII
    # Only COLLECT output plus the explicit public files above enter the archive.
    Move-Item -LiteralPath $built -Destination $package
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::CreateFromDirectory($package, $archive)
    $relocated = Join-Path $work 'Copied package with spaces'
    [IO.Compression.ZipFile]::ExtractToDirectory($archive, $relocated)
    Invoke-Smoke (Join-Path $relocated 'Kaho.exe') (Join-Path $work 'relocated-smoke.json')
    foreach ($line in Get-Content -LiteralPath (Join-Path $relocated 'SHA256SUMS.txt')) {
        $expected, $relative = $line -split '  ', 2
        $actual = (Get-FileHash -LiteralPath (Join-Path $relocated $relative) -Algorithm SHA256).Hash
        if ($actual -ne $expected) { throw "Extracted file hash mismatch: $relative" }
    }
    $digest = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant()
    "$digest  $label.zip" | Set-Content -LiteralPath "$archive.sha256" -Encoding ASCII
    Copy-Item -LiteralPath (Join-Path $work 'frozen-smoke.json') -Destination (Join-Path $release "$label.smoke.json")
    Copy-Item -LiteralPath (Join-Path $work 'relocated-smoke.json') -Destination (Join-Path $release "$label.relocated-smoke.json")
    $complete = $true
    Write-Output "Verified $status artifact: $archive"
    Write-Output "SHA256: $digest"
} finally {
    $env:KAHO_WINDOWS_ICON = $oldIcon
    $env:PYINSTALLER_CONFIG_DIR = $oldConfig
    $env:TEMP = $oldTemp
    $env:TMP = $oldTmp
    if ($complete) {
        Remove-Item -LiteralPath $work -Recurse -Force
    } else {
        # Preserve diagnostics but never leave a failed artifact looking releasable.
        if (Test-Path -LiteralPath $archive) { Remove-Item -LiteralPath $archive -Force }
        if (Test-Path -LiteralPath $package) { Remove-Item -LiteralPath $package -Recurse -Force }
        Write-Warning "Build failed. Local diagnostics retained at $work"
    }
}
