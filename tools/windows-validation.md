# Optional Windows validation tools

These developer tools are separate from Windows setup and packaging. They are
not bundled with Kaho and do not run during installation or app startup.
For user-facing instructions, see the [Windows guide](../docs/windows.md).

| Tool | Purpose |
| --- | --- |
| [Speech benchmark](speech_benchmark/README.md) | Same-engine ARM64/x64 comparison with identical synthetic audio, model, parameters, and word-error reporting |
| [Rewrite benchmark](rewrite_benchmark/README.md) | Legacy/optimized/native rewrite correctness and latency with synthetic prompts and cached weights |
| `simulate_windows.py` | Opt-in application-path checks using synthetic SAPI speech, offline models, and a disposable text editor |

## Application simulation

Requires the existing Windows development environment and cached speech/rewrite
models. It never downloads missing models. The following modes do not use the
desktop, microphone, clipboard, or native keyboard input:

```powershell
.\.venv\Scripts\python.exe tools\simulate_windows.py --audio-only
.\.venv\Scripts\python.exe tools\simulate_windows.py --instruction-only
```

Audio-only checks cover quiet speech, silence, and noise with CTranslate2.
Instruction-only checks exercise dictation/prompt/resume segmentation and local
rewriting, including a requested expansion. These are synthetic model checks,
not physical microphone, accessibility, or RDP certification.

**Use a dedicated interactive test session for desktop modes.** They create a
disposable editor, change focus, synthesize hotkeys, and temporarily manipulate
the real clipboard. Quit other listening Kaho instances first, including RDP
client/host copies, and do not type or copy while a desktop simulation runs.
Do not run these modes unattended on a shared desktop.

```powershell
.\.venv\Scripts\python.exe tools\simulate_windows.py
# Clipboard-only exercises restoration without inference:
.\.venv\Scripts\python.exe tools\simulate_windows.py --clipboard-only
```

`--headless` simulates focus/input and does not validate real global hotkeys.
The simulator uses a temporary profile and synthetic audio, not your dictation
history or microphone. Clipboard restoration is best effort and must not replace
newer user copies. Nothing is uploaded. Reports and logs should still be reviewed
before sharing; local errors can contain filesystem paths.

## Focused regression tests

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_native_build tests.test_speech_benchmark -v
# Opt in after building the standalone speech benchmark:
$env:KAHO_SPEECH_TEST_EXE = (Resolve-Path build-release\speech-validation\Kaho-Speech-Validation\x64\speech-benchmark.exe).Path
.\.venv\Scripts\python.exe -m unittest tests.test_speech_benchmark -v
```

The Windows CI selector includes offline harness tests. Real-model benchmarks
and interactive desktop simulations remain manual acceptance work; passing
them is not permission to publish a supported Windows release.
