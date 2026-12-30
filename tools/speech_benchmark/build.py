"""Build separate, hash-pinned Windows ARM64/x64 speech validation bundles."""

import argparse
import importlib.util
import json
import shutil
import subprocess
import sys
import sysconfig
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
WORK = ROOT / "build-release" / "speech-validation"
SPEC = importlib.util.spec_from_file_location(
    "kaho_native_build", ROOT / "packaging" / "native" / "build_native.py")
native = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(native)

CASES = {
    "short": "The meeting is on Thursday at three. Please bring the report. "
             "Do not send the draft until Friday.",
    "medium": "First, confirm that installation works on a clean computer. "
              "Then open the application and choose a microphone. "
              "After that, verify the keyboard shortcuts and try editing selected text. "
              "Please keep the original document available so we can compare the results. "
              "The design review is scheduled for Friday, not Tuesday. "
              "Do not publish the update until every critical check has passed.",
    "long": "On Thursday morning our team will review the release plan. "
            "Alex will bring the test results, and Priya will explain the remaining risks. "
            "We should not publish the update until every critical check has passed. "
            "First, confirm that installation works on a clean computer. "
            "Then open the application, choose a microphone, and record a short message. "
            "After that, verify the keyboard shortcuts and try editing selected text. "
            "Please keep the original document available so we can compare the results. "
            "The design review is scheduled for Friday, not Tuesday. "
            "I would like a concise summary of the performance measurements before that meeting. "
            "Include the computer specifications, recording duration, and time required to display the final text. "
            "Separate the initial loading time from later recordings because the first request may be slower.",
}


