# Standalone Windows speech validation

This is a **separate test harness**, not a Kaho feature or a replacement speech
engine. It evaluates a pinned whisper.cpp backend independently of the app.
The existing application, profiles, models, shortcuts and processes are untouched.

Application helpers are built independently by
[`packaging/native/build_native.py`](../../packaging/native/build_native.py).
This harness reuses its pinned source/tool downloads and integrity helpers, but
the application never imports, builds, or bundles the benchmark. See the
[Windows guide](../../docs/windows.md) for application defaults and limitations.

The bundle contains native **ARM64 and x64** executables, the same multilingual
Whisper base model, identical synthetic English WAVs and reference transcripts.
There is **no Python requirement on the test PC**. No microphone, clipboard,
keyboard hook, listening socket, network request or rewrite model is used.

## Run on the Surface / Windows ARM64

Extract the entire ZIP into a user-owned folder. Close other CPU-heavy work if
practical, connect power, and record any deliberate power-mode changes separately.
From PowerShell in that folder:

```powershell
.\Run-Benchmark.ps1 -Architecture Both
```

This runs ARM64 natively, followed by the **same backend's x64 emulated control**.
Both use eight threads (or fewer if the machine has fewer logical processors),
beam size five, and the same model/audio. Each clip is tested in English and
auto-detect mode: one first trial plus three warmed repeats, all in one model
process per architecture. Runtime can be several minutes.

On an x64 PC, use `.\Run-Benchmark.ps1` for the native x64 control. ARM64 execution
on x64 is rejected, not reported as passing. `-Threads 4` or `-Repeats 1` can be
used for explicit comparative runs; do not compare different parameters silently.

The unsigned executables and scripts may be blocked by Windows or company policy.
**Do not disable security controls or bypass execution policy.** SHA-256 integrity
checks do not establish publisher identity. No administrator access is required.

Share only `results\run-...\report.json`. It includes architecture, CPU/RAM,
power-related battery observations, cached-model load time, first/warm wall and
CPU time, process memory, synthetic outputs and normalized word error rates.
No username, hostname, real transcript history or user audio is collected.
Engine/progress logs remain local and may contain local paths. The original
package hash manifest is checked before executable launch.

## Interpretation and release gates

- The candidate uses **GGML F16 weights without VAD**, not the production
  faster-whisper/CTranslate2 int8 + VAD pipeline. Architecture comparisons within
  this bundle are controlled; direct production-versus-candidate speed claims
  require a separate matched workload and accuracy comparison.
- Both builds use portable baseline CPU instructions, not GPU/NPU acceleration
  or host-specific tuning. The ARM64 build targets NEON; x64 uses its baseline
  instruction set. Neither is a tuned production release.
- Model files are local. "First" does not mean OS caches were flushed.
- Clip durations are the actual complete SAPI utterances, not trimmed 10/30/60
  second slices; using complete utterances makes their references unambiguous.
- Word error rate ignores case and punctuation. Lower latency alone is not a
  passing accuracy result. Technical vocabulary, multilingual speech, silence,
  low volume, microphone capture, cancellation and paste still need acceptance.
- The application now selects native speech on ARM64. Benchmark results for
  this harness still do not establish app latency: it omits the app's VAD,
  capture, instruction handling and paste. Long-recording consistency and
  comparison against the current app on the same machine remain acceptance work.

## Build on Windows x64

From the Kaho checkout and its existing Windows development environment:

```powershell
.\.venv\Scripts\python.exe tools\speech_benchmark\build.py --fetch
```

`--fetch` explicitly permits downloads of the pinned public toolchain, upstream
source and model. All downloaded tools/model are SHA-256 checked. Without it,
only an existing verified cache is used. Tools stay under
`build-release\native-runtime`; benchmark outputs stay under
`build-release\speech-validation`. No global PATH, installed SDK or machine
configuration changes are made. The builder requires Python 3.11+ and pywin32
for generating synthetic speech, already present in Kaho's development venv.

Output: `build-release\speech-validation\Kaho-Speech-Validation.zip` and checksum.
Keep the checksum alongside the ZIP. Existing package output must be moved aside
before rebuilding. Upstream revisions, tool hashes, harness hashes, architectures
and limitations are recorded in the bundle. Dependency licenses accompany it.
