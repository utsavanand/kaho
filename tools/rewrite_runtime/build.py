"""Build pinned, pipe-only Windows ARM64/x64 rewrite workers, without model weights."""

import argparse
import json
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

from tools.speech_benchmark.build import (
    PE_MACHINES,
    digest,
    machine,
    tool,
)

WORK = ROOT / "build-release" / "rewrite-runtime"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true", help="Download missing pinned source/tools")
    args = parser.parse_args()
    if sys.platform != "win32" or sysconfig.get_platform() != "win-amd64":
        raise SystemExit("Build using Windows x64 Python (native or emulated).")
    dependencies = json.loads((HERE / "dependencies.json").read_text(encoding="utf-8"))
    tools = json.loads((HERE.parent / "speech_benchmark" / "dependencies.json").read_text(encoding="utf-8"))
    llvm, cmake, ninja = (tool(name, tools, args.fetch) for name in ("llvm", "cmake", "ninja"))
    source = WORK / "llama.cpp"
    pin = dependencies["llama"]
    if not source.exists():
        if not args.fetch:
            raise SystemExit("Native rewrite source is missing; use --fetch.")
        subprocess.run(["git", "init", "--quiet", str(source)], check=True)
        subprocess.run(["git", "-C", str(source), "fetch", "--quiet", "--depth", "1",
                        pin["repository"], pin["revision"]], check=True)
        subprocess.run(["git", "-C", str(source), "checkout", "--quiet", "--detach", "FETCH_HEAD"], check=True)
    revision = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    if revision != pin["revision"]:
        raise RuntimeError("Unexpected native rewrite source revision.")
    subprocess.run(["git", "-C", str(source), "diff", "--exit-code", "--quiet", "HEAD"], check=True)
    package = WORK / "native-rewrite"
    package.mkdir(parents=True, exist_ok=True)
    for architecture, target in (("x64", "x86_64"), ("arm64", "aarch64")):
        output = WORK / f"build-{architecture}"
        subprocess.run([
            str(cmake / "bin" / "cmake.exe"), "-S", str(HERE), "-B", str(output), "-G", "Ninja",
            f"-DCMAKE_MAKE_PROGRAM={ninja / 'ninja.exe'}", "-DCMAKE_BUILD_TYPE=Release",
            "-DCMAKE_SYSTEM_NAME=Windows", f"-DCMAKE_SYSTEM_PROCESSOR={target}",
            f"-DCMAKE_C_COMPILER={llvm / 'bin' / (target + '-w64-mingw32-clang.exe')}",
            f"-DCMAKE_CXX_COMPILER={llvm / 'bin' / (target + '-w64-mingw32-clang++.exe')}",
            f"-DLLAMA_SOURCE={source}", f"-DREWRITE_ARCH={architecture}",
        ], check=True)
        subprocess.run([str(cmake / "bin" / "cmake.exe"), "--build", str(output),
                        "--target", "kaho-rewrite-helper", "--parallel", "4"], check=True)
        executable = output / "kaho-rewrite-helper.exe"
        if machine(executable) != PE_MACHINES[architecture]:
            raise RuntimeError("Wrong native rewrite executable architecture.")
        destination = package / architecture
        destination.mkdir(exist_ok=True)
        shutil.copy2(executable, destination / executable.name)
    notices = package / "licenses"
    notices.mkdir(exist_ok=True)
    shutil.copy2(source / "LICENSE", notices / "llama.cpp-LICENSE.txt")
    shutil.copy2(ROOT / "LICENSE", notices / "Kaho-LICENSE.txt")
    for path in llvm.glob("**/LICENSE*"):
        if path.is_file():
            shutil.copy2(path, notices / str(path.relative_to(llvm)).replace("\\", "-"))
    for target in ("x86_64", "aarch64"):
        for path in (llvm / f"{target}-w64-mingw32" / "share" / "mingw32").glob("COPYING*"):
            shutil.copy2(path, notices / f"{target}-{path.name}")
    header = (source / "vendor" / "nlohmann" / "json.hpp").read_text(encoding="utf-8")
    (notices / "nlohmann-json-NOTICE.txt").write_text(header[:header.index("#ifndef")], encoding="utf-8")
    shutil.copy2(HERE / "dependencies.json", package / "dependencies.json")
    metadata = {
        "llama_revision": revision,
        "toolchain": {name: tools[name] for name in ("llvm", "cmake", "ninja")},
        "source_sha256": {name: digest(HERE / name) for name in
                          ("runtime.cpp", "CMakeLists.txt", "build.py", "dependencies.json")},
        "cpu_baseline": "Portable x64 SSE2 / ARM64 NEON; CPU only; no host-specific ISA tuning",
        "protocol": 1,
    }
    (package / "BUILD-INFO.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    hashes = {path.relative_to(package).as_posix(): digest(path)
              for path in sorted(package.rglob("*")) if path.is_file() and path.name != "SHA256SUMS.json"}
    (package / "SHA256SUMS.json").write_text(json.dumps(hashes, indent=2), encoding="utf-8")
    print(f"Built native rewrite helpers: {package}")


if __name__ == "__main__":
    main()
