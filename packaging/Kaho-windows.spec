"""Self-contained Windows x64 onedir build; never collect a user/model cache."""

import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, copy_metadata

root = Path(SPECPATH).parent
datas, binaries, hidden = [], [], []
native_speech = root / "build-release" / "speech-validation" / "native-speech"
if not (native_speech / "SHA256SUMS.json").is_file():
    raise RuntimeError("Build the native speech helpers with --runtime-only before packaging.")
# Keep the ARM64 helper as data: PyInstaller's x64 dependency scanner cannot analyze it.
datas.append((str(native_speech), "native-speech"))
native_rewrite = root / "build-release" / "rewrite-runtime" / "native-rewrite"
if not (native_rewrite / "SHA256SUMS.json").is_file():
    raise RuntimeError("Build tools/rewrite_runtime/build.py before packaging.")
datas.append((str(native_rewrite), "native-rewrite"))
for package in (
    "faster_whisper", "ctranslate2", "llama_cpp",
    "_sounddevice_data", "uiautomation", "comtypes", "pystray", "pynput",
    "tokenizers", "huggingface_hub",
):
    package_datas, package_binaries, package_hidden = collect_all(
        package,
        filter_submodules=lambda name: not any(
            part in ("test", "tests") for part in name.split(".")
        ),
        exclude_datas=["**/test/**", "**/tests/**"],
    )
    datas += package_datas
    binaries += package_binaries
    hidden += package_hidden

for distribution in ("faster-whisper", "llama-cpp-python", "huggingface-hub"):
    datas += copy_metadata(distribution)

a = Analysis(
    [str(root / "kaho_windows.py")],
    pathex=[str(root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hidden + [
        "windows_capture", "windows_desktop", "windows_features", "windows_ui", "windows_speech", "windows_rewrite",
        "cloud", "sounddevice", "tkinter", "tkinter.ttk", "tkinter.font", "tkinter.messagebox",
        "win32api", "win32con", "win32clipboard", "win32cred", "win32crypt",
        "win32gui", "win32process", "pythoncom", "pywintypes",
        "pystray._win32", "pynput.keyboard._win32", "pynput.mouse._win32",
    ],
    hookspath=[],
    runtime_hooks=[],
    excludes=["pytest", "IPython", "notebook", "matplotlib", "torch", "tensorflow"],
    noarchive=False,
)

pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="Kaho",
    icon=os.environ["KAHO_WINDOWS_ICON"],
    console=False,
    debug=False,
    strip=False,
    upx=False,
    disable_windowed_traceback=False,
    uac_admin=False,
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="Kaho")
