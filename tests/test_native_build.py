"""Offline checks for the production native-worker build boundary."""

import hashlib
import importlib.util
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    "kaho_native_build", Path(__file__).resolve().parents[1] / "packaging" / "native" / "build_native.py")
build = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build)


class BuilderTests(unittest.TestCase):
    def test_hash_verification_rejects_bad_download_before_installing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dependency.zip"
            path.write_bytes(b"old")
            spec = {"url": "https://example.invalid/dependency", "sha256": hashlib.sha256(b"good").hexdigest()}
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


if __name__ == "__main__":
    unittest.main()
