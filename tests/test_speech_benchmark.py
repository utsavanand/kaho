"""Offline regressions for the separate speech validation bundle."""

import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import wave
import zipfile
from pathlib import Path
from unittest import mock

from tools.speech_benchmark import build


class BuilderTests(unittest.TestCase):
    def test_hash_verification_rejects_bad_download_before_installing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.bin"
            path.write_bytes(b"old")
            spec = {"url": "https://example.invalid/model", "sha256": hashlib.sha256(b"good").hexdigest()}
            with self.assertRaises(RuntimeError), mock.patch.object(build.subprocess, "run") as run:
                build.fetch(spec, path, False)
            run.assert_not_called()
            with mock.patch.object(build.subprocess, "run") as run:
                run.side_effect = lambda *a, **k: path.with_suffix(".partial").write_bytes(b"bad")
                with self.assertRaises(RuntimeError):
                    build.fetch(spec, path, True)
            self.assertEqual(path.read_bytes(), b"old")

    def test_tool_archive_cannot_escape_destination(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(build, "WORK", Path(directory)):
            archive = Path(directory) / "downloads" / "fixture.zip"
            archive.parent.mkdir()
            with zipfile.ZipFile(archive, "w") as stream:
                stream.writestr("../../escaped.txt", "unsafe")
            lock = {"fixture": {"directory": "", "sha256": build.digest(archive)}}
            with self.assertRaises(RuntimeError):
                build.tool("fixture", lock, False)
            self.assertFalse((Path(directory) / "escaped.txt").exists())

    def test_pe_inspection_distinguishes_architectures_and_rejects_bad_header(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.exe"
            for expected in build.PE_MACHINES.values():
                header = bytearray(70)
                header[:2] = b"MZ"
                struct.pack_into("<I", header, 0x3C, 64)
                header[64:68] = b"PE\0\0"
                struct.pack_into("<H", header, 68, expected)
                path.write_bytes(header)
                self.assertEqual(build.machine(path), expected)
            path.write_bytes(b"not an executable")
            with self.assertRaises(RuntimeError):
                build.machine(path)


@unittest.skipUnless(sys.platform == "win32", "Windows PowerShell harness")
class PowerShellTests(unittest.TestCase):
    def powershell(self, body):
        helper = str(build.HERE / "Benchmark-Helpers.ps1").replace("'", "''")
        return subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             f"$ErrorActionPreference='Stop'; . '{helper}'; {body}"],
            capture_output=True, text=True, timeout=30, check=False,
            # A Python intermediary does not strip PowerShell 7's incompatible module paths.
            env={key: value for key, value in os.environ.items() if key.lower() != "psmodulepath"},
        )

    def test_native_architecture_works_in_windows_powershell(self):
        result = self.powershell("Get-NativeArchitecture")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(result.stdout.strip(), ("x64", "arm64"))

    def test_scoring_retains_negation_errors_and_handles_empty_output(self):
        result = self.powershell("""
            @(
                (Get-WordScore 'Please do not send it.' 'Please send it'),
                (Get-WordScore 'Hello, WORLD!' 'hello world'),
                (Get-WordScore 'three whole words' ''),
                (Get-WordScore '' 'hallucination')
            ) | ConvertTo-Json
        """)
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = json.loads(result.stdout)
        self.assertAlmostEqual(rows[0]["word_error_rate"], 0.4)
        self.assertEqual(rows[1]["word_error_rate"], 0)
        self.assertEqual(rows[2]["word_error_rate"], 1)
        self.assertIsNone(rows[3]["word_error_rate"])
        self.assertEqual(rows[3]["word_errors"], 1)

    def test_manifest_accepts_array_corpus_and_rejects_corruption_or_omission(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            names = [
                "Run-Benchmark.ps1", "Benchmark-Helpers.ps1", "dependencies.json", "BUILD-INFO.json",
                "ggml-base.bin", "x64/speech-benchmark.exe", "arm64/speech-benchmark.exe",
                "one.wav", "two.wav",
            ]
            for name in names:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"test")
            (root / "corpus.json").write_text(json.dumps([{"file": "one.wav"}, {"file": "two.wav"}]))
            for name in ("Run-Benchmark.ps1", "Benchmark-Helpers.ps1"):
                shutil.copy2(build.HERE / name, root / name)
            hashes = {name: build.digest(root / name) for name in names + ["corpus.json"]}
            manifest = root / "SHA256SUMS.json"
            manifest.write_text(json.dumps(hashes))
            command = "Assert-BenchmarkHashes '{}'".format(directory.replace("'", "''"))
            result = self.powershell(command)
            self.assertEqual(result.returncode, 0, result.stderr)
            script = str(root / "Run-Benchmark.ps1").replace("'", "''")
            result = self.powershell(f"& '{script}' -Architecture Both")
            self.assertNotEqual(result.returncode, 0)
            # Default output paths must bind on PS 5; reject the host or fake PE, not the parameters.
            self.assertRegex(result.stderr, "Both requires an ARM64 host|Invalid DOS header")
            (root / "one.wav").write_bytes(b"changed")
            self.assertNotEqual(self.powershell(command).returncode, 0)
            manifest.write_text("{}")
            self.assertNotEqual(self.powershell(command).returncode, 0)


@unittest.skipUnless(os.environ.get("KAHO_SPEECH_TEST_EXE"), "Opt-in compiled native harness tests")
class NativeInputTests(unittest.TestCase):
    def test_invalid_audio_is_rejected_before_model_loading(self):
        with io.BytesIO() as data:
            with wave.open(data, "wb") as audio:
                audio.setnchannels(2)
                audio.setsampwidth(2)
                audio.setframerate(16000)
                audio.writeframes(b"\0" * 640)
            stereo = data.getvalue()
        for invalid in (b"", b"RIFF", stereo, stereo[:-1]):
            with self.subTest(length=len(invalid)), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "bad.wav").write_bytes(invalid)
                (root / "corpus.json").write_text('[{"id":"invalid","file":"bad.wav"}]')
                result = subprocess.run(
                    [os.environ["KAHO_SPEECH_TEST_EXE"], "missing-model.bin",
                     str(root / "corpus.json"), str(root / "report.json"), "1", "1"],
                    capture_output=True, text=True, timeout=10, check=False,
                )
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("whisper_init", result.stderr)
                report = json.loads((root / "report.json").read_text())
                self.assertFalse(report["complete"])
                self.assertEqual(report["measurements"], [])


if __name__ == "__main__":
    unittest.main()
