"""Build pinned Windows inference workers. No benchmark, corpus or model downloads."""

import argparse
import hashlib
import json
import shutil
import struct
import subprocess
import sys
import sysconfig
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
WORK = ROOT / "build-release" / "native-runtime"
PE_MACHINES = {"x64": 0x8664, "arm64": 0xAA64}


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


def prepare_source(name, pin, allow_download):
    source = WORK / f"{name}.cpp"
    if not source.exists():
        if not allow_download:
            raise RuntimeError("Native source is missing; use --fetch.")
        subprocess.run(["git", "init", "--quiet", str(source)], check=True)
        subprocess.run(["git", "-C", str(source), "fetch", "--quiet", "--depth", "1",
                        pin["repository"], pin["revision"]], check=True)
        subprocess.run(["git", "-C", str(source), "checkout", "--quiet", "--detach", "FETCH_HEAD"], check=True)
    revision = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    if revision != pin["revision"]:
        raise RuntimeError("Unexpected native source revision.")
    subprocess.run(["git", "-C", str(source), "diff", "--exit-code", "--quiet", "HEAD"], check=True)
    return source


def copy_notices(destination, source, name, llvm, lock, allow_download):
    destination.mkdir(exist_ok=True)
    shutil.copy2(source / "LICENSE", destination / f"{name}.cpp-LICENSE.txt")
    shutil.copy2(ROOT / "LICENSE", destination / "Kaho-LICENSE.txt")
    for path in llvm.glob("**/LICENSE*"):
        if path.is_file():
            shutil.copy2(path, destination / str(path.relative_to(llvm)).replace("\\", "-"))
    for target in ("x86_64", "aarch64"):
        for path in (llvm / f"{target}-w64-mingw32" / "share" / "mingw32").glob("COPYING*"):
            shutil.copy2(path, destination / f"{target}-{path.name}")
    for filename, spec in lock["licenses"].items():
        path = WORK / "downloads" / filename
        fetch(spec, path, allow_download)
        shutil.copy2(path, destination / filename)
    header_path = source / ("examples/json.hpp" if name == "whisper" else "vendor/nlohmann/json.hpp")
    header = header_path.read_text(encoding="utf-8")
    (destination / "nlohmann-json-NOTICE.txt").write_text(header[:header.index("#ifndef")], encoding="utf-8")


def build_runtime(engine, lock, allow_download):
    name = "whisper" if engine == "speech" else "llama"
    source = prepare_source(name, lock[name], allow_download)
    llvm, cmake, ninja = (tool(key, lock, allow_download) for key in ("llvm", "cmake", "ninja"))
    package = WORK / f"native-{engine}"
    package.mkdir(exist_ok=True)
    target_name = f"kaho-{engine}-helper"
    for architecture, target in (("x64", "x86_64"), ("arm64", "aarch64")):
        output = WORK / f"build-{engine}-{architecture}"
        architecture_flag = "SPEECH_ARCH" if engine == "speech" else "REWRITE_ARCH"
        subprocess.run([
            str(cmake / "bin" / "cmake.exe"), "-S", str(HERE / engine), "-B", str(output), "-G", "Ninja",
            f"-DCMAKE_MAKE_PROGRAM={ninja / 'ninja.exe'}", "-DCMAKE_BUILD_TYPE=Release",
            "-DCMAKE_SYSTEM_NAME=Windows", f"-DCMAKE_SYSTEM_PROCESSOR={target}",
            f"-DCMAKE_C_COMPILER={llvm / 'bin' / (target + '-w64-mingw32-clang.exe')}",
            f"-DCMAKE_CXX_COMPILER={llvm / 'bin' / (target + '-w64-mingw32-clang++.exe')}",
            "-DCMAKE_POLICY_VERSION_MINIMUM=3.14",
            f"-D{name.upper()}_SOURCE={source}", f"-D{architecture_flag}={architecture}",
        ], check=True)
        subprocess.run([str(cmake / "bin" / "cmake.exe"), "--build", str(output),
                        "--target", target_name, "--parallel", "4"], check=True)
        executable = output / f"{target_name}.exe"
        if machine(executable) != PE_MACHINES[architecture]:
            raise RuntimeError("Wrong native executable architecture.")
        destination = package / architecture
        destination.mkdir(exist_ok=True)
        shutil.copy2(executable, destination / executable.name)
    copy_notices(package / "licenses", source, name, llvm, lock, allow_download)
    shutil.copy2(HERE / "dependencies.json", package / "dependencies.json")
    metadata = {
        "purpose": f"Persistent native application {engine} worker",
        "revision": lock[name]["revision"],
        "source_sha256": {path: digest(HERE / path) for path in
                          ("build_native.py", "dependencies.json", f"{engine}/runtime.cpp",
                           f"{engine}/CMakeLists.txt")},
        "cpu_baseline": "Portable x64 SSE2 / ARM64 NEON; CPU only; no host-specific ISA tuning",
        "protocol": 1,
        "bundled_models_or_benchmarks": False,
    }
    (package / "BUILD-INFO.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    hashes = {path.relative_to(package).as_posix(): digest(path)
              for path in sorted(package.rglob("*")) if path.is_file() and path.name != "SHA256SUMS.json"}
    (package / "SHA256SUMS.json").write_text(json.dumps(hashes, indent=2), encoding="utf-8")
    print(f"Built native application {engine} helpers: {package}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true", help="Download missing pinned source/build tools")
    parser.add_argument("--engine", choices=("speech", "rewrite", "all"), default="all")
    args = parser.parse_args()
    if sys.platform != "win32" or sysconfig.get_platform() != "win-amd64":
        raise SystemExit("Build using Windows x64 Python (native or emulated).")
    WORK.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(WORK).free < 3 * 1024**3:
        raise SystemExit("At least 3 GB of free build space is required.")
    lock = json.loads((HERE / "dependencies.json").read_text(encoding="utf-8"))
    for engine in ("speech", "rewrite") if args.engine == "all" else (args.engine,):
        build_runtime(engine, lock, args.fetch)


if __name__ == "__main__":
    main()
