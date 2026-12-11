# Optional per-user launcher only. Never installs services or modifies PATH.
[CmdletBinding(SupportsShouldProcess)]
param(
    [ValidateSet('Install', 'Uninstall')]
    [string]$Action = 'Install'
)

$ErrorActionPreference = 'Stop'
$executable = Join-Path $PSScriptRoot 'Kaho.exe'
$programs = [Environment]::GetFolderPath('Programs')
$shortcutPath = Join-Path $programs 'Kaho (portable).lnk'
$shell = New-Object -ComObject WScript.Shell
try {
    if (Test-Path -LiteralPath $shortcutPath) {
        $existing = $shell.CreateShortcut($shortcutPath)
        if ($existing.TargetPath -ne $executable) {
            throw 'The existing Kaho portable shortcut points elsewhere; refusing to replace or remove it.'
        }
    }
    if ($Action -eq 'Uninstall') {
        if ((Test-Path -LiteralPath $shortcutPath) -and $PSCmdlet.ShouldProcess($shortcutPath, 'Remove shortcut')) {
            Remove-Item -LiteralPath $shortcutPath
        }
        Write-Output 'App files, settings, credentials and model caches were not deleted.'
    } else {
        if (-not (Test-Path -LiteralPath $executable -PathType Leaf)) {
            throw 'Extract the entire package before creating its shortcut.'
        }
        if ($PSCmdlet.ShouldProcess($shortcutPath, 'Create per-user Start shortcut')) {
            $shortcut = $shell.CreateShortcut($shortcutPath)
            $shortcut.TargetPath = $executable
            $shortcut.WorkingDirectory = $PSScriptRoot
            $shortcut.IconLocation = "$executable,0"
            $shortcut.Description = 'Kaho portable Windows dictation'
            $shortcut.Save()
        }
    }
} finally {
    [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($shell)
}
