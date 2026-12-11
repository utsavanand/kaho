"""Opt-in distribution checks without opening a microphone or reading desktop data."""

import json
import multiprocessing
from pathlib import Path


def _spawn_probe(connection):
    try:
        import numpy as np

        connection.send(float(np.array([1, 2], dtype=np.float32).sum()))
    finally:
        connection.close()


def _check_spawn():
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe(duplex=False)
    process = context.Process(target=_spawn_probe, args=(child,), daemon=True)
    try:
        process.start()
        child.close()
        if not parent.poll(30) or parent.recv() != 3.0:
            raise RuntimeError("Packaged subprocess did not return its result")
        process.join(10)
        if process.is_alive() or process.exitcode != 0:
            raise RuntimeError("Packaged subprocess did not exit cleanly")
    finally:
        if process.pid is not None:
            if process.is_alive():
                process.terminate()
            process.join(5)
            if process.is_alive():
                process.kill()
                process.join(5)
        parent.close()
        child.close()


def run_self_test(report_path):
    """Write a content-free JSON report; return a process exit code."""
    report = {"ok": False, "checks": []}
    try:
        import ctranslate2
        import faster_whisper
        import llama_cpp
        import numpy as np
        import onnxruntime
        import pystray
        import sounddevice
        import tokenizers
        import uiautomation
        import win32clipboard
        import win32cred
        from PIL import Image

        from windows_features import VERSION

        report["version"] = VERSION
        # These imports must load the bundled native libraries, not a source venv.
        modules = (faster_whisper, llama_cpp, pystray, tokenizers,
                   uiautomation, win32clipboard, win32cred)
        if not all(module.__name__ for module in modules):
            raise RuntimeError("Dependency import failed")
        if np.arange(3, dtype=np.float32).sum() != 3:
            raise RuntimeError("NumPy computation failed")
        if not ctranslate2.get_supported_compute_types("cpu"):
            raise RuntimeError("CPU transcription engine unavailable")
        if "CPUExecutionProvider" not in onnxruntime.get_available_providers():
            raise RuntimeError("CPU voice activity engine unavailable")
        sounddevice.get_portaudio_version()
        Image.new("RGBA", (1, 1)).close()
        report["checks"].append("native_dependencies")

        import tkinter as tk

        root = tk.Tk()
        try:
            root.withdraw()
            root.update_idletasks()
        finally:
            root.destroy()
        report["checks"].append("tk")

        _check_spawn()
        report["checks"].append("spawn")
        report["ok"] = True
    except Exception as error:  # noqa: BLE001 - diagnostics must not include desktop data or paths
        report["error"] = type(error).__name__
    destination = Path(report_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0 if report["ok"] else 1
