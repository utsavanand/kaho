# Kaho for Windows (preview)

This is an upstream-oriented Windows implementation alongside the existing
macOS app, not a replacement for it. The upstream DMG/Homebrew releases still
require macOS. No hosted fork, release, or pull request is required to run this
checkout.

The core feature surface is implemented, but **complete platform parity is not
yet certified**. Native text insertion has been checked in a disposable Windows
editor; that does not certify microphone quality, RDP delivery, or accessibility
and focus behavior in your applications. See the verification section before
relying on automatic paste.
The Windows ZIP is a development preview, not yet equivalent to the signed
macOS release. See the [Windows release alignment](../packaging/README.md#windows-release-alignment)
requirements before treating it as a finished product distribution.

## Quick start

1. Use a [Windows ZIP app](#portable-windows-package), or
   [install from source](#install-and-run-from-source). The macOS download is
   not a Windows build.
2. Open Kaho and wait for **Ready to dictate**. First use downloads the speech
   model; rewriting downloads its separate model when first needed.
3. Focus the app you want to type into, hold **Right Alt**, wait for
   **Recording**, speak, and release. Alternatively, use Kaho's recording
   button and copy the result yourself.
4. To change existing text, follow [Edit selected text](#edit-selected-text).
   Closing Kaho's window only hides it; use the tray's **Quit** to stop it.

<a id="portable-windows-package"></a>

## Windows ZIP app (preview)

The standalone x64 candidate bundles Python, Tk and the native dependencies. The
destination PC does not need Python, Git, or this checkout. It is an **unsigned
experimental build**, not a signed Windows installer or a certified release.

Here, **portable** means an extract-and-run ZIP app without a setup wizard.
It does not mean all data stays beside the EXE: settings/history live under
`%LOCALAPPDATA%\Kaho`, and downloaded models use the Hugging Face cache.

1. Copy `Kaho-2.4.20-windows-x64-unsigned.zip` and its adjacent `.zip.sha256` file
   from `build-release\windows` to the other Windows PC.
2. Compare `Get-FileHash <zip-path> -Algorithm SHA256` with the provided checksum.
   Extract the entire ZIP into a permanent folder; keep `Kaho.exe` and `_internal`
   together. Do not run it inside the ZIP.
3. Quit any already-running source/packaged Kaho, then double-click `Kaho.exe`.
   Models download on first use; they are not bundled. Follow your organization's
   policy if Windows blocks an unsigned application.

Optional Start/desktop shortcuts, run from the extracted folder:

```powershell
.\portable-shortcut.ps1 -Action Install
.\portable-shortcut.ps1 -Action Uninstall
```

Both support `-WhatIf`. Uninstall removes the helper's shortcuts, not your personal
settings/history. Quit Kaho before removing its extracted folder. Existing source
and packaged copies share `%LOCALAPPDATA%\Kaho` and the single-instance lock.

To check the package without opening a microphone, reading the clipboard, sending
keystrokes or loading your profile:

```powershell
$report = Join-Path $env:TEMP 'kaho-smoke.json'
$process = Start-Process .\Kaho.exe -ArgumentList "--self-test `"$report`"" -Wait -PassThru
$process.ExitCode
Get-Content $report
```

Exit code zero and `"ok": true` confirm native dependency/CPU-engine loading, Tk,
and spawned subprocess startup. This is not a microphone or real-app paste test.

### Windows-managed installation and updates

Maintainers can now produce a signed `.msix` using the
[MSIX build](../packaging/README.md#windows-msix-installation-and-updates).
Open an approved signed package in Windows App Installer to install Kaho and its
Start entry. Windows manages same-identity upgrades and removal through Settings
> Apps. This path needs Windows 10 build 19041+ or Windows 11, including x64
emulation on ARM64.

**Check for Windows updates** looks only for newer, stable Windows MSIX assets in
the upstream repository. It never offers a Mac download, unsigned preview, or
downgrade. With your confirmation, Kaho downloads the package with progress,
checks its size and GitHub-provided SHA-256 digest, and opens Windows App Installer.
Windows then verifies the full package signature, publisher and package identity
before installation. No running files are overwritten by Kaho.

There is no published signed Windows channel yet. Until the publisher identity
and certificate are approved and clean-machine acceptance passes, use the ZIP
preview; the update screen will correctly say no newer verified installer is
published. Do not enable Developer Mode, trust a test certificate, or disable
SmartScreen to bypass these gates. MSIX has Windows-managed app-data isolation:
profile migration, cache sharing, and data retention on uninstall must be checked
on a clean machine before moving an existing ZIP/source profile to MSIX.

### Build a candidate

Maintainers can build and verify the ZIP with the
[Windows packaging instructions](../packaging/README.md#windows-zip-preview).
End users do not need the build tools. The app contains neither benchmarks nor
downloaded model weights or user data.

### Automatic speech engine selection

Startup displays the current stage: engine selection/verification, cache lookup,
download of missing speech weights, and loading the model into memory. An animated
activity bar and elapsed time remain visible until **Ready to dictate**; recording
is disabled until loading succeeds. The bar is not a percentage or a network
health check. First setup can take several minutes depending on the model and
connection. Later launches reuse cached weights but still load them into memory.
Missing offline weights and failed downloads show recovery instructions instead
of declaring the app ready. Rewriting's separate model is still downloaded lazily
on first use, not during speech startup.
Background release checks never replace loading or failure messages. The original
startup error also remains available in the local Diagnostics draft.
Setup uses a compact card instead of the recording controls and large headings.
**Details** shows the full current stage or failure; **Restart Kaho** is available
after a failure. The normal recording view returns when speech is ready.

2.4.16 fixes fresh native-speech/rewrite downloads in the windowed app: the model
downloader no longer attempts to write terminal progress bars when no console
exists. Download failures include a safe error category in **Details**, with
specific guidance for certificate, access, disk-space, and missing-model errors.
TLS verification remains enabled.

Starting with 2.4.12-windows, **Automatic (match this PC)** uses native
whisper.cpp speech inference on Windows ARM64 (including Snapdragon PCs), and
keeps faster-whisper/CTranslate2 CPU int8 on Intel/AMD x64. Windows host detection
works even when Kaho's x64 Python/UI runs under ARM emulation. The UI and capture
dependencies remain x64; this is not an entirely ARM64 application.

Both native helpers and their licenses are bundled with the portable app; no
compiler is required on the destination PC. The source installer builds them on
ARM64 using pinned, locally cached cross-compilation tools. This first setup
downloads a substantial toolchain; it does not install machine-wide tools.
Speech weights download on first use from a pinned repository revision.
The native engine keeps its model loaded, uses CPU beam size five and up to eight
threads, and retains the existing Silero silence filter. It uses GGML F16 weights,
not CTranslate2 int8. Audio goes through anonymous pipes, never temporary files
or a network service. Recording, spoken edits, cancellation and paste rules are
unchanged.

Existing profiles without an engine setting also use Automatic. Explicit choices
are preserved. Override under **Settings > Advanced > Speech engine**, then
restart, or use `--speech-engine ctranslate2` / `--speech-engine whispercpp`.
Standard tiny/base/small/medium (including `.en`) and large-v1/v2/v3 names are
supported natively. Automatic keeps custom model names/folders on CTranslate2;
explicit native selection rejects unsupported models rather than substituting
weights. Missing/damaged native files or failed downloads produce an actionable
error, not a silent slower fallback. Offline mode requires the selected engine's
weights already cached; the engines do not share weight formats.
To try the native override from an Intel/AMD source checkout, first run
`.\.venv\Scripts\python.exe packaging\native\build_native.py --engine speech --fetch`.

Native ARM64 synthetic benchmarks showed good short/medium latency, but long
recordings had variable latency. This switch does not claim those stalls are
fixed or that every Windows device has been validated.

### Automatic rewrite engine selection

Starting with 2.4.18, local rewriting and spoken edits also select native ARM64
llama.cpp on ARM64 PCs. Intel/AMD PCs keep the optimized x64 llama-cpp-python
engine. Both reuse the same cached Qwen3-4B-Instruct-2507 Q4_K_M weights and
existing prompts; no new model download or setting change is required for an
already-cached model. The model remains loaded between requests. This remains
CPU inference, not GPU/NPU acceleration.

Both paths now compute only the last input token's logits rather than every
input token's logits. The preliminary confident-clean check is retained because
it can avoid regenerating an already-clean message; spoken instructions still
use one generation request. Output limits, cancellation, cloud preferences and
the clean-mode negation guard are unchanged. Native cancellation stops the
helper, and the next rewrite reloads it. Missing or damaged helpers preserve the
original text rather than silently falling back to emulated rewriting.

The portable package includes both helper architectures and their licenses under
`_internal\native-rewrite`. Text travels through anonymous pipes, not files or a
network service. The [native worker build](../packaging/README.md#native-inference-workers)
is independent of optional performance tooling. Actual ARM64 latency must be
measured on the destination PC; no universal speedup is promised.

## Install and run from source

Requires Windows 10/11 x64 or Windows 11 ARM64 with x64 emulation, x64 Python
3.11-3.13 with Tkinter (included in the
python.org installer), and a microphone supporting 16 kHz mono capture.
Python 3.12 was used for verification. No GPU, administrator access, account, or
API key is required. Internet is needed for dependency and initial model downloads.
Allow desktop microphone access in Windows Settings.

From this checkout in PowerShell:

```powershell
.\install-windows.ps1
```

The installer selects a hash-pinned lock for the virtual environment's Python
version, checks it against `requirements-windows.txt`, and verifies dependency
consistency after installation. Python 3.11 uses NumPy 2.4.6; Python 3.12/3.13 use
the current 2.5.4 baseline. The existing `.venv` is reused rather than upgraded
to a different interpreter.

Then open **Start > Kaho** or double-click **Kaho** on your desktop. The shortcuts
use `pythonw.exe`, so no terminal window opens. You can also pin the Start entry
to Start or the taskbar using Windows' context menu.

For an existing source installation, add or refresh these shortcuts without
reinstalling dependencies:

```powershell
.\create-windows-shortcuts.ps1
```

Shortcuts use your saved Settings rather than temporary command-line overrides.
They are per-user and require no administrator access. This is still a
source-backed app, not a standalone packaged executable: keep this checkout and
its `.venv` in place. If you move them, remove the old Kaho shortcuts and recreate
them from the new location. To remove the launchers, delete the Kaho desktop and
Start menu shortcuts; your settings and history are separate.
`.\run-windows.ps1` remains available for terminal-based troubleshooting.

If PowerShell blocks scripts, follow your organization's policy. Equivalent steps:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe packaging\lock_windows.py --check
$lock = .\.venv\Scripts\python.exe -c "import sys; print(f'requirements-windows-py{sys.version_info.major}{sys.version_info.minor}.lock')"
.\.venv\Scripts\python.exe -m pip install --require-hashes --no-deps --only-binary=:all: -r $lock
.\.venv\Scripts\python.exe -m pip check
# On ARM64, prepare the native helper before launching (the installer does this):
# .\.venv\Scripts\python.exe packaging\native\build_native.py --fetch
.\.venv\Scripts\python.exe kaho_windows.py
```

Stop if any command fails. Do not bypass lock verification to make installation
continue.

Click **Start recording**, wait for **Recording**, speak, then click **Stop
recording**. Your transcript appears in the main window. You can edit it, select
all with **Ctrl+A**, undo with **Ctrl+Z**, then click **Copy** to copy the edited
text. The editor is temporarily read-only during recording/transcription; a
cancelled live preview restores your draft. Manual edits are not saved to History;
a successful new dictation replaces the draft. Button recordings never
automatically replace your clipboard or paste into another window.
Using the recording shortcut while a Kaho window is focused follows the same
display-and-copy behavior: Kaho does not paste into its own transcript editor
or settings fields.

Each recording's result is finalized at most once, including delayed paste
callbacks. Duplicate completion events cannot paste or append history again,
and a failed/possibly partial paste is not automatically retried. You can still
use Copy manually. Intentional identical text in separate recordings is retained.

For direct dictation, switch to the destination app, hold **Right Alt**, wait for
**Recording**, speak, and release. **Escape** discards the current recording
or pending result. Double-tap Right Alt to record hands-free; tap again to stop.
Alternatively choose **Tap to start, tap to stop** in Settings. The compact floating
pill is click-through, like macOS; stop with the hotkey or the main window, and
cancel with Escape or the main window's Cancel button.

To use both gestures without switching settings, choose **Hold or tap to record**:
hold the hotkey while speaking and release to finish, or tap it briefly to start
hands-free recording and press it again to stop. A tap is a press lasting at most
450 ms. Recording starts on key-down in both cases; a short release keeps the same
microphone stream open. In this combined mode, a second tap stops rather than
locking via double-tap. The separate Hold and Tap modes retain their original behavior.

The main window includes your latest transcript and a Rewrite selector.
Settings groups recording, writing, privacy, and advanced options into tabs.

The tray menu opens Settings, Dictionary, History, recent transcripts, diagnostics,
restart, and quit. Closing the main window hides it when the tray is available;
**Quit** exits. Quit waits for the current model operation to stop safely.
**Ctrl+,** opens Settings from the main window.
Launching again restores the existing main recording window, not History.
After updating the source, Quit the running instance and relaunch once to load
the new code; closing its window only hides it and does not apply updates.

```powershell
.\run-windows.ps1 --trigger toggle --hotkey alt_r --language en
.\run-windows.ps1 --trigger both --hotkey alt_r
.\run-windows.ps1 --hotkey none
.\run-windows.ps1 --rewrite clean
.\run-windows.ps1 --model small --vocabulary "Kaho, Contoso, PostgreSQL"
.\run-windows.ps1 --offline
.\run-windows.ps1 --list-devices
.\run-windows.ps1 --device 1
.\run-windows.ps1 --data-dir "C:\path with spaces\Kaho-test-profile"
```

CLI overrides affect this launch; Settings saves persistent choices. A speech-model
change takes effect after Restart. Shortcuts include Right Alt, Right Ctrl,
Right Shift, and Left Alt. Choose **No shortcut** for button-only recording. Old function-key
profiles automatically load with Right Alt while preserving other preferences.
Shortcuts are observed, not suppressed: choose a key the destination app does not
use. Right Alt can act as AltGr on some keyboard layouts.

## Remote Desktop (RDP)

For the most reliable setup, run Kaho on the **local physical PC** so audio
doesn't cross the RDP connection. Copy the transcript and paste into the remote
session if clipboard redirection is allowed by your organization.

If Kaho runs on the remote machine:

1. On your **local PC**, open Remote Desktop Connection before connecting:
   **Show Options > Local Resources > Remote audio > Settings > Remote audio
   recording > Record from this computer**. Reconnect after changing it.
   Other RDP clients may label this setting Microphone redirection.
2. Check that the intended local microphone receives sound in Windows sound
   settings and that desktop microphone access is allowed. Redirection can be
   restricted by server/organization policy; contact your administrator rather
   than bypassing it.
3. Quit and relaunch Kaho. Under **Settings > Recording > Microphone**, choose
   **Remote Audio (MME)** if listed, or the Windows default when it is the
   redirected input. The picker excludes inputs that cannot capture 16 kHz mono.
   A Remote Audio WASAPI entry may support only 44.1 kHz and therefore not appear.
   Device numbers can change on reconnect; check the selection again.
4. Prefer **Start recording / Stop recording**, then edit and **Copy**. Wait for
   Recording before speaking; watch the audio bars. A very-low-signal warning
   means the app is receiving little or no audio, not that the speech model
   needs changing. Try **Rewrite: Off** while troubleshooting to isolate speech
   recognition from rewriting.

Right Alt/AltGr is recognized by Kaho, but RDP may intercept keys or lose modifier
press/release events. There is no server-side fix for events the client never
forwards. **Right Ctrl + Tap to start, tap to stop** is an alternative to try,
not a guarantee. Button recording remains available if the global keyboard hook
stops. The UI identifies remote sessions without changing your saved preferences.

For automatic paste, keep the destination app focused until Kaho finishes.
If a modifier still appears held, Kaho waits up to one second for its release
without blocking Cancel, then pastes only if the destination still has focus.
It never switches focus for you. If the destination loses focus or the modifier
remains held, the status explains which check blocked pasting and leaves the
transcript copied for manual paste. Recording inside Kaho itself always uses
the in-app editor and explicit Copy instead of automatic paste.

Capture requests higher driver buffering, and quiet speech gets bounded gain
(at most 10x) before Whisper's voice-activity filtering. These help with some
quiet/bursty inputs but cannot repair missing microphone redirection, clipping
or network audio loss. Interrupted capture is still discarded rather than
silently producing a partial transcript.

Microsoft documents the [audio-capture redirection controls and policy precedence](https://learn.microsoft.com/azure/virtual-desktop/redirection-configure-audio-video#configure-audio-capture-redirection).

## Feature parity

| Feature | Windows implementation |
|---|---|
| Local dictation | CTranslate2 CPU/int8 on x64, native whisper.cpp/F16 on ARM64; multilingual `base` by default; configurable model/language/microphone |
| Hold, toggle, hands-free | Separate Hold/Tap modes plus combined hold-or-tap mode; double-tap latch in Hold mode; Escape cancellation |
| Button recording | Start/stop/cancel, in-window transcript and explicit Copy; no external context or automatic paste |
| Recording pill | Rounded, click-through 40px overlay with 22 audio bars, elapsed timer, phase dots and live words; widens for previews |
| Dictionary | Persistent editable terms used as speech hints, with conservative spelling correction |
| Words on screen | Bounded UI Automation reads of the original window; optional, per-recording, in memory |
| Spoken instructions | Hold Right Shift when Right Alt records; Left Ctrl when Left Alt records; otherwise Left Shift. Release to resume the message |
| Edit selected text | Instruction-only dictation rewrites the selection; UI Automation with Ctrl+C fallback |
| Standalone selection edit | Hold Right Shift alone after selecting text; Right Ctrl if Right Shift records. Confirmed selection required before microphone startup; read-only/unknown editability copies the result |
| Off / Clean up / Structured / Caveman | Same mode labels as macOS; local Qwen3-4B-Instruct-2507 GGUF, confident-clean shortcut and clean-mode negation guard |
| Optional cloud AI | Same shared provider catalog as macOS; speech and rewrite have separate opt-in, verified keys, Auto model discovery and local fallback |
| Clipboard | Materialized text, HTML/RTF, DIB images and file lists; delayed restore that respects newer copies; unreadable formats use clipboard-free Unicode insertion |
| History and settings | Persistent local profile, history opt-out, copy/clear, recent-transcript tray menu |
| Recovery | Separate bounded microphone process, error recovery, restart, single-instance lock per profile |
| Diagnostics and updates | Previewed/confirmed bug submission, opt-in log, email draft fallback; verified Windows-only downloads handed to App Installer |

With **Right Alt** as the recording shortcut, hold **Right Shift** to mark
instructions; Left Shift and Ctrl do not mark prompts with this binding.
Left Alt recording still uses Left Ctrl. Other recording shortcuts use Left Shift;
Right Ctrl also remains supported when Right Shift records, and either Shift works
with Right Ctrl or No shortcut. Instructions take precedence even when rewriting is Off.
With **Right Alt + Hold or tap to record** (or the separate tap-to-toggle mode), for example:

1. Tap and release Right Alt. Dictate your first paragraph.
2. Hold **Right Shift** and say "This is for my colleague; make it more candid,
   in two paragraphs." The pill shows **Instruction**.
3. Release Right Shift and continue dictating your second paragraph.
4. Tap and release Right Alt to finish. The instruction is applied to the
   whole message; the spoken prompt itself is not pasted.

You can hold/release the instruction key more than once. One microphone recording stays
open throughout; marked instruction spans and message spans are transcribed
separately. With a hold-to-record shortcut, keep that recording key held while
you press/release the instruction key, then release the recording key to finish.
These are global, unsuppressed shortcuts. Left Alt can also activate application
menus or participate in shortcuts such as Alt+Tab; those presses can trigger
recording too. Right Alt can act as AltGr on some layouts; RDP must forward it.

### Edit selected text

**Simplest gesture:** select text, hold **Right Shift alone**, wait for
**Instruction**, speak the edit, and release. If Right Shift is the recording
hotkey, use **Right Ctrl alone** instead. A brief tap, typing a capital,
Shift-arrow, or Shift-click does not start this gesture. It is disabled with
**No shortcut**.

Kaho requires a selection from UI Automation before opening the microphone.
No supported selection means no recording; use the two-key method below for
apps that need the clipboard fallback. Read-only or unconfirmed editability
copies the edit rather than typing over the selection. Escape, a changed window,
or another keyboard/mouse action cancels the standalone edit.

To edit existing text with the default **Right Alt / Hold** binding:

1. Select the text in the destination app.
2. Hold **Right Shift first**, then hold **Right Alt**. Wait for **Instruction**.
3. Say only the edit, for example "Change Thursday to Friday; keep everything else."
4. Release Right Alt, then Right Shift. Keep the destination app focused until
   the result replaces the selection.

This works even with **Rewrite: Off**. For tap-to-toggle recording, keep Right
Shift held throughout the instruction-only recording and tap Right Alt to start
and stop. Do not click Kaho's recording button for an external selection: button
recording intentionally does not read or paste into another app.
When selection/context is unavailable, the app may require manual copy/paste.
Password fields detected through accessibility are rejected.

If Windows advertises a clipboard format that cannot be read (including some
RDP/protection metadata), Kaho leaves the clipboard unchanged and inserts the
transcript as Unicode keyboard input instead. This fallback still requires the
original window to have focus and all modifiers to be released. Apps that reject
injected input, including elevated windows, may still require explicit Copy and
manual paste. Partial input is never automatically retried.

### Visual alignment with macOS

The [Kaho website](https://kaho.utsava.xyz/) and its
[demo video](https://kaho.utsava.xyz/videos/kaho-explainer.mp4) are the visual
reference: warm charcoal, orange accents, serif headings, and the compact
recording pill. Dark appearance matches the demo; **Settings > Advanced >
Appearance** also offers the site's warm light palette. Restart to apply a
change. Windows uses installed Georgia/Segoe UI fonts rather than downloading
the site's Instrument Serif/Geist fonts.

The waveform app icon follows `assets/logo.svg`. The tray remains available when
the main window is closed. Rewrite/trigger names and common recording phases are
checked against the canonical macOS dictionaries in `kaho.py` by
`tests.test_windows_ui.MacOSContractTests`, so upstream label drift fails a test.
The reference macOS checkout is v2.4.11 plus upstream fixes (`c4bb0e8`).

Windows retains an optional record/copy window and maps Option to Right Alt.
Its solid rounded pill approximates the Mac frosted-glass HUD; it does not claim
native AppKit blur or identical platform rendering. Platform-specific macOS UI,
packaging, and inference remain unchanged.

### Architecture and upstream scope

- `kaho_windows.py` owns recording jobs, the inference worker and main-thread UI
  dispatch; key hooks enqueue actions rather than running model work.
- `windows_capture.py` owns the bounded microphone subprocess. Stop immediately
  freezes the published sample boundary and signals that process, independently
  of an in-progress preview. Joining/cleanup and final inference stay off the UI
  thread. Samples arriving after Stop are excluded.
- `windows_desktop.py` owns native input, clipboard transactions and bounded
  accessibility reads. An explicitly empty selection never triggers Ctrl+C;
  that fallback is reserved for unavailable selection information.
- `windows_features.py` owns profile storage, Windows Credential Manager and
  local GGUF rewriting. Provider request/response semantics are shared with
  upstream `cloud.py`; a Windows transport preserves endpoint validation,
  redirect rejection and bounded responses without changing macOS transport.
- `windows_ui.py` owns the Windows presentation, including its optional editor.
  Settings and credentials are not migrated to or from the macOS profile.

`windows_selection.py` owns the standalone gesture state machine;
`windows_services.py` owns reviewed reports and Windows-only update selection
and integrity checks. Packaging is still independent of optional benchmarks.

### Cloud AI and reports

**Settings > Transcription** selects OpenAI, Groq, Deepgram, or a custom
OpenAI-compatible service. **Settings > Writing** also supports Anthropic,
Google Gemini and OpenRouter for rewriting. Both default to **On this PC**.
Cloud speech receives recorded audio and dictionary/screen spelling hints;
cloud rewriting receives text and instructions. Each has a separate consent
prompt before enabling/changing the provider. Live previews remain local.

Use **Verify key and find models** to populate the model selector, or keep
`auto`. Auto asks the configured service for accessible models and uses the
upstream ranking, caching its list in memory for a day. An explicit model is
preserved. New keys are verified before saving in Windows Credential Manager;
speech and rewrite keys are stored separately, never in settings. Existing
rewrite keys are preserved. Custom rewrite URLs are full completion
endpoints; speech URLs are API base URLs. Failed cloud speech falls back to the
already-loaded local model, with a warning. Local model startup is still required
even when cloud speech is selected.

**Report a Bug** in the tray opens a form. The full payload is shown before a
second confirmation sends it to the existing Kaho reporting service. Logs are
off by default; review them before including them. Diagnostics use a whitelist,
not the full settings/profile. No retry occurs after an ambiguous submission.
**Open email draft** opens a draft containing your description; it does not send
mail or silently attach logs. Offline mode blocks network submission.

### Models and performance

The first launch downloads the multilingual Whisper `base` model (about 150 MB).
The first local rewrite or spoken edit downloads a pinned quantized
Qwen3-4B-Instruct-2507 model (about 2.5 GB). Both use the normal Hugging Face user
cache. Cache both models before using `--offline`; missing offline models cannot
be downloaded automatically. A failed or token-limited rewrite preserves the
original text; oversized local prompts do not replace the transcript.

The Windows app uses **Whisper, not the Mac app's MLX Qwen3-ASR**. Recognition
accuracy and performance are not identical. A larger Whisper model can improve
accuracy at the cost of memory and CPU time. Allow several GB of RAM for local
rewriting, in addition to the download/cache space.

The real-model synthetic run on the development PC measured roughly **1.3 seconds**
for short raw dictation and **2-11 seconds** for the rewrite/edit examples,
including the cold rewrite-model load. These are sample measurements, not
latency guarantees or benchmarks against the Mac version.

Previews begin after about 15 seconds of captured audio and refresh in chunks.
The final message is decoded in full after release, rather than committing
partial-word preview boundaries. This costs a final pass but avoids carrying
preview stitching errors into the pasted transcript.

## Privacy and storage

- Audio stays in bounded shared memory, is not saved or uploaded, and is limited
  to ten minutes per recording. A disposable process isolates microphone driver
  hangs; capture errors discard incomplete recordings.
- Settings, dictionary, history and logs live in `%LOCALAPPDATA%\Kaho`, or the
  directory passed through `--data-dir`. History is **enabled by default** and
  retains up to 1,000 transcripts in plain-text JSON. Disable it in Settings;
  use Clear history to remove existing entries. Protect the profile with normal
  Windows account/file permissions.
- Screen context and spoken instructions are not saved separately. Screen words
  may influence the resulting transcript; an edited selection becomes the
  resulting transcript. That output is subject to the history setting.
- API keys are stored in Windows Credential Manager, scoped to speech/rewrite, provider and
  endpoint origin, never in the JSON settings. Changing an endpoint requires a
  key for that endpoint. Remote rewriting sends the transcript/selected text and
  instruction, **never audio or the raw screen-context collection**.
- Remote rewriting is optional; the default is local. The Settings UI requests
  confirmation when enabling/changing a remote provider. HTTPS is required,
  except for loopback HTTP servers; redirects are rejected.
- `--offline` uses cached models and disables cloud transcription, remote rewriting,
  report submission and release checks.
  Update checks are otherwise enabled by default and contact GitHub. There is no
  automatic telemetry submission; a report leaves the machine only after its
  explicit preview and Send confirmation.
- Auto-paste requests exclusion from Windows clipboard history/cloud sync and
  restores the previous supported formats after about 1.5 seconds, unless another
  copy happened. Other clipboard readers can still observe transient content.
  Unsupported opaque native clipboard handles cause auto-paste to fail safely;
  use Copy last explicitly if you want to replace that clipboard.
- When foreground/modifier checks fail, text is copied for manual paste instead.
  This intentionally leaves the transcript on the clipboard.

## Verification

The Windows CI workflow is configured for pull requests and pushes to `main` and
`windows-support`. It runs the locked source installer and shortcut setup on
Windows with Python 3.11, 3.12, and 3.13, then checks lint, documentation labels,
entry-point startup arguments, and the Windows/shared-provider regression suites.
After the test matrix, a Python 3.12 packaging job builds and smoke-tests an
unsigned portable ZIP and retains it with its checksum as a workflow artifact.
It does not produce a signed installer or certify live microphone, RDP, or
real-app paste behavior. Hosted CI must pass before merge.

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_windows tests.test_windows_features tests.test_windows_ui tests.test_windows_speech tests.test_windows_rewrite tests.test_native_build tests.test_windows_experience tests.test_cloud -v
.\.venv\Scripts\python.exe -m ruff check . packaging\Kaho.spec packaging\Kaho-windows.spec
.\.venv\Scripts\python.exe -X utf8 tools\check_docs_sync.py
.\.venv\Scripts\python.exe kaho_windows.py --self-test "$env:TEMP\kaho-smoke.json"
```

### Dependency lock maintenance

The three `requirements-windows-py*.lock` files include all 38 runtime dependencies
and artifact hashes, including the GitHub-hosted llama-cpp wheel. Do not install
directly from the floating input manifest for release validation.

Run the matching installed interpreter for each supported minor version:

```powershell
py -3.11 packaging\lock_windows.py --check
py -3.12 packaging\lock_windows.py --check
py -3.13 packaging\lock_windows.py --check
```

Verification downloads artifacts without installing them. Replace `--check` with
`--write` to regenerate while retaining existing version constraints, then check
again. Intentional version changes require reviewed unhashed constraints passed
with `--write --constraints <file>`. A changed input manifest without a matching
lock, an invalid hash, or an incomplete dependency closure is rejected.

Isolated install/reinstall, native imports and the regression suite were verified
on Python 3.12. Hash/dependency compatibility was checked for 3.11-3.13, but native
execution on 3.11/3.13 and fresh physical machines remains a CI/acceptance gate.

Automated tests cover AltGr alias handling, named microphone selection, keyboard-hook
failure recovery, editable text/Copy and cancellation preserving the edited draft.
Combined-mode tests cover the tap/hold boundary, repeat-key debouncing, cancellation,
unavailable-state recovery, and Right Shift prompt spans with both recording gestures.
Regression coverage also checks stopping during blocked preview inference,
known-empty versus unavailable selections, and incomplete/oversized rewrites.
Unrecognized instructions and failed rewrites keep a warning in the final status
and diagnostic log, without logging the instruction or transcript.

Rendered Tk tests cover control states, tab layouts, shortcut migration, and
transcript/preview recovery, both appearances, recording-pill sizing/native flags,
audio-driven bars and macOS label synchronization.
The relaunch regression also checks that both current and legacy launch signals
restore the recording window and its controls rather than opening History.

Optional synthetic benchmark and desktop-simulation tools are a separate
contribution, not required to build or run Kaho. Automated checks do not certify
real microphone quality, global-key delivery, focus preservation, or
accessibility behavior in your applications. HTTP provider tests use a local
server with synthetic keys; no paid/live provider is contacted.

### Remaining differences and manual checks

- Source install and unsigned ZIP remain previews. MSIX build and update
  handoff are implemented, but publisher signing, an approved release channel,
  clean-machine profile migration/upgrade/uninstall and ARM64 acceptance remain
  external release gates. Autostart is not registered automatically.
- Tk/tray UI and CPU model behavior differ from macOS. Download status is textual,
  not a percentage progress bar. Update downloads show percentages. Email
  drafts contain the description only; reviewed submission can include a log.
- Foreground protection identifies the top-level window, not a field/tab within
  it. Check the destination before dictating sensitive text.
- UI Automation support varies across desktop, browser, Electron and terminal
  apps. Elevated apps and the lock screen may reject input. Do not run Kaho as
  administrator to bypass that restriction.
- Some terminals require Ctrl+Shift+V rather than Ctrl+V. Use manual paste there.
  Remote desktop needs microphone redirection.
- Before calling this production-ready, test an actual microphone, unplug/replug,
  two consecutive recordings, hotkeys/focus changes, selection editing and overlay
  non-activation in your target applications on an unlocked desktop.

### Release acceptance gates

The following checks are not replaced by mocked tests or synthetic speech.
Record the Windows/Python version, keyboard layout, application and outcome for
each run; do not record actual dictation or credentials in a shared report.

| Environment | Required acceptance |
|---|---|
| Clean Windows 10/11 x64 profile | Install with each supported Python version; launch from Start and desktop; reinstall without losing settings/history |
| Physical microphone | Two consecutive recordings, hold/tap modes, Right Shift prompt/resume, unplug/replug and recovery |
| Long dictation | Stop while a preview is decoding; verify speech after Stop is not inserted; cancel during rewriting |
| Browser, editor, Office, terminal | Exactly one insertion, multiline/Unicode text, selection replacement, known-empty selection and Copy fallback |
| RDP via Windows App | Forwarded Right Alt/Right Shift, microphone redirection/reconnect, focus changes and clipboard-protection fallback |
| Focus/privacy | Switching windows blocks insertion; held modifiers block insertion; password fields are rejected; newer clipboard contents win |
| Offline | Cached models work without network; missing models and failed/oversized rewrites preserve the transcript |
| Distribution | Build/sign a self-contained artifact, verify clean-machine installation and upgrade/uninstall, then validate its published digest |
| Cloud AI | Synthetic opt-in requests with authorized test keys; provider/model discovery, revoked keys, timeout fallback, offline blocking and cancellation |
| Standalone edit | Right Shift / alternate Right Ctrl; no selection, password/read-only fields, Shift-click/typing, release during selection lookup and focus loss |
| Reports | Only an explicitly approved synthetic report; confirm private log opt-in, offline blocking and service refusal without duplicate retries |

The Windows unit/UI and shared-provider suites run locally on Windows. The
macOS frontend and dependency lock remain unchanged; shared `cloud.py` rejects
incomplete responses on both platforms. Its POSIX/Apple-specific tests must
still run on their supported Linux/macOS CI runners. A Windows attempt cannot
validate Unix `fcntl`, permissions, paths or macOS app relaunch behavior.
