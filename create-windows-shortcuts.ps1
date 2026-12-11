$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$pythonw = Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
$entry = Join-Path $PSScriptRoot 'kaho_windows.py'
foreach ($path in @($python, $pythonw, $entry)) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw 'Run .\install-windows.ps1 first.'
    }
}

$icon = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'Kaho\Kaho.ico'
$arguments = '"' + $entry + '"'
$destinations = @(
    (Join-Path ([Environment]::GetFolderPath('Programs')) 'Kaho.lnk'),
    (Join-Path ([Environment]::GetFolderPath('DesktopDirectory')) 'Kaho.lnk')
)
$shell = New-Object -ComObject WScript.Shell
foreach ($destination in $destinations) {
    if (Test-Path -LiteralPath $destination) {
        $existing = $shell.CreateShortcut($destination)
        if ($existing.TargetPath -ne $pythonw -or $existing.Arguments -ne $arguments) {
            throw "A different Kaho shortcut already exists at $destination. It was not changed."
        }
    }
}

Push-Location $PSScriptRoot
try {
    New-Item -ItemType Directory -Path (Split-Path $icon) -Force | Out-Null
    & $python -c "import sys; from windows_ui import app_icon; app_icon().save(sys.argv[1], format='ICO', sizes=[(16,16),(32,32),(48,48),(64,64)])" $icon
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the Kaho app icon.' }
    foreach ($destination in $destinations) {
        New-Item -ItemType Directory -Path (Split-Path $destination) -Force | Out-Null
        $shortcut = $shell.CreateShortcut($destination)
        $shortcut.TargetPath = $pythonw
        $shortcut.Arguments = $arguments
        $shortcut.WorkingDirectory = $PSScriptRoot
        $shortcut.IconLocation = "$icon,0"
        $shortcut.Description = 'Kaho - local voice dictation'
        $shortcut.Save()
    }
    Write-Host 'Kaho is available in Start and on your desktop. No terminal is needed.'
}
finally {
    Pop-Location
}
