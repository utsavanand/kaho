"""Architecture routing, single-token confidence, private IPC and optional real-model checks."""

import io
import json
import math
import os
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if sys.platform != "win32":
    raise unittest.SkipTest("Windows rewrite runtime dependencies")

import numpy as np

import windows_features as features
import windows_rewrite as rewrite


class SelectionTests(unittest.TestCase):
    def test_x64_uses_optimized_wheel_and_reuses_loaded_model(self):
        with (mock.patch.object(features, "native_architecture", return_value="x64"),
              mock.patch("huggingface_hub.hf_hub_download", return_value="cached.gguf") as download,
              mock.patch.object(features, "CpuRewrite") as cpu):
            rewriter = features.Rewriter()
            self.assertIs(rewriter.load(offline=True), cpu.return_value)
            self.assertIs(rewriter.load(), cpu.return_value)
            cpu.assert_called_once_with("cached.gguf")
            self.assertTrue(download.call_args.kwargs["local_files_only"])
            rewriter.close()
            cpu.return_value.close.assert_called_once()
            self.assertIsNone(rewriter.model)

    def test_arm64_selects_native_and_recovers_after_cancelled_worker(self):
        class Native:
            alive = True

            def __init__(self, path):
                self.path = path
                self.close = mock.Mock()

        with (mock.patch.object(features, "native_architecture", return_value="arm64"),
              mock.patch.object(features, "NativeRewrite", Native),
              mock.patch("huggingface_hub.hf_hub_download", return_value="cached.gguf"),
              mock.patch.object(features, "CpuRewrite") as cpu):
            rewriter = features.Rewriter()
            first = rewriter.load()
            self.assertIsInstance(first, Native)
            self.assertIs(rewriter.load(), first)
            first.alive = False
            self.assertIsNot(rewriter.load(), first)
            first.close.assert_called_once()
            cpu.assert_not_called()

    def test_native_failure_preserves_original_without_slow_fallback(self):
        with (mock.patch.object(features.Rewriter, "load", side_effect=RuntimeError("failed")),
              mock.patch.object(features, "CpuRewrite") as cpu):
            rewriter = features.Rewriter()
            original = "Do not send the draft."
            self.assertEqual(rewriter.rewrite(original, features.Settings(), "Change draft to report."), original)
            self.assertIn("unavailable", rewriter.warning)
            cpu.assert_not_called()

    def test_cancellation_after_load_skips_generation(self):
        cancel, model = threading.Event(), mock.Mock()

        def load(_offline):
            cancel.set()
            return model

        rewriter = features.Rewriter()
        with mock.patch.object(rewriter, "load", side_effect=load):
            self.assertEqual(rewriter.rewrite("Original.", features.Settings(),
                                             "Change the wording.", cancel), "Original.")
        model.create_chat_completion.assert_not_called()

    def test_missing_or_tampered_helper_is_not_executed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "arm64").mkdir()
            (root / "arm64" / "kaho-rewrite-helper.exe").write_bytes(b"tampered")
            (root / "SHA256SUMS.json").write_text(
                json.dumps({"arm64/kaho-rewrite-helper.exe": "wrong"}))
            with (mock.patch.object(rewrite, "runtime_directory", return_value=root),
                  self.assertRaisesRegex(RuntimeError, "missing or damaged")):
                rewrite.native_executable("arm64")


class ConfidenceTests(unittest.TestCase):
    def test_single_token_confidence_uses_unmodified_logits_without_full_prompt_scores(self):
        for scores in (np.array([10.0, 0.0, -10.0]), np.array([1.0, 1.0, 1.0])):
            with self.subTest(scores=scores.tolist()), mock.patch("llama_cpp.Llama") as llama:
                model = rewrite.CpuRewrite("model.gguf")
                self.assertFalse(llama.call_args.kwargs["logits_all"])

                def generate(scores=scores, **kwargs):
                    changed = kwargs["logits_processor"]([], scores)
                    np.testing.assert_array_equal(changed, scores)
                    self.assertNotIn("logprobs", kwargs)
                    return {"choices": [{"message": {"content": "A"}}]}

                llama.return_value.create_chat_completion.side_effect = generate
                response = model.create_chat_completion(
                    messages=[{"role": "user", "content": "Check."}], temperature=0,
                    max_tokens=1, logprobs=True, top_logprobs=1)
                actual = response["choices"][0]["logprobs"]["content"][0]["logprob"]
                expected = float(scores.max() - np.logaddexp.reduce(scores))
                self.assertAlmostEqual(actual, expected)

    def test_normal_generation_does_not_add_a_logits_processor(self):
        with mock.patch("llama_cpp.Llama") as llama:
            model = rewrite.CpuRewrite("model.gguf")
            model.create_chat_completion(messages=[{"role": "user", "content": "Edit."}],
                                         temperature=0, max_tokens=128, stream=True)
            self.assertNotIn("logits_processor", llama.return_value.create_chat_completion.call_args.kwargs)


