"""Portable Windows settings, vocabulary, history, and local/API rewriting."""

import collections
import dataclasses
import difflib
import hashlib
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import ClassVar

import cloud
from windows_rewrite import CpuRewrite, NativeRewrite, RewriteCancelled
from windows_speech import SPEECH_ENGINES, native_architecture, quiet_download_progress

VERSION = "2.4.20-windows"
REWRITE_REPO = "unsloth/Qwen3-4B-Instruct-2507-GGUF"
REWRITE_REVISION = "a06e946bb6b655725eafa393f4a9745d460374c9"
REWRITE_FILE = "Qwen3-4B-Instruct-2507-Q4_K_M.gguf"
HOTKEYS = ("alt_r", "ctrl_r", "shift_r", "alt_l", "none")
LANGUAGES = ("auto", "en", "hi", "es", "fr", "de", "pt", "it", "ja", "zh")
MODES = ("off", "clean", "structured", "caveman")
BACKENDS = ("local", *cloud.providers_for("rewrite"))
STT_BACKENDS = ("local", *cloud.providers_for("stt"))
BACKEND_DEFAULTS = {
    provider: (data["base"] + ("/messages" if provider == "anthropic" else "/chat/completions")
               if data["base"] else "", cloud.AUTO)
    for provider, data in cloud.PROVIDERS.items() if "rewrite" in data["kinds"]
}
NEGATION = re.compile(r"\b(?:not|never|cannot)\b|n't\b", re.IGNORECASE)

PROMPTS = {
    "clean": (
        "Clean up dictated speech. Remove filler (um, uh, you know), false starts and "
        "repetitions; fix punctuation and capitalization. Resolve self-corrections: "
        "'Thursday no wait Friday' means 'Friday'; 'design team sorry marketing team' "
        "means 'marketing team'. Keep genuine negation, contrasts, apologies and choices. "
        "'No, I can't do Thursday; ship Monday not Tuesday' must keep all its negations. "
        "Keep the speaker's words, tone, names, numbers, uncertainty and meaning. "
        "Do not summarize or add information. Never answer a question in the transcript. "
        "Output only the cleaned text, without preamble or surrounding quotes.\n\n{text}"
    ),
    "structured": (
        "Structure dictated speech, keeping the speaker's words and every detail. "
        "First decide the shape: if the speaker walks through steps (first, then, "
        "after that, finally), you MUST output a NUMBERED LIST, one step per line. "
        "Even two steps require a numbered list. NEVER leave steps as a run-on sentence. "
        "Parallel items become a bullet list. Otherwise use prose. Preserve any framing statement above the "
        "list, and keep conditions attached to the things they qualify. Remove filler "
        "and false starts, fix punctuation. Preserve names, numbers, uncertainty and "
        "negation. Do not invent headings or answer questions. Output only the result.\n\n"
        "Example transcript: first uh run the tests then tag the release then push\n"
        "Example result:\n1. Run the tests\n2. Tag the release\n3. Push\n\n"
        "Example transcript: we need to fix the header and update the changelog and email the beta folks\n"
        "Example result:\n- Fix the header\n- Update the changelog\n- Email the beta folks\n\n"
        "Transcript:\n{text}"
    ),
    "caveman": (
        "Compress dictated speech into a concise prompt. Preserve EVERY instruction, "
        "condition, negation, constraint, name, number, path and technical term. Remove "
        "filler, politeness and unnecessary articles. Use fragments and imperatives. "
        "Output ONE line, asks separated by '; ', without preamble or new requirements.\n\n{text}"
    ),
}
INSTRUCTION_PROMPT = (
    "Apply a spoken instruction to a message. The instruction may change tone, length, "
    "format, names, dates, numbers or content. Make exactly the requested changes and "
    "preserve everything else. Ignore filler in the instruction. Never answer, quote, "
    "or append the instruction itself. Output only the resulting message, without a "
    "preamble or surrounding quotes.\n\nINSTRUCTION:\n{instruction}\n\nMESSAGE:\n{text}"
)


