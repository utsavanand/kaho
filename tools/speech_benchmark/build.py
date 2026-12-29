"""Build separate, hash-pinned Windows ARM64/x64 speech validation bundles."""

import argparse
import hashlib
import json
import shutil
import struct
import subprocess
import sys
import sysconfig
import wave
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
WORK = ROOT / "build-release" / "speech-validation"
PE_MACHINES = {"x64": 0x8664, "arm64": 0xAA64}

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


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fetch(spec, destination, allow_download):
    if destination.exists() and digest(destination) == spec["sha256"]:
        return
    if not allow_download:
        raise RuntimeError(f"Missing verified dependency {destination.name}; use --fetch to download")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".partial")
    subprocess.run(["curl.exe", "--fail", "--location", "--silent", "--show-error",
                    "--proto", "=https", "--proto-redir", "=https", "--retry", "2",
                    "--max-time", "600", "--output", str(temporary), spec["url"]], check=True)
    if digest(temporary) != spec["sha256"]:
        raise RuntimeError(f"Dependency hash mismatch: {destination.name}")
    temporary.replace(destination)


def tool(name, lock, allow_download):
    spec = lock[name]
    archive = WORK / "downloads" / f"{name}.zip"
    fetch(spec, archive, allow_download)
    directory = WORK / "toolchain" / name
    marker = directory / "verified.sha256"
    if not marker.exists() or marker.read_text().strip() != spec["sha256"]:
        directory.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive) as source:
            for entry in source.infolist():
                if not (directory / entry.filename).resolve().is_relative_to(directory.resolve()):
                    raise RuntimeError("Unsafe tool archive path")
            source.extractall(directory)
        marker.write_text(spec["sha256"], encoding="ascii")
    return directory / spec["directory"]