class PipeTests(unittest.TestCase):
    def model(self, responses):
        data = b"".join(json.dumps(item).encode() + b"\n" for item in
                        [{"ready": True, "protocol": 1}, *responses])
        process = SimpleNamespace(stdin=io.BytesIO(), stdout=io.BytesIO(data),
                                  poll=mock.Mock(return_value=None), kill=mock.Mock(), wait=mock.Mock())
        with mock.patch.object(rewrite.subprocess, "Popen", return_value=process) as launch:
            model = rewrite.NativeRewrite("private model.gguf", executable="worker.exe")
        self.assertEqual(launch.call_args.kwargs["stderr"], rewrite.subprocess.DEVNULL)
        self.assertNotIn("shell", launch.call_args.kwargs)
        self.addCleanup(model.close)
        return model

    def test_utf8_split_tokens_and_chatml_framing(self):
        model = self.model([{"piece": [0xE2]}, {"piece": [0x82, 0xAC]}, {"done": "stop"}])
        response = model.create_chat_completion(messages=[{"role": "user", "content": "Keep \u20ac."}],
                                                max_tokens=8, temperature=0)
        self.assertEqual(response["choices"][0]["message"]["content"], "\u20ac")
        frame = model.process.stdin.getvalue()
        size = struct.unpack("<I", frame[:4])[0]
        request = json.loads(frame[4:])
        self.assertEqual(size, len(frame) - 4)
        self.assertEqual(request["prompt"], "<|im_start|>system\n<|im_end|>\n<|im_start|>user\n"
                                          "Keep \u20ac.<|im_end|>\n<|im_start|>assistant\n")
        self.assertFalse(model.stopped.is_set())

    def test_tokenization_then_generation_does_not_mix_responses(self):
        model = self.model([{"tokens": [1, 2]}, {"piece": [65], "logprob": -0.01}, {"done": "length"}])
        self.assertEqual(model.tokenize(b"Text"), [1, 2])
        result = model.create_chat_completion(messages=[{"role": "user", "content": "Check."}],
                                             max_tokens=1, logprobs=True, temperature=0)
        self.assertEqual(result["choices"][0]["message"]["content"], "A")
        self.assertAlmostEqual(math.exp(result["choices"][0]["logprobs"]["content"][0]["logprob"]),
                               math.exp(-0.01))

    def test_cancelled_or_abandoned_stream_kills_worker(self):
        for cancel in (True, False):
            with self.subTest(cancel=cancel):
                model = self.model([{"piece": [65]}, {"piece": [66]}, {"done": "stop"}])
                model.cancelled = threading.Event()
                stream = model.create_chat_completion(messages=[{"role": "user", "content": "Edit."}],
                                                      max_tokens=4, temperature=0, stream=True)
                next(stream)
                if cancel:
                    model.cancelled.set()
                    with self.assertRaises(rewrite.RewriteCancelled):
                        next(stream)
                else:
                    stream.close()
                model.process.kill.assert_called_once()
                self.assertTrue(model.stopped.is_set())

    def test_broken_response_and_timeout_reap_worker(self):
        for timeout in (True, False):
            with self.subTest(timeout=timeout):
                model = self.model([])
                with self.assertRaises(RuntimeError):
                    model._receive(time.monotonic() - 1 if timeout else time.monotonic() + 1)
                model.process.kill.assert_called_once()

    def test_invalid_completion_cannot_be_reused(self):
        model = self.model([{"piece": ["not a byte"]}])
        with self.assertRaises(ValueError):
            model.create_chat_completion(messages=[{"role": "user", "content": "Edit."}],
                                         max_tokens=4, temperature=0)
        self.assertTrue(model.stopped.is_set())

    def test_startup_failure_reaps_process(self):
        process = SimpleNamespace(stdin=io.BytesIO(), stdout=io.BytesIO(b'{"error":"failed"}\n'),
                                  poll=mock.Mock(return_value=None), kill=mock.Mock(), wait=mock.Mock())
        with (mock.patch.object(rewrite.subprocess, "Popen", return_value=process),
              self.assertRaises(RuntimeError)):
            rewrite.NativeRewrite("model.gguf", executable="worker.exe")
        process.kill.assert_called_once()
        self.assertTrue(process.stdout.closed)


@unittest.skipUnless(os.environ.get("KAHO_REWRITE_TEST_MODEL"), "Opt-in cached-model integration")
class NativeIntegrationTests(unittest.TestCase):
    def test_actual_selected_text_edit_unicode_and_prefix_reuse(self):
        path = os.environ["KAHO_REWRITE_TEST_MODEL"]
        native = rewrite.NativeRewrite(path)
        cpu = rewrite.CpuRewrite(path)
        original = "Meet Caf\u00e9 on Thursday at three. Do not send the draft."
        rewriter = features.Rewriter()
        try:
            self.assertEqual(native.tokenize(original.encode()), cpu.tokenize(original.encode()))
            rewriter.model = native
            expected = "Meet Caf\u00e9 on Friday at three. Do not send the draft."
            for _ in range(2):
                result = rewriter.rewrite(original, features.Settings(),
                                          "Change Thursday to Friday. Keep everything else unchanged.")
                self.assertEqual(result, expected)
                self.assertEqual(rewriter.warning, "")
            rewriter.model = cpu
            self.assertEqual(rewriter.rewrite(original, features.Settings(),
                                              "Change Thursday to Friday. Keep everything else unchanged."), expected)
            rewriter.model = native
            self.assertEqual(rewriter.rewrite("Do not send the draft.", features.Settings(rewrite="clean")),
                             "Do not send the draft.")
        finally:
            native.close()
            cpu.close()


if __name__ == "__main__":
    unittest.main()
