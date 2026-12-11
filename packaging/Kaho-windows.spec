"""Self-contained Windows x64 onedir build; never collect a user/model cache."""

import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, copy_metadata

root = Path(SPECPATH).parent
datas, binaries, hidden = [], [], []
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
        "windows_capture", "windows_desktop", "windows_features", "windows_ui",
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
