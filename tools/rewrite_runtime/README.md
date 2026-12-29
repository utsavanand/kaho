# Windows native rewrite worker

Kaho selects a persistent, CPU-only ARM64 llama.cpp helper on Windows ARM64,
including when the UI/Python process is emulated x64. Intel/AMD PCs retain the
optimized x64 llama-cpp-python wheel. Both use the existing pinned Qwen3 4B
Q4_K_M weights, ChatML formatting, greedy decoding, 8,192-token context and
up to eight CPU threads. Cloud providers remain opt-in.

The x64 adapter computes the clean-check confidence using the public logits
processor callback for its single generated token. It no longer requests logits
for every input token. The native worker likewise computes only last-token
logits. The confident-clean shortcut and negation guard remain intact.

The helper uses bounded anonymous pipes, not a local HTTP server, and never
writes message or instruction text to disk. Matching prompt prefixes may reuse
the in-memory KV cache, but each request contains its own complete prompt; no
conversation history is appended. Cancellation kills an in-flight native worker;
the next rewrite lazily reloads it. A failed/incomplete rewrite keeps the original
text. A parent-process watcher prevents orphan helpers.

## Build and package

```powershell
.\.venv\Scripts\python.exe tools\rewrite_runtime\build.py --fetch
```

This builds both PE architectures from the exact llama.cpp revision vendored by
the locked llama-cpp-python version. It reuses the speech harness's pinned
LLVM-MinGW/CMake/Ninja toolchain, without machine-wide installs. Binaries, source
hashes and license notices are under
`build-release\rewrite-runtime\native-rewrite`. The portable release bundles that
runtime directory only, not this benchmark or any model weights. The source
installer prepares the helper on ARM64.

The x64 native helper is a portable SSE2 reference for testing the protocol and
same-engine ARM64 comparisons, **not** the app's default x64 engine. It can be
slower than the optimized Python wheel; do not report its ARM64/x64 speed ratio
as an improvement over the previous app.

## Separate performance and correctness checks

Run from a source checkout with the Windows dependencies installed and the
rewrite model already cached (or supply `--model <existing-gguf>`):

```powershell
.\.venv\Scripts\python.exe tools\rewrite_runtime\benchmark.py `
    --engines legacy cpu --output build-release\rewrite-runtime\x64-report.json
# On the actual ARM64 PC, compare the old emulated wheel against the native worker:
.\.venv\Scripts\python.exe tools\rewrite_runtime\benchmark.py `
    --engines legacy native --output build-release\rewrite-runtime\arm64-report.json
```

The tool uses only built-in synthetic text, reports model loading separately,
alternates already-clean/cleanup/selected-edit cases, checks exact expected
outputs, and records per-request latency plus medians. It does not open a
microphone, read a clipboard/profile, paste text, download weights, or modify
settings. These short cases are not a device-wide latency/quality certification.
ARM64 performance still requires execution on physical ARM64 hardware.

Optional real-model integration tests:

```powershell
$env:KAHO_REWRITE_TEST_MODEL = 'C:\path\Qwen3-4B-Instruct-2507-Q4_K_M.gguf'
.\.venv\Scripts\python.exe -m unittest tests.test_windows_rewrite -v
```
