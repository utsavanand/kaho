"""Architecture selection and pipe-only speech engine regressions."""

import ctypes
import hashlib
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if sys.platform != "win32":
    raise unittest.SkipTest("Windows speech runtime dependencies")

import numpy as np

import windows_speech as speech
from windows_features import Settings, Store


class SelectionTests(unittest.TestCase):
    def test_settings_and_routing_import_without_runtime_dependencies(self):
        code = """
import builtins
original_import = builtins.__import__
def without_runtime(name, *args, **kwargs):
    if name.split(".")[0] in ("tqdm", "huggingface_hub", "llama_cpp", "faster_whisper"):
        raise ModuleNotFoundError(name)
    return original_import(name, *args, **kwargs)
builtins.__import__ = without_runtime
import windows_features, windows_rewrite, windows_speech
"""
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1],
            capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_native_host_detection_ignores_emulated_process_architecture(self):
        for machine, expected in ((0xAA64, "arm64"), (0x8664, "x64")):
            kernel = mock.Mock()

            def query(process, guest, native, machine=machine):
                guest._obj.value = 0x8664
                native._obj.value = machine
                return 1

            kernel.IsWow64Process2.side_effect = query
            with (self.subTest(machine=machine), mock.patch.object(sys, "platform", "win32"),
                  mock.patch.object(ctypes, "WinDLL", return_value=kernel, create=True),
                  mock.patch.dict(os.environ, {"PROCESSOR_ARCHITECTURE": "AMD64"})):
                self.assertEqual(speech.native_architecture(), expected)
                self.assertEqual(speech.selected_engine(Settings()),
                                 "whispercpp" if expected == "arm64" else "ctranslate2")

    def test_explicit_override_and_custom_models_survive_auto_selection(self):
        for arch in ("arm64", "x64"):
            for engine in ("ctranslate2", "whispercpp"):
                self.assertEqual(speech.selected_engine(Settings(speech_engine=engine), arch), engine)
            self.assertEqual(speech.selected_engine(Settings(model=r"C:\models\custom"), arch), "ctranslate2")

    def test_old_profiles_gain_auto_without_overwriting_language_or_rewrite(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            (store.directory / "settings.json").write_text('{"language":"hi","rewrite":"clean"}')
            settings = store.load()
            self.assertEqual((settings.speech_engine, settings.language, settings.rewrite),
                             ("auto", "hi", "clean"))
            settings.speech_engine = "ctranslate2"
            store.save(settings)
            self.assertEqual(store.load().speech_engine, "ctranslate2")
            with self.assertRaises(ValueError):
                Settings(speech_engine="invalid").validate()

    def test_x64_retains_existing_precision_threads_and_offline_mode(self):
        whisper = mock.Mock()
        with (mock.patch.object(speech, "native_architecture", return_value="x64"),
              mock.patch.dict(sys.modules, {"faster_whisper": whisper}),
              mock.patch.object(speech, "resolve_ctranslate_model", return_value="base"),
              mock.patch.object(speech.os, "cpu_count", return_value=12)):
            model, label = speech.load_model(Settings(offline=True))
        whisper.WhisperModel.assert_called_once_with(
            "base", device="cpu", compute_type="int8", cpu_threads=8, local_files_only=True)
        self.assertIs(model, whisper.WhisperModel.return_value)
        self.assertEqual(label, "CTranslate2")

    def test_arm_uses_native_and_does_not_silently_fallback_after_failure(self):
        with (mock.patch.object(speech, "native_architecture", return_value="arm64"),
              mock.patch.object(speech, "NativeModel", side_effect=RuntimeError("missing helper")),
              mock.patch.dict(sys.modules, {"faster_whisper": mock.Mock()}) as modules):
            with self.assertRaisesRegex(RuntimeError, "missing helper"):
                speech.load_model(Settings())
            modules["faster_whisper"].WhisperModel.assert_not_called()

    def test_missing_or_tampered_executable_is_rejected(self):
        with (tempfile.TemporaryDirectory() as directory,
              mock.patch.object(speech, "runtime_directory", return_value=Path(directory)),
              mock.patch.object(speech, "native_architecture", return_value="arm64")):
            root = Path(directory)
            with self.assertRaisesRegex(RuntimeError, "Reinstall"):
                speech.native_executable()
            exe = root / "arm64" / "kaho-speech-helper.exe"
            exe.parent.mkdir()
            exe.write_bytes(b"fixture")
            (root / "SHA256SUMS.json").write_text(json.dumps({
                "arm64/kaho-speech-helper.exe": hashlib.sha256(b"fixture").hexdigest()}))
            self.assertEqual(speech.native_executable(), exe)
            exe.write_bytes(b"modified")
            with self.assertRaisesRegex(RuntimeError, "damaged"):
                speech.native_executable()


class StartupTests(unittest.TestCase):
    def test_xet_progress_works_without_stdout_or_stderr(self):
        from huggingface_hub.utils._xet_progress_reporting import (
            XetDownloadProgressReporter,
        )

        with (mock.patch.object(sys, "stdout", None), mock.patch.object(sys, "stderr", None),
              XetDownloadProgressReporter(reconstruction_desc="Synthetic download", total=1024,
                                          log_level=20, tqdm_class=speech.quiet_download_progress()) as progress):
            progress.update_progress(SimpleNamespace(
                total_bytes_completed=1024, total_transfer_bytes_completed=1024,
                total_bytes_completion_rate=1024, total_transfer_bytes_completion_rate=1024,
                total_bytes=1024))
            self.assertTrue(progress.reconstruction_bar.disable)
            self.assertTrue(progress.transfer_bar.disable)

    def test_download_errors_report_safe_actionable_categories(self):
        import errno
        import ssl

        forbidden = RuntimeError("secret URL and token")
        forbidden.response = SimpleNamespace(status_code=403)
        errors = (
            (OSError(errno.ENOSPC, "private path"), "DiskFull"),
            (PermissionError("private path"), "CachePermission"),
            (ssl.SSLCertVerificationError("private host"), "Certificate"),
            (forbidden, "HTTP 403"),
            (AttributeError("private details"), "AttributeError"),
        )
        for error, category in errors:
            with self.subTest(category=category):
                message = speech.download_failure_message(error)
                self.assertIn(f"[{category}]", message)
                self.assertNotIn(str(error), message)
        wrapped = RuntimeError("outer")
        wrapped.__cause__ = errors[2][0]
        self.assertIn("[Certificate]", speech.download_failure_message(wrapped))

    def test_rewrite_model_download_also_uses_windowless_progress(self):
        from windows_features import Rewriter

        rewriter = Rewriter(lambda _message: None)
        with (mock.patch("huggingface_hub.hf_hub_download", return_value="model.gguf") as download,
              mock.patch.dict(sys.modules, {"llama_cpp": mock.Mock()})):
            rewriter.load()
        self.assertIs(download.call_args.kwargs["tqdm_class"], speech.quiet_download_progress())

    def test_cache_hit_does_not_attempt_network(self):
        fetch, progress = mock.Mock(return_value="cached"), mock.Mock()
        self.assertEqual(speech.cached_or_download(fetch, False, progress), "cached")
        fetch.assert_called_once_with(local_files_only=True)
        self.assertIn("Cached", progress.call_args.args[0])

    def test_download_and_offline_errors_have_actionable_progress(self):
        from huggingface_hub.errors import LocalEntryNotFoundError

        for offline in (False, True):
            fetch = mock.Mock(side_effect=[LocalEntryNotFoundError("missing"), "downloaded"])
            progress = mock.Mock()
            if offline:
                with self.assertRaisesRegex(RuntimeError, "not cached"):
                    speech.cached_or_download(fetch, offline, progress)
                self.assertEqual(fetch.call_count, 1)
            else:
                self.assertEqual(speech.cached_or_download(fetch, offline, progress), "downloaded")
                self.assertEqual(fetch.call_args_list,
                                 [mock.call(local_files_only=True), mock.call(local_files_only=False)])
                self.assertIn("Downloading", progress.call_args.args[0])

    def test_failed_download_does_not_expose_url_or_claim_success(self):
        from huggingface_hub.errors import LocalEntryNotFoundError

        fetch = mock.Mock(side_effect=[LocalEntryNotFoundError("missing"), OSError("private path")])
        with self.assertRaisesRegex(RuntimeError, "download failed") as error:
            speech.cached_or_download(fetch, False, mock.Mock())
        self.assertNotIn("private path", str(error.exception))

    def test_ctranslate_resolves_cache_before_loading_and_reports_order(self):
        events = []
        whisper = mock.Mock()
        whisper.WhisperModel.side_effect = lambda *args, **kwargs: events.append("constructed") or mock.Mock()
        with (mock.patch.object(speech, "native_architecture", return_value="x64"),
              mock.patch.dict(sys.modules, {"faster_whisper": whisper}),
              mock.patch.object(speech, "resolve_ctranslate_model", return_value="cached-folder")):
            speech.load_model(Settings(), events.append)
        self.assertIn("Loading speech model into memory", events[-2])
        self.assertEqual(events[-1], "constructed")
        self.assertEqual(whisper.WhisperModel.call_args.args, ("cached-folder",))

    def test_local_model_does_not_download(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch("faster_whisper.utils.download_model") as fetch:
            self.assertEqual(speech.resolve_ctranslate_model(Settings(model=directory), mock.Mock()), directory)
            fetch.assert_not_called()


class ProtocolTests(unittest.TestCase):
    def test_initialization_uses_pinned_offline_model_and_reaps_failed_start(self):
        process = mock.Mock()
        with (mock.patch("huggingface_hub.hf_hub_download", return_value="model.bin") as download,
              mock.patch.object(speech, "native_executable", return_value=Path("helper.exe")),
              mock.patch.object(speech.subprocess, "Popen", return_value=process),
              mock.patch.object(speech.NativeModel, "_exchange", return_value={"error": "failed"}),
              mock.patch.object(speech.NativeModel, "close") as close,
              self.assertRaisesRegex(RuntimeError, "initialization")):
            speech.NativeModel(Settings(offline=True))
        download.assert_called_once_with(speech.MODEL_REPOSITORY, "ggml-base.bin",
                                         revision=speech.MODEL_REVISION, local_files_only=True,
                                         tqdm_class=speech.quiet_download_progress())
        close.assert_called_once()

    def test_silence_skips_native_inference_and_vad_preserves_speech_samples(self):
        model = speech.NativeModel.__new__(speech.NativeModel)
        model.lock = threading.Lock()
        model.process = mock.Mock()
        model.process.poll.return_value = None
        audio = np.ones(16000, dtype=np.float32) * 0.2
        args = {"language": "hi", "initial_prompt": "Kaho", "vad_filter": True,
                "beam_size": 5, "condition_on_previous_text": False}
        with (mock.patch("faster_whisper.vad.get_speech_timestamps", return_value=[]),
              mock.patch.object(model, "_exchange") as exchange):
            self.assertEqual(model.transcribe(audio, **args), ([], None))
            exchange.assert_not_called()
        with (mock.patch("faster_whisper.vad.get_speech_timestamps",
                         return_value=[{"start": 512, "end": 1536}]),
              mock.patch.object(model, "_exchange", return_value={"text": "Namaste"}) as exchange):
            segments, _ = model.transcribe(audio, **args)
        self.assertEqual(segments[0].text, "Namaste")
        payload = exchange.call_args.args[0]
        length = struct.unpack("<I", payload[:4])[0]
        header = json.loads(payload[4:4 + length])
        self.assertEqual(header, {"samples": 1024, "language": "hi", "prompt": "Kaho",
                                  "beam": 5, "context": False})
        np.testing.assert_array_equal(np.frombuffer(payload[4 + length:], dtype="<f4"), audio[512:1536])

    def test_timeout_and_broken_response_close_the_worker(self):
        for response in (b"", b"not json\n", b'{"text":"unfinished"}'):
            model = speech.NativeModel.__new__(speech.NativeModel)
            model.process = SimpleNamespace(stdin=io.BytesIO(), stdout=io.BytesIO(response), poll=lambda: 0)
            with mock.patch.object(model, "close") as close, self.assertRaises(RuntimeError):
                model._exchange(b"request", 1)
            close.assert_called_once()
        model = speech.NativeModel.__new__(speech.NativeModel)
        released = threading.Event()
        reader = mock.Mock()

        def blocked_read(_):
            released.wait(5)
            return b""

        reader.readline.side_effect = blocked_read
        model.process = SimpleNamespace(stdin=io.BytesIO(), stdout=reader, poll=lambda: 0)
        with (mock.patch.object(model, "close", side_effect=released.set) as close,
              self.assertRaisesRegex(RuntimeError, "timed out")):
            model._exchange(None, 0.01)
        close.assert_called_once()


@unittest.skipUnless(os.environ.get("KAHO_NATIVE_MODEL"), "Opt-in real native speech acceptance")
class NativeAcceptanceTests(unittest.TestCase):
    def test_worker_exits_when_parent_dies_even_during_a_partial_request(self):
        script = r"""
import os, subprocess, sys
p = subprocess.Popen([sys.argv[1], sys.argv[2], '2', str(os.getpid())],
                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
assert b'ready' in p.stdout.readline()
p.stdin.write(b'\\x10\\x00')
p.stdin.flush()
print(p.pid, flush=True)
sys.stdin.readline()
os._exit(0)
"""
        parent = subprocess.Popen(
            [sys.executable, "-c", script, str(speech.native_executable()), os.environ["KAHO_NATIVE_MODEL"]],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_ulong)
        kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
        handle = None
        try:
            pid = int(parent.stdout.readline())
            handle = kernel.OpenProcess(0x100000, False, pid)
            self.assertTrue(handle)
            parent.communicate(b"\n", timeout=10)
            self.assertEqual(kernel.WaitForSingleObject(handle, 10000), 0)
        finally:
            if parent.poll() is None:
                parent.kill()
            parent.communicate(timeout=10)
            if handle:
                kernel.CloseHandle(handle)

    def test_persistent_worker_transcribes_synthetic_speech_and_silence_then_exits(self):
        import pythoncom
        import win32com.client

        model_path = Path(os.environ["KAHO_NATIVE_MODEL"])
        with (tempfile.TemporaryDirectory(prefix="kaho speech \u00e9 ") as directory,
              mock.patch("huggingface_hub.hf_hub_download") as download):
            corpus = Path(directory) / "synthetic.wav"
            pythoncom.CoInitialize()
            try:
                voice = win32com.client.Dispatch("SAPI.SpVoice")
                voice.AllowAudioOutputFormatChangesOnNextSet = False
                stream = win32com.client.Dispatch("SAPI.SpFileStream")
                stream.Format.Type = 18
                stream.Open(str(corpus), 3, False)
                try:
                    voice.AudioOutputStream = stream
                    voice.Speak("The meeting is on Thursday at three. Please bring the report. "
                                "Do not send the draft until Friday.")
                finally:
                    stream.Close()
            finally:
                pythoncom.CoUninitialize()
            with wave.open(str(corpus), "rb") as stream:
                self.assertEqual((stream.getframerate(), stream.getsampwidth(), stream.getnchannels()),
                                 (16000, 2, 1))
                audio = np.frombuffer(stream.readframes(stream.getnframes()), dtype="<i2").astype(np.float32) / 32768
            # Exercise Unicode and spaces in the native model path, without duplicating model weights.
            copy = Path(directory) / "speech model.bin"
            os.link(model_path, copy)
            download.return_value = str(copy)
            model = speech.NativeModel(Settings(speech_engine="whispercpp", offline=True))
            self.addCleanup(model.close)
            process = model.process
            kwargs = {"language": "en", "initial_prompt": "Thursday, Friday", "vad_filter": True,
                      "beam_size": 5, "condition_on_previous_text": False}
            for _ in range(2):
                segments, _ = model.transcribe(audio, **kwargs)
                text = segments[0].text.lower()
                self.assertIn("thursday", text)
                self.assertIn("not send", text)
                self.assertIn("friday", text)
                self.assertIsNone(process.poll())
            self.assertEqual(model.transcribe(np.zeros(16000, dtype=np.float32), **kwargs), ([], None))
            # Reject malformed framing without disclosing data or leaving a running process.
            with self.assertRaises(RuntimeError):
                model.transcribe(np.full(100, np.nan), **kwargs)
            model.close()
            self.assertIsNotNone(process.poll())

    def test_helper_rejects_oversized_request(self):
        process = subprocess.Popen(
            [str(speech.native_executable()), os.environ["KAHO_NATIVE_MODEL"], "2", str(os.getpid())],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            self.assertTrue(json.loads(process.stdout.readline())["ready"])
            output, _ = process.communicate(struct.pack("<I", 65537), timeout=10)
            self.assertEqual(json.loads(output), {"error": "Native speech failed"})
            self.assertEqual(process.returncode, 1)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