def machine(path):
    with path.open("rb") as stream:
        if stream.read(2) != b"MZ":
            raise RuntimeError("Missing executable DOS header")
        stream.seek(0x3C)
        offset = struct.unpack("<I", stream.read(4))[0]
        stream.seek(offset)
        if stream.read(4) != b"PE\0\0":
            raise RuntimeError("Missing executable PE header")
        return struct.unpack("<H", stream.read(2))[0]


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
    parser.add_argument("--runtime-only", action="store_true",
                        help="Build app speech helpers only (no benchmark, corpus or model)")
    args = parser.parse_args()
    if sys.platform != "win32" or sysconfig.get_platform() != "win-amd64":
        raise SystemExit("Build with Windows x64 Python (native or emulated on ARM64)")
    lock = json.loads((HERE / "dependencies.json").read_text(encoding="utf-8"))
    package = WORK / ("native-speech" if args.runtime_only else "Kaho-Speech-Validation")
    if package.exists() and not args.runtime_only:
        raise SystemExit(f"Move the previous package aside before building: {package}")
    WORK.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(WORK).free < 3 * 1024**3:
        raise SystemExit("At least 3 GB of free build space is required")
    llvm, cmake, ninja = (tool(name, lock, args.fetch) for name in ("llvm", "cmake", "ninja"))
    source = WORK / "whisper.cpp"
    if not source.exists():
        if not args.fetch:
            raise SystemExit("Source is missing; use --fetch")
        subprocess.run(["git", "clone", "--quiet", "--depth", "1", "--branch", lock["whisper"]["tag"],
                        lock["whisper"]["repository"], str(source)], check=True)
    revision = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    if revision != lock["whisper"]["revision"]:
        raise RuntimeError("Unexpected upstream source revision")
    subprocess.run(["git", "-C", str(source), "diff", "--exit-code", "--quiet", "HEAD"], check=True)
    engine_files = {}
    target_name = "kaho-speech-helper" if args.runtime_only else "speech-benchmark"
    for architecture, target in (("x64", "x86_64"), ("arm64", "aarch64")):
        output = WORK / f"build-{architecture}"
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
        if machine(executable) != PE_MACHINES[architecture]:
            raise RuntimeError(f"Wrong executable architecture for {architecture}")
        engine_files[architecture] = executable
    model = WORK / "downloads" / "ggml-base.bin"
    if not args.runtime_only:
        fetch(lock["model"], model, args.fetch)
    for name, spec in lock["licenses"].items():
        fetch(spec, WORK / "downloads" / name, args.fetch)
    package.mkdir(exist_ok=args.runtime_only)
    for architecture, executable in engine_files.items():
        destination = package / architecture
        destination.mkdir(exist_ok=args.runtime_only)
        shutil.copy2(executable, destination / executable.name)
    if not args.runtime_only:
        shutil.copy2(model, package / model.name)
    names = ("dependencies.json",) if args.runtime_only else (
        "Run-Benchmark.ps1", "Benchmark-Helpers.ps1", "README.md", "dependencies.json")
    for name in names:
        shutil.copy2(HERE / name, package / name)
    notices = package / "licenses"
    notices.mkdir(exist_ok=args.runtime_only)
    shutil.copy2(source / "LICENSE", notices / "whisper.cpp-LICENSE.txt")
    shutil.copy2(ROOT / "LICENSE", notices / "Kaho-LICENSE.txt")
    # LLVM-MinGW's statically linked C++/MinGW runtimes retain their notices.
    for path in llvm.glob("**/LICENSE*"):
        if path.is_file():
            relative = str(path.relative_to(llvm)).replace("\\", "-")
            shutil.copy2(path, notices / relative)
    for target in ("x86_64", "aarch64"):
        for path in (llvm / f"{target}-w64-mingw32" / "share" / "mingw32").glob("COPYING*"):
            shutil.copy2(path, notices / f"{target}-{path.name}")
    for name in lock["licenses"]:
        shutil.copy2(WORK / "downloads" / name, notices / name)
    json_header = (source / "examples" / "json.hpp").read_text(encoding="utf-8")
    (notices / "nlohmann-json-NOTICE.txt").write_text(
        json_header[:json_header.index("#ifndef")], encoding="utf-8")
    (notices / "MODEL-SOURCE.txt").write_text(
        "OpenAI Whisper base weights (MIT), converted by the whisper.cpp project.\n"
        "https://github.com/openai/whisper/blob/main/LICENSE\n" + lock["model"]["url"] + "\n",
        encoding="utf-8")
    if not args.runtime_only:
        make_corpus(package)
    metadata = {
        "purpose": "Persistent app speech helper" if args.runtime_only else
                   "Speech-only candidate validation; not a production app or drop-in backend",
        "whisper_revision": revision,
        "harness_sha256": {name: digest(HERE / name) for name in
                           ("main.cpp", "runtime.cpp", "CMakeLists.txt", "build.py",
                            "Run-Benchmark.ps1", "Benchmark-Helpers.ps1")},
        "architectures": PE_MACHINES,
        "cpu_baseline": "Portable x64 SSE2 / ARM64 NEON; no GPU or host-specific ISA tuning",
        "precision": "GGML F16 base; production uses CTranslate2 int8 and VAD",
        "signing": "Unsigned test harness; do not bypass OS or company security policy",
    }
    (package / "BUILD-INFO.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    hashes = {str(path.relative_to(package)).replace("\\", "/"): digest(path)
              for path in sorted(package.rglob("*")) if path.is_file() and path.name != "SHA256SUMS.json"}
    (package / "SHA256SUMS.json").write_text(json.dumps(hashes, indent=2), encoding="utf-8")
    if args.runtime_only:
        print(f"Built native application speech helpers: {package}")
        return
    archive = Path(shutil.make_archive(str(package), "zip", package))
    archive.with_suffix(".zip.sha256").write_text(f"{digest(archive)}  {archive.name}\n", encoding="ascii")
    print(f"Built unsigned validation bundle: {archive}")
    print("ARM64 execution must be verified on native Windows ARM64 before app integration.")


if __name__ == "__main__":
    main()
