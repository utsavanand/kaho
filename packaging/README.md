# Packaging

## Windows x64 portable preview

`release-windows.ps1` builds a **standalone one-directory** Windows package:

```powershell
.\packaging\release-windows.ps1
# Optional existing current-user signing certificate and Windows SDK tool:
.\packaging\release-windows.ps1 -Sign -CertificateThumbprint <thumbprint> -SignTool 'C:\path\signtool.exe'
```

Requires base x64 CPython 3.12 with Tcl/Tk (`py -3.12`, or `-Python` with its
full path), not the active `.venv`. Each invocation creates a new isolated
build venv, installs the runtime lock plus `requirements-windows-build.lock`
with required hashes and binary wheels only, and uses `Kaho-windows.spec`.
It does not copy the repository, user profile, credentials or model cache.
The tiny upstream VAD ONNX asset is required runtime data; downloaded speech
and rewrite weights are not bundled. Existing macOS packaging is unchanged.
The release script also builds hash-pinned x64/ARM64 whisper.cpp helpers under
`build-release\speech-validation\native-speech`, and includes them with their
licenses. The launcher remains x64; Automatic speech selection detects the
native Windows host and uses ARM64 inference on Snapdragon PCs. No benchmark
or synthetic recordings enter the application package.
The release also bundles pinned native ARM64/x64 llama.cpp rewrite helpers and
licenses under `_internal\native-rewrite`. Local rewrite selection is automatic:
ARM64 uses the native worker; Intel/AMD keeps the optimized x64 Python wheel.
Rewrite weights are shared with the previous build. Standalone rewrite
benchmarks under `tools\rewrite_runtime` are not bundled.

Outputs are in `build-release\windows`: the clearly named `*-unsigned.zip`
(or `*-signed-launcher.zip`), archive SHA256 sidecar, unpacked package with a
per-file SHA256 manifest, and two local smoke reports. Signing is opt-in and
fails closed if the existing certificate/tool is unavailable or verification
fails. Only `Kaho.exe` receives the publisher signature; dependencies retain
their upstream signatures, if any. Nothing is uploaded or installed.

The script checks frozen imports/native loads, hidden Tk and process spawning
without microphone/clipboard/profile access, then repeats the smoke test after
extracting the ZIP into a different path containing spaces and verifies every
extracted file hash. Successful builds remove their venv and intermediates;
failed builds retain diagnostics under ignored `build-windows` and remove
partial release outputs. Move prior release outputs aside before rebuilding.

See [`WINDOWS-PORTABLE.txt`](WINDOWS-PORTABLE.txt) for extraction, optional
per-user Start shortcut and removal instructions. The build never invokes the
shortcut helper. This is a CPU preview, not clean-PC/hardware certification;
unsigned builds may be blocked by SmartScreen or organizational policy.

Two ways to get Kaho, for two different audiences.

## `install.sh` — build from source

Builds a venv into `~/Library/Application Support/Kaho` and points a thin
`/Applications/Kaho.app` launcher at it. Requires Homebrew and Python 3.13.

This bundle is **not distributable**: the venv's `python3.13` is a symlink into
Homebrew, so a copy handed to someone else is a dead link on a machine without
Homebrew Python 3.13.

## `release.sh` — signed, notarized DMG

Embeds the interpreter and every dependency via PyInstaller, signs with a
Developer ID, notarizes with Apple, and staples the ticket. The result opens on
a stock Mac with no Gatekeeper warning and no terminal.

```sh
./packaging/release.sh 1.7.3                # notarized zip, then the DMG around the stapled app
./packaging/release.sh 1.7.3 --publish      # ...then the GitHub release
./packaging/release.sh 1.7.3 --zip          # the notarized zip only
./packaging/release.sh 1.7.3 --build-only   # unsigned bundle + checks, no notarization
```

The app is always notarized as a zip first: Apple held and dropped every
DMG submitted in October 2026 while the same app as a zip cleared in
minutes. The DMG (the default, also `--dmg`) is built around the stapled
app, then signed, notarized, stapled (retried, since stapling has failed on
a dropped connection) and checked with `spctl`.

`--publish` checks before building that `gh` is logged in, the tree is
clean, `HEAD` is on GitHub, the tag is unused and the CHANGELOG has a
section for the version. After the build it runs `gh release create` for
the DMG and the zip at that commit, with the CHANGELOG section as notes.
The uploads are verified against the digest GitHub reports, not by
downloading them, which would count in the stats. Finally it prints the
Homebrew cask edit (version and DMG sha256) and the site's
`src/kaho-release.js` version, for you to push by hand.

### Requires python.org Python 3.13, not Homebrew's

The interpreter is bundled, so it decides the oldest macOS the app runs on.
Homebrew builds Python for the Mac it was installed on; 2.2.0 was built on
macOS 15 with Homebrew's Python and an mlx wheel for 15, and on a macOS 14
MacBook Air it died at launch before showing anything — while `Info.plist`
still promised 14. Install the universal2 package from
<https://www.python.org/downloads/macos/> (it targets macOS 11); `release.sh`
uses `/Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13` and
refuses to fall back.

Each release builds a fresh `build-venv/` from that interpreter, installing
wheels downloaded for the `LSMinimumSystemVersion` in `Kaho.spec` (hashes in
`requirements.lock` cover those wheels). Before signing, every binary's
minimum macOS is checked against that same value, and the build stops if any
is newer.

### One-time setup

1. **Certificate.** A CSR and private key are already generated at
   `~/Desktop/kaho-signing/`. Go to developer.apple.com → Certificates → **+**
   → *Developer ID Application*, upload
   `DeveloperID.certSigningRequest` when asked, download the `.cer`, then:

   ```sh
   ./packaging/setup-signing.sh ~/Downloads/developerID_application.cer
   ```

   That imports the certificate alongside the private key that made the CSR —
   the pairing that silently fails if you download a certificate onto a machine
   that never made the request.

2. **App-specific password** — appleid.apple.com → Sign-In and Security →
   App-Specific Passwords. Apple rejects your normal password here.

3. **Store the credentials** (once per machine):
   ```sh
   xcrun notarytool store-credentials kaho-notary \
     --apple-id "you@example.com" --team-id "TEAMID" --password "xxxx-xxxx-xxxx-xxxx"
   ```
   Team ID is at developer.apple.com → Membership.

### Size

The bundle is about 360 MB (measured for 2.2.0; 478 MB for 1.7.x, before
mlx-whisper and the torch it declared were dropped). The speech and rewrite
models are **not** bundled; they download on first use and cache in `~/.cache/huggingface`,
which keeps the DMG under GitHub's 2 GB release limit.

### Verifying before you publish

```sh
spctl -a -t open --context context:primary-signature -v build-release/Kaho-<version>.dmg
```
Should print `accepted` and `source=Notarized Developer ID`. The honest test is
a machine that has never seen the app — a fresh user account works.
