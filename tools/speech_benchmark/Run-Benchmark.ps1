# No microphone, user profile, networking, package installation, or application changes.
[CmdletBinding()]
param(
    [ValidateSet('Native', 'Both', 'x64', 'arm64')][string]$Architecture = 'Native',
    [ValidateRange(1, 10)][int]$Repeats = 3,
    [ValidateRange(0, 32)][int]$Threads = 0,
    [ValidateRange(30, 7200)][int]$TimeoutSeconds = 1800,
    [string]$OutputDirectory = ''
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot 'Benchmark-Helpers.ps1')
if (-not $OutputDirectory) { $OutputDirectory = Join-Path $PSScriptRoot 'results' }
Assert-BenchmarkHashes $PSScriptRoot

$native = Get-NativeArchitecture
if ($Architecture -eq 'Both' -and $native -ne 'arm64') {
    throw 'Both requires an ARM64 host, which can run the native and emulated control. Use Native here.'
}
$architectures = switch ($Architecture) {
    'Native' { @($native) }
    'Both' { @('arm64', 'x64') }
    default { @($Architecture) }
}
if ($native -eq 'x64' -and $architectures -contains 'arm64') {
    throw 'ARM64 execution cannot be validated on an x64 machine.'
}
if (-not $Threads) { $Threads = [Math]::Max(1, [Math]::Min(8, [Environment]::ProcessorCount)) }
foreach ($arch in $architectures) {
    if ((Get-PeArchitecture (Join-Path $PSScriptRoot "$arch\speech-benchmark.exe")) -ne $arch) {
        throw "The $arch binary has the wrong PE machine type."
    }
}
$runDirectory = Join-Path $OutputDirectory ("run-" + (Get-Date -Format 'yyyyMMdd-HHmmss') +
    '-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
$null = New-Item -ItemType Directory -Path $runDirectory -Force
$runDirectory = (Resolve-Path -LiteralPath $runDirectory).Path
$cpu = @(Get-CimInstance Win32_Processor)
$system = Get-CimInstance Win32_ComputerSystem
$os = Get-CimInstance Win32_OperatingSystem
$battery = @(Get-CimInstance Win32_Battery)
$corpus = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'corpus.json') -Raw | ConvertFrom-Json
$build = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'BUILD-INFO.json') -Raw | ConvertFrom-Json
$report = [ordered]@{
    complete = $false
    utc = [DateTime]::UtcNow.ToString('o')
    native_architecture = $native
    parameters = @{ threads = $Threads; repeats = $Repeats; beam_size = 5; vad = $false }
    cpu = @($cpu | ForEach-Object { $_.Name.Trim() })
    physical_cores = ($cpu | Measure-Object NumberOfCores -Sum).Sum
    logical_processors = ($cpu | Measure-Object NumberOfLogicalProcessors -Sum).Sum
    memory_gib = [Math]::Round($system.TotalPhysicalMemory / 1GB, 2)
    free_memory_gib_before = [Math]::Round($os.FreePhysicalMemory / 1MB, 2)
    windows = $os.Caption
    windows_version = $os.Version
    battery = @($battery | Select-Object BatteryStatus, EstimatedChargeRemaining)
    build = $build
    limitations = @(
        'Synthetic English speech only; no microphone, keyboard or paste acceptance.',
        'Candidate whisper.cpp F16 without VAD; not the production CTranslate2 int8/VAD path.',
        'Both compares this candidate backend across architectures, not candidate versus production.',
        'Portable baseline CPU instructions; GPU/NPU and host-specific tuning are disabled.',
        'Cold means a fresh model process, not a flushed operating-system file cache.',
        'No fixed quality/performance threshold is implied; inspect WER before integration.'
    )
    engines = @()
}
$reportPath = Join-Path $runDirectory 'report.json'
try {
    foreach ($arch in $architectures) {
        $rawPath = Join-Path $runDirectory "$arch-raw.json"
        $executable = Join-Path $PSScriptRoot "$arch\speech-benchmark.exe"
        $process = $null
        try {
            Write-Output "Running $arch on $native with $Threads threads. Synthetic audio only."
            $process = Start-Process -FilePath $executable -WorkingDirectory $PSScriptRoot -PassThru `
                -ArgumentList @('ggml-base.bin', 'corpus.json', "`"$rawPath`"", $Threads, $Repeats) `
                -RedirectStandardOutput (Join-Path $runDirectory "$arch-progress.log") `
                -RedirectStandardError (Join-Path $runDirectory "$arch-engine.log")
            $null = $process.Handle
            if (-not $process.WaitForExit($TimeoutSeconds * 1000)) { throw "$arch benchmark timed out." }
            if ($process.ExitCode -ne 0) { throw "$arch benchmark failed; inspect the local engine log." }
        } finally {
            if ($process -and -not $process.HasExited) {
                Stop-Process -Id $process.Id -Force
                $process.WaitForExit()
            }
            if ($process) { $process.Dispose() }
        }
        $data = Get-Content -LiteralPath $rawPath -Raw | ConvertFrom-Json
        if (-not $data.complete -or $data.architecture -ne $arch -or
            $data.engine_revision -ne $build.whisper_revision -or
            $data.measurements.Count -ne $corpus.Count * 2 * ($Repeats + 1)) {
            throw "$arch returned an incomplete or mismatched report."
        }
        foreach ($measurement in $data.measurements) {
            $reference = @($corpus | Where-Object { $_.id -eq $measurement.case })
            if ($reference.Count -ne 1) { throw 'Unknown corpus case in engine report.' }
            $score = Get-WordScore $reference[0].reference $measurement.text
            $measurement | Add-Member -NotePropertyName accuracy -NotePropertyValue $score
        }
        $summary = @($data.measurements | Where-Object warm | Group-Object case, language |
            ForEach-Object {
                $rows = @($_.Group)
                $values = @($rows | ForEach-Object { [double]$_.seconds })
                [pscustomobject]@{
                    case = $rows[0].case
                    language = $rows[0].language
                    audio_seconds = $rows[0].audio_seconds
                    trials = $rows.Count
                    median_seconds = Get-Median $values
                    median_realtime_factor = (Get-Median $values) / $rows[0].audio_seconds
                    min_seconds = ($values | Measure-Object -Minimum).Minimum
                    max_seconds = ($values | Measure-Object -Maximum).Maximum
                    worst_word_error_rate = ($rows.accuracy.word_error_rate | Measure-Object -Maximum).Maximum
                }
            })
        $report.engines += [ordered]@{
            architecture = $arch
            emulated = $arch -ne $native
            model_load_seconds = $data.model_load_seconds
            system_info = $data.system_info
            summary = $summary
            measurements = $data.measurements
        }
        $report | ConvertTo-Json -Depth 15 | Set-Content -LiteralPath $reportPath -Encoding UTF8
        $summary | Format-Table case, language, audio_seconds, median_seconds, worst_word_error_rate
    }
    $report.complete = $true
} finally {
    $report | ConvertTo-Json -Depth 15 | Set-Content -LiteralPath $reportPath -Encoding UTF8
}
Write-Output "Saved sanitized report: $reportPath"
