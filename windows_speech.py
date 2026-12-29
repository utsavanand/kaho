"""Architecture-aware local speech engines; audio crosses anonymous pipes only."""

import ctypes
import functools
import hashlib
import json
import os
import queue
import struct
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

SPEECH_ENGINES = ("auto", "ctranslate2", "whispercpp")
MODEL_REPOSITORY = "ggerganov/whisper.cpp"
MODEL_REVISION = "5359861c739e955e79d9a303bcbc70fb988958b1"
NATIVE_MODELS = frozenset(("tiny", "tiny.en", "base", "base.en", "small", "small.en",
                           "medium", "medium.en", "large-v1", "large-v2", "large-v3"))
MAX_SAMPLES = 16000 * 600
MAX_RESPONSE = 1024 * 1024


@functools.cache
def quiet_download_progress():
    # Keep pure settings/routing imports usable by the dependency-light upstream tests.
    from tqdm.auto import tqdm

    class QuietDownloadProgress(tqdm):
        """Downloads use Kaho's UI, not a terminal (pythonw/PyInstaller has no stderr)."""

        def __init__(self, *args, **kwargs):
            kwargs["disable"] = True
            super().__init__(*args, **kwargs)

    return QuietDownloadProgress


def download_failure_message(error):
    import errno
    import ssl

    chain = []
    current = error
    while current is not None and len(chain) < 8 and current not in chain:
        chain.append(current)
        current = current.__cause__ or current.__context__
    code = type(error).__name__
    advice = "Check internet access to Hugging Face and free disk space, then restart Kaho."
    for item in chain:
        status = getattr(getattr(item, "response", None), "status_code", None)
        if isinstance(item, OSError) and item.errno == errno.ENOSPC:
            code, advice = "DiskFull", "Free space on the model-cache drive, then restart Kaho."
            break
        if isinstance(item, PermissionError):
            code, advice = "CachePermission", "The model cache is not writable. Check folder access, then restart."
            break
        if isinstance(item, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(item):
            code, advice = "Certificate", ("The download's TLS certificate could not be verified. "
                                         "Ask your IT team to check certificate/proxy trust; do not disable TLS checks.")
            break
        if isinstance(status, int):
            code = f"HTTP {status}"
            advice = ("The model host denied access. Check your network/proxy policy with IT." if status in (401, 403)
                      else "The configured model or revision was not found. Check the model setting." if status == 404
                      else "The model host is temporarily unavailable or rate-limiting requests. Try again later.")
            break
    return f"Speech model download failed [{code}]. {advice}"


def native_architecture():
    # platform.machine()/PROCESSOR_ARCHITECTURE can report AMD64 under ARM emulation.
    if sys.platform != "win32":
        return "x64"
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    query = kernel.IsWow64Process2
    query.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ushort), ctypes.POINTER(ctypes.c_ushort))
    query.restype = ctypes.c_int
    process, native = ctypes.c_ushort(), ctypes.c_ushort()
    if not query(ctypes.c_void_p(-1), ctypes.byref(process), ctypes.byref(native)):
        raise OSError("Cannot determine the Windows host architecture.")
    if native.value not in (0x8664, 0xAA64):
        raise RuntimeError("Kaho requires Windows x64 or ARM64.")
    return "arm64" if native.value == 0xAA64 else "x64"


def selected_engine(settings, architecture=None):
    if settings.speech_engine != "auto":
        return settings.speech_engine
    return "whispercpp" if ((architecture or native_architecture()) == "arm64"
                            and settings.model in NATIVE_MODELS) else "ctranslate2"


def runtime_directory():
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "native-speech"
    return Path(__file__).resolve().parent / "build-release" / "speech-validation" / "native-speech"


def native_executable():
    root = runtime_directory()
    architecture = native_architecture()
    name = f"{architecture}/kaho-speech-helper.exe"
    try:
        manifest = json.loads((root / "SHA256SUMS.json").read_text(encoding="utf-8"))
        path = root / name
        with path.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != manifest[name]:
            raise ValueError("Hash mismatch")
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError("Native speech files are missing or damaged. Reinstall Kaho or select "
                           "CTranslate2 in Settings > Advanced and restart.") from error
    return path


def cached_or_download(fetch, offline, progress):
    from huggingface_hub.errors import LocalEntryNotFoundError

    progress("Checking for a cached speech model...")
    try:
        path = fetch(local_files_only=True)
    except LocalEntryNotFoundError as error:
        if offline:
            raise RuntimeError("Speech model is not cached. Turn off Stay completely offline in "
                               "Settings to download it, then restart.") from error
        progress("Downloading speech model from Hugging Face. First setup can take several minutes; "
                 "downloaded files are cached for future launches.")
        try:
            path = fetch(local_files_only=False)
        except Exception as error:
            raise RuntimeError(download_failure_message(error)) from error
    else:
        progress("Cached speech model found. No model download needed.")
    return path


