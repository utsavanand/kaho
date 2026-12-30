"""Optional synthetic rewrite benchmark. Never bundled into Kaho or run at app startup."""

import argparse
import gc
import json
import os
import platform
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from windows_features import (
    REWRITE_FILE,
    REWRITE_REPO,
    REWRITE_REVISION,
    Rewriter,
    Settings,
)
from windows_rewrite import CpuRewrite, NativeRewrite, native_executable
from windows_speech import native_architecture

CASES = (
    ("already-clean", "The meeting is on Friday at three. Do not send the draft.", "",
     "The meeting is on Friday at three. Do not send the draft."),
    ("cleanup", "Um the meeting is on Thursday no wait Friday at three. Uh do not send the draft.", "",
     "The meeting is on Friday at three. Do not send the draft."),
    ("selected-edit", "Meet Caf\u00e9 on Thursday at three. Do not send the draft.",
     "Change Thursday to Friday. Keep everything else unchanged.",
     "Meet Caf\u00e9 on Friday at three. Do not send the draft."),
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engines", nargs="+", choices=("legacy", "cpu", "native"), default=["legacy", "cpu"])
    parser.add_argument("--native-architecture", choices=("arm64", "x64"),
                        help="Override the helper architecture for same-engine emulation comparisons")
    parser.add_argument("--model", type=Path, help="Existing local GGUF; otherwise use Kaho's pinned cached model")
    parser.add_argument("--iterations", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.iterations <= 20:
        parser.error("Use 1-20 iterations.")
    model_path = args.model
    if model_path is None:
        from huggingface_hub import try_to_load_from_cache

        cached = try_to_load_from_cache(REWRITE_REPO, REWRITE_FILE, revision=REWRITE_REVISION)
        if isinstance(cached, str):
            model_path = Path(cached)
    if model_path is None or not model_path.is_file():
        parser.error("Download Kaho's rewrite model first, or supply --model. This test never downloads weights.")
    report = {
        "host_architecture": native_architecture(),
        "python_architecture": platform.machine(),
        "logical_cpus": os.cpu_count(),
        "model_file": model_path.name,
        "model_revision": REWRITE_REVISION if args.model is None else "user-supplied",
        "synthetic_only": True,
        "results": [],
        "ok": True,
    }
    for engine in args.engines:
        start = time.perf_counter()
        if engine == "legacy":
            from llama_cpp import Llama

            model = Llama(model_path=str(model_path), n_ctx=8192, n_threads=min(8, os.cpu_count() or 1),
                          chat_format="chatml", logits_all=True, verbose=False)
        elif engine == "cpu":
            model = CpuRewrite(model_path)
        else:
            model = NativeRewrite(model_path, executable=native_executable(args.native_architecture))
        load_seconds = time.perf_counter() - start
        rewriter = Rewriter()
        rewriter.model = model
        measurements = []
        try:
            for iteration in range(args.iterations):
                for case, text, instruction, expected in CASES:
                    start = time.perf_counter()
                    result = rewriter.rewrite(text, Settings(rewrite="clean"), instruction)
                    elapsed = time.perf_counter() - start
                    ok = result == expected and not rewriter.warning
                    report["ok"] &= ok
                    measurements.append({"case": case, "iteration": iteration + 1,
                                         "seconds": round(elapsed, 4), "ok": ok, "output": result,
                                         "warning": rewriter.warning})
        finally:
            rewriter.close()
        report["results"].append({
            "engine": engine,
            "native_architecture": (args.native_architecture or native_architecture()) if engine == "native" else None,
            "load_seconds": round(load_seconds, 4),
            "median_seconds": {case[0]: round(statistics.median(
                row["seconds"] for row in measurements if row["case"] == case[0]), 4) for case in CASES},
            "measurements": measurements,
        })
        del model, rewriter
        gc.collect()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": report["ok"], "results": [
        {key: row[key] for key in ("engine", "load_seconds", "median_seconds")} for row in report["results"]
    ]}, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
