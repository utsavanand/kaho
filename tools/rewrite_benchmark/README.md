# Windows rewrite benchmark

This optional tool compares Kaho's previous x64 rewrite implementation,
optimized x64 implementation, and native worker with synthetic text and an
already-cached Qwen3-4B-Instruct-2507 Q4_K_M model. It is not part of app setup,
startup, or packaging. For application architecture and production builds, see
the [Windows guide](../../docs/windows.md#automatic-rewrite-engine-selection)
and [native worker build](../../packaging/README.md#native-inference-workers).

## Run

From a source checkout with Windows dependencies installed and the rewrite
model already cached (or supply `--model <existing-gguf>`):

```powershell
.\.venv\Scripts\python.exe tools\rewrite_benchmark\benchmark.py `
    --engines legacy cpu --output build-release\rewrite-benchmark\x64-report.json
# On a physical ARM64 PC, compare the emulated wheel with native inference:
.\.venv\Scripts\python.exe tools\rewrite_benchmark\benchmark.py `
    --engines legacy native --output build-release\rewrite-benchmark\arm64-report.json
```

For native measurements, first build the production workers with
`.\.venv\Scripts\python.exe packaging\native\build_native.py --engine rewrite --fetch`.
The builder uses pinned tools without machine-wide installs. Runtime files live
under `build-release\native-runtime\native-rewrite`.

`--iterations` controls repetitions (default three). `--native-architecture`
selects an explicit helper for same-engine comparisons; normally omit it to
match the host. The x64 native helper is a baseline SSE2 protocol/reference
build, **not** the optimized Python engine used by the app on Intel/AMD.
Its speed ratio against ARM64 is not the improvement over the old application.

## Interpretation and privacy

The report separates model loading from requests, alternates already-clean,
cleanup, and selected-edit cases, checks exact expected outputs, and records
latencies and medians. A mismatched result or rewrite warning exits nonzero.
The tool uses the same prompts and clean-mode guards as the app.

Only built-in synthetic text is used. It does not open a microphone, read a
clipboard/profile, paste text, download weights, or change settings. Each engine
is closed after its run. Short synthetic cases do not certify device-wide
latency or quality; run native ARM64 measurements on physical ARM64 hardware
and evaluate accuracy as well as speed.