def make_corpus(destination):
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        corpus = []
        for name, text in CASES.items():
            path = destination / f"{name}.wav"
            voice = win32com.client.Dispatch("SAPI.SpVoice")
            voice.AllowAudioOutputFormatChangesOnNextSet = False
            stream = win32com.client.Dispatch("SAPI.SpFileStream")
            stream.Format.Type = 18
            stream.Open(str(path), 3, False)
            try:
                voice.AudioOutputStream = stream
                voice.Speak(text)
            finally:
                stream.Close()
            with wave.open(str(path), "rb") as audio:
                if (audio.getframerate(), audio.getsampwidth(), audio.getnchannels()) != (16000, 2, 1):
                    raise RuntimeError("Synthetic voice produced an unexpected audio format")
                duration = audio.getnframes() / 16000
            corpus.append({"id": name, "file": path.name, "reference": text, "audio_seconds": duration})
        (destination / "corpus.json").write_text(json.dumps(corpus, indent=2), encoding="utf-8")
    finally:
        pythoncom.CoUninitialize()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true", help="Download pinned tools, source and model")
    args = parser.parse_args()
    if sys.platform != "win32" or sysconfig.get_platform() != "win-amd64":
        raise SystemExit("Build with Windows x64 Python (native or emulated on ARM64)")
    lock = json.loads((native.HERE / "dependencies.json").read_text(encoding="utf-8"))
    lock.update(json.loads((HERE / "dependencies.json").read_text(encoding="utf-8")))
    package = WORK / "Kaho-Speech-Validation"
    if package.exists() or package.with_suffix(".zip").exists():
        raise SystemExit(f"Move the previous package aside before building: {package}")
    WORK.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(WORK).free < 3 * 1024**3:
        raise SystemExit("At least 3 GB of free build space is required")
    llvm, cmake, ninja = (native.tool(name, lock, args.fetch) for name in ("llvm", "cmake", "ninja"))
    source = native.prepare_source("whisper", lock["whisper"], args.fetch)
    revision = lock["whisper"]["revision"]
    engine_files = {}
    target_name = "speech-benchmark"
    for architecture, target in (("x64", "x86_64"), ("arm64", "aarch64")):
        output = WORK / f"build-benchmark-{architecture}"
        command = [
            str(cmake / "bin" / "cmake.exe"), "-S", str(HERE), "-B", str(output), "-G", "Ninja",
            f"-DCMAKE_MAKE_PROGRAM={ninja / 'ninja.exe'}", "-DCMAKE_BUILD_TYPE=Release",
            "-DCMAKE_SYSTEM_NAME=Windows", f"-DCMAKE_SYSTEM_PROCESSOR={target}",
            f"-DCMAKE_C_COMPILER={llvm / 'bin' / (target + '-w64-mingw32-clang.exe')}",
            f"-DCMAKE_CXX_COMPILER={llvm / 'bin' / (target + '-w64-mingw32-clang++.exe')}",
            "-DCMAKE_POLICY_VERSION_MINIMUM=3.14", f"-DWHISPER_SOURCE={source}",
            f"-DWHISPER_REVISION={revision}", f"-DBENCH_ARCH={architecture}",
        ]
        subprocess.run(command, check=True)
        subprocess.run([str(cmake / "bin" / "cmake.exe"), "--build", str(output),
                        "--target", target_name, "--parallel", "4"], check=True)
        executable = output / f"{target_name}.exe"
        if native.machine(executable) != native.PE_MACHINES[architecture]:
            raise RuntimeError(f"Wrong executable architecture for {architecture}")
        engine_files[architecture] = executable
    model = native.WORK / "downloads" / "ggml-base.bin"
    native.fetch(lock["model"], model, args.fetch)
    package.mkdir()
    for architecture, executable in engine_files.items():
        destination = package / architecture
        destination.mkdir()
        shutil.copy2(executable, destination / executable.name)
    shutil.copy2(model, package / model.name)
    for name in ("Run-Benchmark.ps1", "Benchmark-Helpers.ps1", "README.md"):
        shutil.copy2(HERE / name, package / name)
    (package / "dependencies.json").write_text(json.dumps(lock, indent=2), encoding="utf-8")
    notices = package / "licenses"
    native.copy_notices(notices, source, "whisper", llvm, lock, args.fetch)
    (notices / "MODEL-SOURCE.txt").write_text(
        "OpenAI Whisper base weights (MIT), converted by the whisper.cpp project.\n"
        "https://github.com/openai/whisper/blob/main/LICENSE\n" + lock["model"]["url"] + "\n",
        encoding="utf-8")
    make_corpus(package)
    metadata = {
        "purpose": "Speech-only validation; not a production app or drop-in backend",
        "whisper_revision": revision,
        "harness_sha256": {name: native.digest(HERE / name) for name in
                           ("main.cpp", "CMakeLists.txt", "build.py", "dependencies.json",
                            "Run-Benchmark.ps1", "Benchmark-Helpers.ps1")},
        "shared_builder_sha256": native.digest(native.HERE / "build_native.py"),
        "architectures": native.PE_MACHINES,
        "cpu_baseline": "Portable x64 SSE2 / ARM64 NEON; no GPU or host-specific ISA tuning",
        "precision": "GGML F16 base without VAD; app uses VAD and architecture-specific engines",
        "signing": "Unsigned test harness; do not bypass OS or company security policy",
    }
    (package / "BUILD-INFO.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    hashes = {str(path.relative_to(package)).replace("\\", "/"): native.digest(path)
              for path in sorted(package.rglob("*")) if path.is_file() and path.name != "SHA256SUMS.json"}
    (package / "SHA256SUMS.json").write_text(json.dumps(hashes, indent=2), encoding="utf-8")
    archive = Path(shutil.make_archive(str(package), "zip", package))
    archive.with_suffix(".zip.sha256").write_text(f"{native.digest(archive)}  {archive.name}\n", encoding="ascii")
    print(f"Built unsigned validation bundle: {archive}")
    print("ARM64 execution must be verified on native Windows ARM64; cross-compilation is not acceptance.")


if __name__ == "__main__":
    main()
