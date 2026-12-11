"""Verify or regenerate the native Windows x64 Python 3.11-3.13 runtime lock.

Run each supported interpreter: py -3.12 tools\\lock_windows.py --write
Existing lock versions are retained as constraints, not silently upgraded.
For intentional updates, supply --constraints with reviewed, unhashed pins.
--check (the default) verifies the input digest, hashes and dependency closure
without installing anything. Only pip and the Python standard library are used.
"""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import sysconfig
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS = ROOT / "requirements-windows.txt"


def input_digest():
    return hashlib.sha256(REQUIREMENTS.read_text(encoding="utf-8").encode()).hexdigest()


def render_lock(report, version):
    lines = [
        f"# Windows x64 CPython {version}; full runtime wheel closure.",
        "# Baseline: installed Windows runtime; NumPy 2.4.6 on Python 3.11",
        "# because NumPy 2.5 requires Python >=3.12.",
        f"# Regenerate: py -{version} tools\\lock_windows.py --write",
        "# Existing pins are preserved; use --constraints for reviewed updates.",
        "# Verify: python tools\\lock_windows.py --check",
        f"# requirements-windows.txt sha256: {input_digest()}",
    ]
    for item in sorted(report["install"], key=lambda item: item["metadata"]["name"].lower()):
        metadata = item["metadata"]
        download = item["download_info"]
        digest = download["archive_info"]["hashes"]["sha256"]
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(f"Invalid wheel digest for {metadata['name']}")
        if item.get("is_direct"):
            requirement = f"{metadata['name']} @ {download['url']}"
        else:
            requirement = f"{metadata['name']}=={metadata['version']}"
        lines.extend([f"{requirement} \\", f"    --hash=sha256:{digest}"])
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--write", action="store_true")
    parser.add_argument("--constraints", type=Path, help="Reviewed replacement version constraints")
    args = parser.parse_args()
    if args.constraints and not args.write:
        parser.error("--constraints requires --write")
    if sys.implementation.name != "cpython" or sysconfig.get_platform() != "win-amd64" or sys.version_info[:2] not in (
        (3, 11), (3, 12), (3, 13)
    ):
        parser.error("Use Windows x64 CPython 3.11, 3.12 or 3.13 (not ARM64/free-threaded).")
    if sysconfig.get_config_var("Py_GIL_DISABLED"):
        parser.error("Free-threaded CPython is not supported by these wheels.")
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    lock = ROOT / f"requirements-windows-py{version.replace('.', '')}.lock"
    work = ROOT / f".windows-lock-{uuid.uuid4().hex}"
    work.mkdir()
    try:
        command = [
            sys.executable, "-m", "pip", "--disable-pip-version-check", "install",
            "--dry-run", "--ignore-installed", "--only-binary=:all:",
            "--report", str(work / "report.json"),
        ]
        if args.write:
            command.extend(["-r", str(REQUIREMENTS)])
            if args.constraints:
                command.extend(["-c", str(args.constraints.resolve())])
            elif lock.exists():
                entries = lock.read_text(encoding="utf-8").replace("\\\n", "").splitlines()
                constraints = "\n".join(
                    entry.split("--hash=")[0].strip()
                    for entry in entries if entry.strip() and not entry.startswith("#")
                )
                (work / "constraints.txt").write_text(constraints + "\n", encoding="utf-8")
                command.extend(["-c", str(work / "constraints.txt")])
            else:
                parser.error("First resolve requires --constraints from a reviewed baseline.")
        else:
            expected = f"# requirements-windows.txt sha256: {input_digest()}"
            if expected not in lock.read_text(encoding="utf-8").splitlines():
                parser.error(f"{lock.name} is stale; regenerate it after reviewing input changes.")
            command.extend(["--require-hashes", "-r", str(lock)])
        subprocess.run(command, cwd=ROOT, check=True)
        if args.write:
            report = json.loads((work / "report.json").read_text(encoding="utf-8"))
            lock.write_text(render_lock(report, version), encoding="utf-8", newline="\n")
            print(f"Wrote {lock.name}; run --check before committing.")
        else:
            print(f"Verified {lock.name}: input, wheel hashes and full dependency closure.")
    finally:
        shutil.rmtree(work)


if __name__ == "__main__":
    main()