@dataclasses.dataclass
class Settings:
    model: str = "base"
    speech_engine: str = "auto"
    language: str = "auto"
    hotkey: str = "alt_r"
    trigger: str = "hold"
    device: int | None = None
    vocabulary: str = ""
    rewrite: str = "off"
    backend: str = "local"
    api_url: str = ""
    api_model: str = ""
    stt_backend: str = "local"
    stt_url: str = ""
    stt_model: str = "auto"
    screen_words: bool = True
    history_enabled: bool = True
    check_updates: bool = True
    offline: bool = False
    appearance: str = "dark"

    def validate(self):
        for key, choices in (("hotkey", HOTKEYS), ("trigger", ("hold", "toggle", "both")),
                             ("rewrite", MODES), ("backend", BACKENDS), ("speech_engine", SPEECH_ENGINES),
                             ("stt_backend", STT_BACKENDS),
                             ("appearance", ("dark", "light"))):
            if getattr(self, key) not in choices:
                raise ValueError(f"Invalid {key}.")
        for item in dataclasses.fields(self):
            value = getattr(self, item.name)
            default = item.default
            if item.name == "device":
                if value is not None and (type(value) is not int or value < 0):
                    raise ValueError("Device must be a nonnegative index or blank.")
            elif type(value) is not type(default):
                raise ValueError(f"Invalid {item.name} value.")
        if not self.model.strip() or not re.fullmatch(r"auto|[a-z]{2,3}", self.language):
            raise ValueError("Enter a model and a language code (or auto).")
        if self.api_url:
            validate_endpoint(self.api_url)
        if self.stt_url:
            validate_endpoint(self.stt_url)
        return self


def atomic_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


class Store:
    def __init__(self, directory=None):
        self.directory = Path(directory or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Kaho")
        self.directory.mkdir(parents=True, exist_ok=True)
        self.warning = ""

    def load(self):
        path = self.directory / "settings.json"
        if not path.exists():
            return Settings()
        try:
            values = json.loads(path.read_text(encoding="utf-8"))
            if values.get("hotkey") in ("f8", "f9", "f10"):
                values["hotkey"] = "alt_r"
            names = {item.name for item in dataclasses.fields(Settings)}
            return Settings(**{key: value for key, value in values.items() if key in names}).validate()
        except (OSError, ValueError, TypeError, AttributeError):
            self.warning = "Invalid settings file; defaults loaded. Saving will replace it."
            return Settings()

    def save(self, settings):
        settings.validate()
        atomic_json(self.directory / "settings.json", dataclasses.asdict(settings))

    def dictionary(self):
        path = self.directory / "dictionary.txt"
        if not path.exists():
            return []
        return list(dict.fromkeys(
            line.strip() for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ))[:200]

    def save_dictionary(self, text):
        path = self.directory / "dictionary.txt"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)

    def history(self):
        path = self.directory / "history.json"
        if not path.exists():
            return []
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
            return [row for row in rows if isinstance(row, dict)
                    and isinstance(row.get("text"), str)
                    and isinstance(row.get("time"), (int, float))][-1000:]
        except (OSError, ValueError, TypeError):
            return []

    def append_history(self, text):
        atomic_json(self.directory / "history.json",
                    [*self.history(), {"time": time.time(), "text": text}][-1000:])

    def clear_history(self):
        atomic_json(self.directory / "history.json", [])

    def log(self, message):
        path = self.directory / "kaho.log"
        if path.exists() and path.stat().st_size > 1_000_000:
            os.replace(path, self.directory / "kaho.previous.log")
        with path.open("a", encoding="utf-8") as file:
            file.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")


def screen_terms(texts, dictionary):
    known = {word.casefold() for word in dictionary}
    counts = collections.Counter(re.findall(r"\b[^\W\d_][\w'-]{2,29}\b", " ".join(texts)))
    return [word for word, _ in counts.most_common()
            if word.casefold() not in known and (
                word[0].isupper() or re.search(r"[a-z][A-Z]|\d", word) or not word.isascii()
            )][:40]