def resolve_ctranslate_model(settings, progress):
    from faster_whisper.utils import download_model

    if Path(settings.model).is_dir():
        progress("Using your local speech model.")
        return settings.model
    return cached_or_download(lambda **kwargs: download_model(settings.model, **kwargs),
                              settings.offline, progress)


def load_model(settings, progress=None):
    progress = progress or (lambda _message: None)
    progress("Detecting this PC and selecting its speech engine...")
    engine = selected_engine(settings)
    if engine == "whispercpp":
        return NativeModel(settings, progress), "Native whisper.cpp"
    progress("Starting CTranslate2 speech engine...")
    from faster_whisper import WhisperModel

    model_path = resolve_ctranslate_model(settings, progress)
    progress("Loading speech model into memory (CTranslate2). Recording will be enabled when ready.")
    return WhisperModel(
        model_path, device="cpu", compute_type="int8",
        cpu_threads=max(1, min(8, os.cpu_count() or 1)), local_files_only=settings.offline,
    ), "CTranslate2"


class NativeModel:
    def __init__(self, settings, progress=None):
        from huggingface_hub import hf_hub_download

        progress = progress or (lambda _message: None)
        if settings.model not in NATIVE_MODELS:
            raise RuntimeError("Native speech requires a standard tiny/base/small/medium/large-v1/v2/v3 "
                               "Whisper model. Select CTranslate2 for custom models and restart.")
        progress("Verifying native speech engine files...")
        executable = native_executable()
        model = cached_or_download(
            lambda **kwargs: hf_hub_download(MODEL_REPOSITORY, f"ggml-{settings.model}.bin",
                                            revision=MODEL_REVISION, tqdm_class=quiet_download_progress(), **kwargs),
            settings.offline, progress)
        progress("Loading speech model into memory (native whisper.cpp). "
                 "Recording will be enabled when ready.")
        self.process = subprocess.Popen(
            [str(executable), str(model), str(max(1, min(8, os.cpu_count() or 1))), str(os.getpid())],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.lock = threading.Lock()
        try:
            ready = self._exchange(None, 120)
            if ready != {"ready": True, "protocol": 1}:
                raise RuntimeError("Native speech initialization failed. Check the model or select CTranslate2.")
        except Exception:
            self.close()
            raise

    def _exchange(self, payload, timeout):
        result = queue.Queue(maxsize=1)

        def exchange():
            try:
                if payload is not None:
                    self.process.stdin.write(payload)
                    self.process.stdin.flush()
                line = self.process.stdout.readline(MAX_RESPONSE + 1)
                if not line.endswith(b"\n") or len(line) > MAX_RESPONSE:
                    raise ValueError("Invalid response")
                result.put((True, json.loads(line)))
            except (OSError, ValueError) as error:
                result.put((False, error))

        thread = threading.Thread(target=exchange, name="Kaho native speech pipe", daemon=True)
        thread.start()
        try:
            ok, value = result.get(timeout=timeout)
            if not ok:
                raise RuntimeError("Native speech stopped unexpectedly. Restart Kaho or select CTranslate2.")
            return value
        except queue.Empty as error:
            self.close()
            raise RuntimeError("Native speech timed out. Restart Kaho or select CTranslate2.") from error
        except RuntimeError:
            self.close()
            raise
        finally:
            if self.process.poll() is not None:
                thread.join(5)

    def transcribe(self, audio, *, language, initial_prompt, vad_filter, beam_size,
                   condition_on_previous_text):
        import numpy as np
        from faster_whisper.vad import collect_chunks, get_speech_timestamps

        audio = np.asarray(audio, dtype="<f4")
        if audio.ndim != 1 or not 0 < len(audio) <= MAX_SAMPLES or not np.isfinite(audio).all():
            raise RuntimeError("Invalid speech audio.")
        # Retain the existing Silero VAD and silence behavior for both speech engines.
        if vad_filter:
            chunks = get_speech_timestamps(audio)
            if not chunks:
                return [], None
            audio = np.concatenate(collect_chunks(audio, chunks)[0])
        header = json.dumps({"samples": len(audio), "language": language or "auto",
                             "prompt": initial_prompt or "", "beam": beam_size,
                             "context": condition_on_previous_text}).encode("utf-8")
        if len(header) > 65536:
            raise RuntimeError("Speech vocabulary is too large.")
        with self.lock:
            if self.process.poll() is not None:
                raise RuntimeError("Native speech is not running. Restart Kaho.")
            value = self._exchange(struct.pack("<I", len(header)) + header + audio.tobytes(), 600)
        if not isinstance(value, dict) or not isinstance(value.get("text"), str):
            self.close()
            raise RuntimeError("Native speech failed. Restart Kaho or select CTranslate2.")  # noqa: TRY004
        return [SimpleNamespace(text=value["text"])], None

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=10)
        self.process.stdin.close()
        self.process.stdout.close()
