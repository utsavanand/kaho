Set-StrictMode -Version Latest

function Get-NativeArchitecture {
    if (-not ('KahoSpeechBench.Native' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
namespace KahoSpeechBench {
    public static class Native {
        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        public static extern bool IsWow64Process2(IntPtr process, out ushort machine, out ushort native);
    }
}
'@
    }
    [uint16]$machine = 0
    [uint16]$native = 0
    if (-not [KahoSpeechBench.Native]::IsWow64Process2([IntPtr](-1), [ref]$machine, [ref]$native)) {
        throw 'Cannot determine native host architecture.'
    }
    switch ($native) {
        0x8664 { return 'x64' }
        0xAA64 { return 'arm64' }
        default { throw 'This harness supports Windows x64 and ARM64 hosts only.' }
    }
}

function Get-PeArchitecture {
    param([Parameter(Mandatory)][string]$Path)
    $stream = [IO.File]::OpenRead($Path)
    $reader = [IO.BinaryReader]::new($stream)
    try {
        if ($stream.Length -lt 64 -or $reader.ReadUInt16() -ne 0x5A4D) {
            throw 'Invalid DOS header.'
        }
        $stream.Position = 0x3C
        $offset = $reader.ReadUInt32()
        if ($offset -lt 64 -or $offset -gt $stream.Length - 6) { throw 'Invalid PE offset.' }
        $stream.Position = $offset
        if ($reader.ReadUInt32() -ne 0x4550) { throw 'Invalid PE signature.' }
        switch ($reader.ReadUInt16()) {
            0x8664 { return 'x64' }
            0xAA64 { return 'arm64' }
            default { throw 'Unsupported executable architecture.' }
        }
    } finally { $reader.Dispose() }
}

function Assert-BenchmarkHashes {
    param([Parameter(Mandatory)][string]$Directory)
    $root = [IO.Path]::GetFullPath($Directory).TrimEnd('\') + '\'
    $hashes = Get-Content -LiteralPath (Join-Path $root 'SHA256SUMS.json') -Raw | ConvertFrom-Json
    $required = @('Run-Benchmark.ps1', 'Benchmark-Helpers.ps1', 'dependencies.json', 'BUILD-INFO.json',
        'corpus.json', 'ggml-base.bin', 'x64/speech-benchmark.exe', 'arm64/speech-benchmark.exe')
    foreach ($name in $required) {
        if ($hashes.PSObject.Properties.Name -notcontains $name) {
            throw "Hash manifest is missing $name."
        }
    }
    foreach ($entry in $hashes.PSObject.Properties) {
        if ([IO.Path]::IsPathRooted($entry.Name) -or $entry.Name.Contains(':')) {
            throw 'Absolute paths are not allowed in the hash manifest.'
        }
        $path = [IO.Path]::GetFullPath((Join-Path $root $entry.Name))
        if (-not $path.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'Hash manifest path escapes the bundle.'
        }
        if ($entry.Value -notmatch '^[a-f0-9]{64}$' -or
            (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $entry.Value) {
            throw "Hash mismatch: $($entry.Name)"
        }
    }
    $corpus = Get-Content -LiteralPath (Join-Path $root 'corpus.json') -Raw | ConvertFrom-Json
    foreach ($item in $corpus) {
        if ($hashes.PSObject.Properties.Name -notcontains $item.file) {
            throw 'A corpus audio file is missing from the hash manifest.'
        }
    }
}

function Get-WordScore {
    param([AllowEmptyString()][string]$Reference, [AllowEmptyString()][string]$Hypothesis)
    $pattern = "[\p{L}\p{M}\p{Nd}]+(?:'[\p{L}\p{M}\p{Nd}]+)*"
    $expected = @([regex]::Matches($Reference.Replace([char]0x2019, "'").ToLowerInvariant(), $pattern) |
        ForEach-Object { $_.Value })
    $actual = @([regex]::Matches($Hypothesis.Replace([char]0x2019, "'").ToLowerInvariant(), $pattern) |
        ForEach-Object { $_.Value })
    $previous = New-Object int[] ($actual.Count + 1)
    for ($column = 0; $column -le $actual.Count; $column++) { $previous[$column] = $column }
    for ($row = 1; $row -le $expected.Count; $row++) {
        $current = New-Object int[] ($actual.Count + 1)
        $current[0] = $row
        for ($column = 1; $column -le $actual.Count; $column++) {
            $substitution = [int]($expected[$row - 1] -ne $actual[$column - 1])
            $current[$column] = [Math]::Min([Math]::Min(
                $previous[$column] + 1, $current[$column - 1] + 1),
                $previous[$column - 1] + $substitution)
        }
        $previous = $current
    }
    $errors = $previous[$actual.Count]
    return [pscustomobject]@{
        reference_words = $expected.Count
        output_words = $actual.Count
        word_errors = $errors
        word_error_rate = if ($expected.Count) { $errors / [double]$expected.Count } else { $null }
    }
}

function Get-Median {
    param([double[]]$Values)
    if (-not $Values.Count) { throw 'Cannot calculate a median without measurements.' }
    $ordered = @($Values | Sort-Object)
    $middle = [int][Math]::Floor($ordered.Count / 2)
    if ($ordered.Count % 2) { return $ordered[$middle] }
    return ($ordered[$middle - 1] + $ordered[$middle]) / 2
}