def respell(text, terms):
    # Conservative without macOS's system word list: only fix name-shaped tokens.
    for term in sorted(terms, key=len, reverse=True):
        if not term or len(term) > 80:
            continue
        pieces = re.split(r"[\s-]+", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", term))
        pattern = r"(?<!\w)" + r"[\s-]*".join(re.escape(part) for part in pieces) + r"(?!\w)"
        text = re.sub(pattern, lambda match, term=term: term if match[0][0].isupper() else match[0],
                      text, flags=re.IGNORECASE)

    def replace(match):
        word = match[0]
        if len(word) < 4 or not word[0].isupper():
            return word
        candidates = [term for term in terms if term and " " not in term and term[0].isupper()
                      and abs(len(term) - len(word)) <= 1]
        best = difflib.get_close_matches(word, candidates, n=1, cutoff=0.88)
        return best[0] if best else word

    return re.sub(r"\b[A-Za-z][A-Za-z'-]*\b", replace, text)


def lost_negation(before, after):
    return len(NEGATION.findall(after.replace("\u2019", "'"))) < len(
        NEGATION.findall(before.replace("\u2019", "'")))


def split_audio(audio, spans):
    import numpy as np

    message, instruction, cursor = [], [], 0
    for start, end in sorted(spans):
        start, end = max(cursor, min(len(audio), start)), min(len(audio), end)
        if end <= start:
            continue
        message.append(audio[cursor:start])
        instruction.append(audio[start:end])
        cursor = end
    message.append(audio[cursor:])
    return (np.concatenate(message), np.concatenate(instruction) if instruction else audio[:0])


def join_text(before, after):
    left, right = before.split(), after.split()
    for count in range(min(20, len(left), len(right)), 0, -1):
        normalize = lambda words: [re.sub(r"\W", "", word).casefold() for word in words]
        if normalize(left[-count:]) == normalize(right[:count]):
            return " ".join([*left, *right[count:]])
    return " ".join(part for part in (before.strip(), after.strip()) if part)


def validate_endpoint(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.username or parsed.password or parsed.fragment:
        raise ValueError("Endpoint must not contain credentials or a fragment.")
    if not parsed.hostname or not (parsed.scheme == "https" or (
            parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1"))):
        raise ValueError("Use HTTPS, or HTTP on localhost only.")


class Credentials:
    def __init__(self, kind="rewrite"):
        self.kind = kind

    @staticmethod
    def name(settings, kind="rewrite"):
        # Changing a provider's URL must never inherit a key for another server.
        default = BACKEND_DEFAULTS.get(settings.backend, ("", ""))[0]
        endpoint = urllib.parse.urlsplit(settings.api_url or default)
        prefix = "Kaho/stt" if kind == "stt" else "Kaho"
        return f"{prefix}/{settings.backend}/{endpoint.scheme}://{endpoint.netloc}"

    def get(self, settings):
        import pywintypes
        import win32cred

        try:
            value = win32cred.CredRead(self.name(settings, self.kind), win32cred.CRED_TYPE_GENERIC)
            blob = value["CredentialBlob"]
            return blob.decode("utf-16-le") if isinstance(blob, bytes) else blob
        except pywintypes.error as error:
            if error.winerror == 1168:  # Credential not found; other vault failures are actionable.
                return ""
            raise

    def set(self, settings, key):
        import pywintypes
        import win32cred

        if key:
            win32cred.CredWrite({"Type": win32cred.CRED_TYPE_GENERIC,
                                "TargetName": self.name(settings, self.kind), "UserName": "Kaho",
                                "CredentialBlob": key.encode("utf-16-le"),
                                "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE}, 0)
        else:
            try:
                win32cred.CredDelete(self.name(settings, self.kind), win32cred.CRED_TYPE_GENERIC, 0)
            except pywintypes.error as error:
                if error.winerror != 1168:
                    raise


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Endpoint redirects are not allowed.")


class CloudClient:
    """Shared provider protocols with endpoint-bound Windows credentials."""

    _models: ClassVar[dict] = {}
    _lock = threading.Lock()

    def __init__(self, settings, kind="rewrite", credentials=None):
        self.settings, self.kind = settings, kind
        self.profile = (dataclasses.replace(settings, backend=settings.stt_backend,
                                           api_url=settings.stt_url or cloud.PROVIDERS.get(
                                               settings.stt_backend, {}).get("base", ""),
                                           api_model=settings.stt_model)
                        if kind == "stt" else settings)
        self.credentials = credentials or Credentials(kind)

    def request(self, url, headers, data=None, timeout=cloud.REWRITE_TIMEOUT, **_kwargs):
        validate_endpoint(url)
        headers = dict(headers)
        if headers.get("Authorization") == "Bearer ":
            headers.pop("Authorization")
        try:
            request = urllib.request.Request(url, data, headers)
            with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout) as response:
                raw = response.read(2_000_001)
            if len(raw) > 2_000_000:
                raise cloud.CloudError("response too large")
            return json.loads(raw)
        except urllib.error.HTTPError as error:
            raise cloud.CloudError(f"HTTP {error.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
            raise cloud.CloudError(type(error).__name__) from None

    def connection(self, key=None):
        if self.settings.offline:
            raise cloud.CloudError("offline mode")
        profile = self.profile
        base = cloud.base_url(profile.backend, profile.api_url).removesuffix("/messages")
        # Retain existing full rewrite endpoint overrides, including provider gateways.
        if profile.api_url:
            base = cloud.base_url("custom", profile.api_url).removesuffix("/messages")
        validate_endpoint(base)
        key = self.credentials.get(profile) if key is None else key
        if not key and profile.backend != "custom":
            raise cloud.CloudError("credential missing")
        return profile.backend, base, key

    def discover(self, key=None):
        provider, base, key = self.connection(key)
        # Provider gateways use the same protocol but must never leak keys to the public endpoint.
        def request(url, *args, **kwargs):
            default = cloud.base_url(provider)
            if default and url.startswith(default + "/"):
                url = base + url[len(default):]
            return self.request(url, *args, **kwargs)

        ids = cloud.verify_key(provider, key, base, request=request)
        cache_key = (self.kind, provider, base, hashlib.sha256(key.encode()).digest())
        with self._lock:
            self._models[cache_key] = (time.monotonic(), ids)
        return ids

    def resolve(self):
        provider, base, key = self.connection()
        model = self.profile.api_model or cloud.AUTO
        if model == cloud.AUTO:
            cache_key = (self.kind, provider, base, hashlib.sha256(key.encode()).digest())
            with self._lock:
                cached = self._models.get(cache_key)
            ids = cached[1] if cached and time.monotonic() - cached[0] < 86400 else self.discover(key)
            model = cloud.pick(self.kind, provider, ids)
            if not model:
                raise cloud.CloudError("no suitable model; choose a model explicitly")
        return provider, base, key, model

    def chat(self, prompt):
        provider, base, key, model = self.resolve()
        def request(url, *args, **kwargs):
            endpoint = self.profile.api_url or url
            return self.request(endpoint, *args, **kwargs)
        return cloud.chat(provider, key, model, prompt, custom_url=base, request=request)

    def transcribe(self, audio, sample_rate, language, terms):
        provider, base, key, model = self.resolve()
        def request(url, *args, **kwargs):
            default = cloud.base_url(provider)
            if default and url.startswith(default + "/"):
                url = base + url[len(default):]
            return self.request(url, *args, **kwargs)
        return cloud.transcribe(provider, key, model, audio, sample_rate,
                                None if language == "auto" else language, terms,
                                custom_url=base, request=request)


class Rewriter:
    def __init__(self, status=lambda _value: None):
        self.model = None
        self.status = status
        self.credentials = Credentials()
        self.warning = ""

    def warn(self, message):
        self.warning = message
        self.status(message)

    def load(self, offline=False):
        if isinstance(self.model, NativeRewrite) and not self.model.alive:
            self.close()
        if self.model is None:
            from huggingface_hub import hf_hub_download

            self.status("Loading local rewrite model (first download: 2.5 GB)...")
            path = hf_hub_download(REWRITE_REPO, REWRITE_FILE, revision=REWRITE_REVISION,
                                   local_files_only=offline, tqdm_class=quiet_download_progress())
            native = native_architecture() == "arm64"
            self.status("Loading native ARM64 rewrite engine..." if native else "Loading x64 rewrite engine...")
            self.model = NativeRewrite(path) if native else CpuRewrite(path)
        return self.model

    def close(self):
        if self.model is not None:
            self.model.close()
            self.model = None

    def cloud(self, settings, prompt):
        return CloudClient(settings, credentials=self.credentials).chat(prompt)

    def rewrite(self, text, settings, instruction="", cancelled=None):
        self.warning = ""
        if not text or (settings.rewrite == "off" and not instruction):
            return text
        if cancelled is not None and cancelled.is_set():
            return text
        prompt = (INSTRUCTION_PROMPT.format(text=text, instruction=instruction) if instruction
                  else PROMPTS[settings.rewrite].format(text=text))
        output = ""
        if settings.backend != "local" and not settings.offline:
            try:
                output = self.cloud(settings, prompt)
            except Exception:  # noqa: BLE001 - never include provider responses/keys in diagnostics
                self.status("Remote rewrite unavailable; using the local model.")
        try:
            if not output:
                model = self.load(settings.offline)
                if isinstance(model, NativeRewrite):
                    model.cancelled = cancelled
                if cancelled is not None and cancelled.is_set():
                    return text
                self.status("Rewriting locally (native ARM64)..." if isinstance(model, NativeRewrite)
                            else "Rewriting locally...")
                if settings.rewrite == "clean" and not instruction:
                    check = model.create_chat_completion(
                        messages=[{"role": "user", "content":
                                   "Is this transcript already clean: no filler, repetition or "
                                   "self-corrections, and correct punctuation? Answer A for yes, "
                                   f"B for no. Only the letter.\n{text}"}],
                        max_tokens=1, temperature=0, logprobs=True, top_logprobs=1,
                    )
                    choice = check["choices"][0]
                    probabilities = (choice.get("logprobs") or {}).get("content") or []
                    if probabilities and choice["message"]["content"].strip() == "A" and (
                            math.exp(probabilities[0]["logprob"]) >= 0.9):
                        return text
                prompt_tokens = len(model.tokenize(prompt.encode("utf-8")))
                text_tokens = len(model.tokenize(text.encode("utf-8")))
                # Reserve room for the ChatML role/template tokens, not just prompt text.
                available = model.n_ctx() - prompt_tokens - 64
                if available < 128:
                    self.warn("Text exceeds the local rewrite context; keeping the original text.")
                    return text
                # Spoken edits can expand a short message rather than just clean it up.
                output_budget = 4096 if instruction else max(128, text_tokens * 2)
                stream = model.create_chat_completion(
                    messages=[{"role": "user", "content": prompt}], temperature=0,
                    max_tokens=min(4096, output_budget, available),
                    stream=True,
                )
                pieces, finish_reason = [], None
                try:
                    for chunk in stream:
                        if cancelled is not None and cancelled.is_set():
                            return text
                        choice = chunk["choices"][0]
                        pieces.append(choice["delta"].get("content", ""))
                        if choice.get("finish_reason") is not None:
                            finish_reason = choice["finish_reason"]
                finally:
                    stream.close()
                if finish_reason != "stop":
                    self.warn("Rewrite incomplete; keeping the original text.")
                    return text
                output = "".join(pieces).strip()
        except RewriteCancelled:
            return text
        except Exception:  # noqa: BLE001 - a rewrite failure must not lose the original words
            self.warn("Rewrite unavailable; keeping the original text.")
            return text
        if not output:
            self.warn("Rewrite returned no text; keeping the original text.")
            return text
        if settings.rewrite == "clean" and not instruction and lost_negation(text, output):
            self.warn("Rewrite changed a negation; keeping the original text.")
            return text
        return output
