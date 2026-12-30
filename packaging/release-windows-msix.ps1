# Build only. Never install a package, trust a certificate, change policy, or publish.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Package,
    [Parameter(Mandatory)][string]$Publisher,
    [string]$IdentityName = 'Utsavanand.Kaho',
    [string]$MakeAppx,
    [string]$SignTool,
    [string]$CertificateThumbprint,
    [string]$TimestampServer = 'http://timestamp.digicert.com',
    [string]$Python = (Join-Path (Split-Path -Parent $PSScriptRoot) '.venv\Scripts\python.exe'),
    [switch]$Unsigned
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$root = Split-Path -Parent $PSScriptRoot
if (-not $MakeAppx) {
    $MakeAppx = Get-ChildItem "${env:ProgramFiles(x86)}\Windows Kits\10\bin\*\x64\makeappx.exe" |
        Sort-Object FullName -Descending | Select-Object -First 1 -ExpandProperty FullName
}
if (-not $MakeAppx -or -not (Test-Path -LiteralPath $MakeAppx)) { throw 'Install the Windows SDK packaging tools first.' }
if ($Unsigned) {
    if ($CertificateThumbprint -or $SignTool) { throw 'Do not combine -Unsigned with signing options.' }
} else {
    if (-not $CertificateThumbprint -or -not $SignTool) {
        throw 'A supported distribution requires -CertificateThumbprint and -SignTool. Use -Unsigned only for validation.'
    }
    $certificate = Get-Item -LiteralPath "Cert:\CurrentUser\My\$CertificateThumbprint"
    if (-not $certificate.HasPrivateKey -or $certificate.NotAfter -le (Get-Date) -or $certificate.Subject -ne $Publisher) {
        throw 'An unexpired signing certificate with the exact manifest publisher and a private key is required.'
    }
}
$source = (Resolve-Path -LiteralPath $Package).Path
$stage = Join-Path $root ('build-windows\msix-' + [guid]::NewGuid().ToString('N'))
$output = $null
$complete = $false
try {
    $metadata = & $Python (Join-Path $PSScriptRoot 'prepare_msix.py') --source $source --destination $stage `
        --publisher $Publisher --identity $IdentityName
    if ($LASTEXITCODE -ne 0) { throw 'MSIX preparation failed.' }
    $metadata = $metadata | ConvertFrom-Json
    $suffix = if ($Unsigned) { '-unsigned' } else { '' }
    $output = Join-Path $root "build-release\windows\$($metadata.label)$suffix.msix"
    if (Test-Path -LiteralPath $output) { throw 'MSIX output already exists; move it aside first.' }
    & $MakeAppx pack /d $stage /p $output
    if ($LASTEXITCODE -ne 0) { throw 'MSIX schema/package validation failed.' }
    if (-not $Unsigned) {
        & $SignTool sign /sha1 $CertificateThumbprint /fd SHA256 /tr $TimestampServer /td SHA256 $output
        if ($LASTEXITCODE -ne 0) { throw 'Package signing failed.' }
        & $SignTool verify /pa $output
        if ($LASTEXITCODE -ne 0 -or (Get-AuthenticodeSignature -LiteralPath $output).Status -ne 'Valid') {
            throw 'The signed package could not be verified.'
        }
    }
    $digest = (Get-FileHash -LiteralPath $output -Algorithm SHA256).Hash.ToLowerInvariant()
    "$digest  $([IO.Path]::GetFileName($output))" | Set-Content -LiteralPath "$output.sha256" -Encoding ASCII
    $complete = $true
    Write-Output "Built MSIX: $output"
    Write-Output 'Windows App Installer manages installation, upgrades and removal. Nothing was installed or published.'
} finally {
    if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
    if (-not $complete -and $output -and (Test-Path -LiteralPath $output)) {
        Write-Warning "Incomplete package retained for diagnostics, not publication: $output"
    }
}
