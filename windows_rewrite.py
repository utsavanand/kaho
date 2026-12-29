"""Persistent native ARM64 rewriting with bounded, private anonymous-pipe transport."""

import codecs
import hashlib
import json
import math
import os
import queue
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

from windows_speech import native_architecture

MAX_MESSAGE = 1024 * 1024


class RewriteCancelled(Exception):
    pass


class CpuRewrite:
    """Keep x64's optimized CPU wheel without computing logits for every prompt token."""

    def __init__(self, model_path):
        from llama_cpp import Llama

        self.model = Llama(model_path=str(model_path), n_ctx=8192,
                           n_threads=max(1, min(8, os.cpu_count() or 1)),
                           chat_format="chatml", logits_all=False, verbose=False)

    def tokenize(self, text):
        return self.model.tokenize(text)

    def n_ctx(self):
        return self.model.n_ctx()

    def create_chat_completion(self, *, logprobs=False, top_logprobs=None, **kwargs):
        if not logprobs:
            return self.model.create_chat_completion(**kwargs)
        if kwargs.get("max_tokens") != 1 or kwargs.get("temperature") != 0 or kwargs.get("stream"):
            raise ValueError("Rewrite confidence is supported only for a single greedy token.")
        import numpy as np
        from llama_cpp import LogitsProcessorList

        probabilities = []

        def capture_confidence(_tokens, scores):
            peak = float(np.max(scores))
            logprob = -math.log(float(np.exp(scores.astype(np.float64) - peak).sum()))
            probabilities.append({"logprob": logprob})
            return scores

        result = self.model.create_chat_completion(
            **kwargs, logits_processor=LogitsProcessorList([capture_confidence]))
        result["choices"][0]["logprobs"] = {"content": probabilities}
        return result

    def close(self):
        self.model.close()


def runtime_directory():
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "native-rewrite"
    return Path(__file__).resolve().parent / "build-release" / "rewrite-runtime" / "native-rewrite"


def native_executable(architecture=None):
    root = runtime_directory()
    architecture = architecture or native_architecture()
    if architecture not in ("arm64", "x64"):
        raise ValueError("Unsupported rewrite architecture.")
    name = f"{architecture}/kaho-rewrite-helper.exe"
    try:
        manifest = json.loads((root / "SHA256SUMS.json").read_text(encoding="utf-8"))
        path = root / name
        with path.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != manifest[name]:
            raise ValueError("Hash mismatch")
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError("Native rewrite files are missing or damaged. Reinstall Kaho; "
                           "source installs should run install-windows.ps1 again.") from error
    return path


class NativeRewrite:
    def __init__(self, model_path, *, executable=None, threads=None):
        self.cancelled = None
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.responses = queue.Queue(maxsize=64)
        self.process = subprocess.Popen(
            [str(executable or native_executable()), str(model_path),
             str(threads or max(1, min(8, os.cpu_count() or 1))), str(os.getpid())],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.reader = threading.Thread(target=self._read, name="Kaho native rewrite pipe", daemon=True)
        self.reader.start()
        try:
            if self._receive(time.monotonic() + 120) != {"ready": True, "protocol": 1}:
                raise RuntimeError("Native rewrite initialization failed.")
        except Exception:
            self.close()
            raise

    @property
    def alive(self):
        return not self.stopped.is_set() and self.process.poll() is None

    def _read(self):
        while not self.stopped.is_set():
            try:
                line = self.process.stdout.readline(MAX_MESSAGE + 1)
                if not line.endswith(b"\n") or len(line) > MAX_MESSAGE:
                    raise ValueError("Invalid native response")
                response = json.loads(line)
                if not isinstance(response, dict) or "error" in response:
                    raise ValueError("Native rewrite error")
            except (OSError, ValueError):
                response = None
            while not self.stopped.is_set():
                try:
                    self.responses.put(response, timeout=0.1)
                    break
                except queue.Full:
                    continue
            if response is None:
                return

    def _receive(self, deadline):
        while True:
            if self.cancelled is not None and self.cancelled.is_set():
                self.close()
                raise RewriteCancelled()
            if time.monotonic() >= deadline:
                self.close()
                raise RuntimeError("Native rewrite timed out; original text was kept.")
            try:
                response = self.responses.get(timeout=0.05)
            except queue.Empty:
                continue
            if response is None:
                self.close()
                raise RuntimeError("Native rewrite stopped unexpectedly; original text was kept.")
            return response

    def _send(self, request):
        data = json.dumps(request, ensure_ascii=True).encode("utf-8")
        if len(data) > MAX_MESSAGE:
            raise ValueError("Rewrite request is too large.")
        try:
            self.process.stdin.write(struct.pack("<I", len(data)) + data)
            self.process.stdin.flush()
        except OSError as error:
            self.close()
            raise RuntimeError("Native rewrite stopped unexpectedly.") from error

    def tokenize(self, text):
        with self.lock:
            self._send({"operation": "tokenize", "text": text.decode("utf-8")})
            response = self._receive(time.monotonic() + 30)
            tokens = response.get("tokens")
            if not isinstance(tokens, list) or not all(type(token) is int and token >= 0 for token in tokens):
                self.close()
                raise RuntimeError("Invalid native tokenization response.")
            return tokens

    def n_ctx(self):
        return 8192

    def create_chat_completion(self, *, messages, max_tokens, temperature=0, stream=False,
                               logprobs=False, top_logprobs=None):
        if temperature != 0 or len(messages) != 1 or messages[0]["role"] != "user":
            raise ValueError("Unsupported native rewrite request.")
        # Match llama-cpp-python's explicit chatml formatter, including the empty system message.
        prompt = ("<|im_start|>system\n<|im_end|>\n<|im_start|>user\n"
                  + messages[0]["content"] + "<|im_end|>\n<|im_start|>assistant\n")
        iterator = self._generate(prompt, max_tokens, logprobs)
        if stream:
            return iterator
        pieces, probabilities = [], []
        try:
            for chunk in iterator:
                choice = chunk["choices"][0]
                pieces.append(choice["delta"].get("content", ""))
                if "logprob" in choice:
                    probabilities.append({"logprob": choice["logprob"]})
        finally:
            iterator.close()
        return {"choices": [{"message": {"content": "".join(pieces)},
                             "logprobs": {"content": probabilities}}]}

    def _generate(self, prompt, max_tokens, logprobs):
        with self.lock:
            completed = False
            try:
                self._send({"operation": "generate", "prompt": prompt, "max_tokens": max_tokens,
                            "logprobs": logprobs})
                decoder = codecs.getincrementaldecoder("utf-8")()
                deadline = time.monotonic() + 300
                while True:
                    response = self._receive(deadline)
                    reason = response.get("done")
                    if reason is not None:
                        if reason not in ("stop", "length"):
                            raise ValueError("Invalid native completion")
                        tail = decoder.decode(b"", final=True)
                        completed = True
                        yield {"choices": [{"delta": {"content": tail}, "finish_reason": reason}]}
                        return
                    piece = response["piece"]
                    if not isinstance(piece, list) or not all(type(byte) is int and 0 <= byte < 256 for byte in piece):
                        raise ValueError("Invalid native text")
                    choice = {"delta": {"content": decoder.decode(bytes(piece))}}
                    if logprobs:
                        choice["logprob"] = float(response["logprob"])
                    yield {"choices": [choice]}
            finally:
                # A cancelled/abandoned stream must not contaminate the next request's response.
                if not completed:
                    self.close()

    def close(self):
        if self.stopped.is_set():
            return
        self.stopped.set()
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=10)
        self.reader.join(timeout=5)
        self.process.stdin.close()
        self.process.stdout.close()
