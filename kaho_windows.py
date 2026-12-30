"""Kaho for Windows: local dictation, spoken edits, rewriting and desktop integration."""

import argparse
import dataclasses
import multiprocessing
import queue
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

from windows_capture import MAX_SECONDS, SAMPLE_RATE, Capture
from windows_desktop import Clipboard, ContextReader, Instance, WindowsDesktop
from windows_features import (
    HOTKEYS,
    MODES,
    CloudClient,
    Rewriter,
    Settings,
    Store,
    join_text,
    respell,
    screen_terms,
    split_audio,
)
from windows_selection import SelectionGesture
from windows_speech import SPEECH_ENGINES, load_model

KEY_ALIASES = {"alt_gr": "alt_r", "alt": "alt_l", "shift": "shift_l", "ctrl": "ctrl_l"}


@dataclass
class Job:
    target: int
    cancelled: threading.Event = field(default_factory=threading.Event)
    stop_requested: threading.Event = field(default_factory=threading.Event)
    stop_frame: int | None = None
    settings: Settings | None = None
    dictionary: list = field(default_factory=list)
    spans: list = field(default_factory=list)
    instruction_start: int | None = None
    selection: str = ""
    instruction: str = ""
    warning: str = ""
    parts: list = field(default_factory=list)
    preview_end: int = 0
    context: object = None
    started: float = field(default_factory=time.monotonic)
    peak: float = 0.0
    result_completed: bool = False
    selection_only: bool = False
    copy_only: bool = False

    def mark_instruction(self, enabled, frame):
        if enabled and self.instruction_start is None:
            self.instruction_start = frame
        elif not enabled and self.instruction_start is not None:
            self.spans.append((self.instruction_start, frame))
            self.instruction_start = None


class Hotkey:
    """Debounce hooks and implement double-tap without reopening the microphone."""

    def __init__(self, key, trigger, emit, foreground, double_tap=False, clock=time.monotonic):
        self.key, self.trigger = key, trigger
        self.emit, self.foreground = emit, foreground
        self.double_tap, self.clock = double_tap, clock
        self.down = False
        self.pressed_at = 0
        self.released_at = 0
        self.skip_release = False
        self.modifiers = set()
        self.reset()

    def reset(self):
        self.latched = False
        self.pending_stop = False
        self.skip_release = self.down

    def instruction_keys(self):
        if self.key == "alt_r":
            return ("shift_r",)
        if self.key == "alt_l":
            return ("ctrl_l",)
        return ("shift_l", "ctrl_r") if self.key == "shift_r" else ("shift_l", "shift_r")

    def press(self, key):
        key = KEY_ALIASES.get(key, key)
        if key in self.instruction_keys():
            was_held = bool(self.modifiers)
            self.modifiers.add(key)
            if not was_held:
                self.emit(("instruction", True))
        if key == "esc":
            self.reset()
            self.emit(("cancel", None))
        elif key == self.key and not self.down:
            self.down = True
            now = self.clock()
            self.pressed_at = now
            if self.trigger == "toggle":
                self.emit(("toggle", self.foreground()))
            elif self.latched:
                self.reset()
                self.skip_release = True
                self.emit(("stop", None))
            elif self.pending_stop and now - self.released_at <= 0.9:
                self.pending_stop = False
                self.latched = True
                self.skip_release = True
                self.emit(("lock", None))
            else:
                self.pending_stop = False
                self.emit(("start", self.foreground()))

    def release(self, key):
        key = KEY_ALIASES.get(key, key)
        if key in self.modifiers:
            self.modifiers.remove(key)
            if not self.modifiers:
                self.emit(("instruction", False))
        if key != self.key or not self.down:
            return
        self.down = False
        if self.skip_release:
            self.skip_release = False
        elif self.trigger == "both":
            if self.clock() - self.pressed_at <= 0.45:
                self.latched = True
                self.emit(("lock", None))
            else:
                self.emit(("stop", None))
        elif self.trigger == "hold":
            self.released_at = self.clock()
            if self.double_tap and self.released_at - self.pressed_at <= 0.45:
                self.pending_stop = True
                self.emit(("defer_stop", None))
            else:
                self.emit(("stop", None))


def transcribe(model, audio, language, vocabulary):
    import numpy as np

    peak = float(np.max(np.abs(audio), initial=0))
    if len(audio) < SAMPLE_RATE * 0.3 or peak < 0.002:
        return ""
    if peak < 0.1:
        audio = audio * min(10.0, 0.1 / peak)
    segments, _ = model.transcribe(
        audio, language=None if language == "auto" else language,
        initial_prompt=vocabulary or None, vad_filter=True,
        beam_size=5, condition_on_previous_text=False,
    )
    text = " ".join(segment.text.strip() for segment in segments if segment.text.strip())
    words = text.casefold().split()
    if len(words) >= 20 and len(set(words)) < len(words) / 5:
        return ""
    return text


def deliver(root, desktop, keyboard, controller, job, text, clipboard=None):
    if job.cancelled.is_set() or not text:
        return False
    if clipboard is not None:
        return clipboard.paste(text, job.target, desktop, keyboard, controller)
    # Kept for embedders; the desktop app always uses the rich-format transaction.
    root.clipboard_clear()
    root.clipboard_append(text)
    if not desktop.can_paste(job.target):
        return False
    with controller.pressed(keyboard.Key.ctrl):
        controller.press("v")
        controller.release("v")
    return True


def options_settings(options):
    if isinstance(options, Settings):
        return dataclasses.replace(options)
    names = {item.name for item in dataclasses.fields(Settings)}
    return Settings(**{key: value for key, value in vars(options).items()
                       if key in names and value is not None})


class Worker:
    def __init__(self, options, events, store=None):
        self.options = options_settings(options)
        self.events, self.store = events, store
        self.commands = queue.Queue()
        self.capture = None
        self.active_job = None
        self.rewriter = Rewriter(lambda text: self.events.put(("phase", self.active_job, text)))
        self.thread = threading.Thread(target=self.run, name="Kaho inference", daemon=True)

    def decode(self, model, audio, job, vocabulary):
        import numpy as np

        settings = job.settings or self.options
        if job.cancelled.is_set():
            return ""
        if settings.stt_backend != "local" and not settings.offline and len(audio) >= SAMPLE_RATE * 0.3 and (
                float(np.max(np.abs(audio), initial=0)) >= 0.002):
            try:
                self.events.put(("phase", job, "Transcribing with the selected cloud provider..."))
                return CloudClient(settings, "stt").transcribe(
                    audio, SAMPLE_RATE, settings.language, [value.strip() for value in vocabulary.split(",") if value])
            except Exception:  # noqa: BLE001 - never expose provider response bodies or credentials
                job.warning = "Cloud transcription unavailable; used the local speech model."
                self.events.put(("phase", job, "Cloud unavailable. Transcribing locally..."))
        return transcribe(model, audio, settings.language, vocabulary)

    def process_audio(self, model, audio, job):
        settings = job.settings or self.options
        context = job.context.take() if job.context else {}
        job.context = None
        if context.get("protected"):
            raise RuntimeError("Protected field or focus changed; nothing will be pasted.")
        selection = job.selection if job.selection_only else context.get("selection") if job.target else ""
        job.selection = selection or ""
        terms = [*job.dictionary, *screen_terms(context.get("texts", []), job.dictionary)]
        vocabulary = ", ".join([*terms, settings.vocabulary]).strip(", ")
        message, instruction = split_audio(audio, job.spans)
        if len(instruction):
            job.instruction = self.decode(model, instruction, job, ", ".join(job.dictionary))
        if job.spans and not job.instruction:
            job.warning = "Instruction not understood; no spoken edit was applied."
        if job.cancelled.is_set():
            return ""
        # Preview boundaries can cut words in half. Decode the complete message
        # once at release rather than committing a truncated preview hallucination.
        text = self.decode(model, message, job, vocabulary)
        text = respell(text, job.dictionary)
        if job.cancelled.is_set():
            return ""
        if job.instruction and not text:
            if selection is None:
                self.events.put(("selection_needed", job, ""))
                return None
            if not selection:
                raise RuntimeError("Select text to edit before recording an instruction.")
            text = job.selection
        if text and (job.instruction or settings.rewrite != "off"):
            self.events.put(("phase", job, "Rewriting..."))
            text = self.rewrite(text, job)
        return text

    def rewrite(self, text, job):
        result = self.rewriter.rewrite(text, job.settings or self.options, job.instruction, job.cancelled)
        job.warning = " ".join(message for message in (job.warning, self.rewriter.warning) if message)
        return result

    def preview(self, model, job):
        if not self.capture or job.spans or job.instruction_start is not None:
            self.events.put(("preview", job, ""))
            return
        end = self.capture.count.value
        if end - job.preview_end < SAMPLE_RATE * 12:
            self.events.put(("preview", job, ""))
            return
        # Published ranges are append-only; the producer never overwrites these samples.
        audio = self.capture.snapshot(max(0, job.preview_end - SAMPLE_RATE), end)
        text = transcribe(model, audio, job.settings.language, ", ".join(job.dictionary))
        if not job.cancelled.is_set() and not job.stop_requested.is_set():
            job.parts.append(text)
            job.preview_end = end
        preview = ""
        for part in job.parts:
            preview = join_text(preview, part)
        self.events.put(("preview", job, preview))

    def request_stop(self, job):
        if job is self.active_job and self.capture:
            self.capture.request_stop()

    def cleanup(self):
        if self.capture:
            self.capture.close()
            self.capture = None
        if self.active_job and self.active_job.context:
            self.active_job.context.close()
            self.active_job.context = None

    def run(self):
        try:
            model, self.speech_engine = load_model(
                self.options, lambda message: self.events.put(("startup", None, message)))
        except Exception as error:  # noqa: BLE001 - dependency/download failures reach the UI
            self.events.put(("load_error", None, str(error) if isinstance(error, RuntimeError)
                             else type(error).__name__))
            return
        privacy = ("cloud transcription enabled; audio goes to your selected provider."
                   if self.options.stt_backend != "local" and not self.options.offline
                   else "audio stays on this PC.")
        self.events.put(("ready", None, f"Ready to dictate. {self.speech_engine}; {privacy}"))
        while True:
            command, job = self.commands.get()
            try:
                if command == "quit":
                    self.cleanup()
                    self.rewriter.close()
                    close = getattr(model, "close", None)
                    if close:
                        close()
                    return
                if command == "start":
                    self.active_job = job
                    job.settings = job.settings or dataclasses.replace(self.options)
                    if job.cancelled.is_set() or job.stop_requested.is_set():
                        continue
                    if self.store:
                        job.dictionary = self.store.dictionary()
                        if job.target and not job.selection_only:
                            job.context = ContextReader(job.target, job.settings.screen_words)
                    self.capture = Capture(job.settings.device)
                    self.capture.start()
                    if job.stop_requested.is_set():
                        self.capture.request_stop()
                    self.events.put(("recording", job, ""))
                elif command == "preview" and job is self.active_job:
                    self.preview(model, job)
                elif command == "stop" and job is self.active_job:
                    audio = self.capture.stop() if self.capture else None
                    self.capture = None
                    text = ""
                    if not job.cancelled.is_set() and audio is not None:
                        if job.stop_frame is not None:
                            audio = audio[:job.stop_frame]
                        text = self.process_audio(model, audio, job)
                    if job.context:
                        job.context.close()
                        job.context = None
                    if text is not None:
                        self.events.put(("result", job, text))
                        self.active_job = None
                elif command == "edit" and job is self.active_job:
                    text = self.rewrite(job.selection, job)
                    self.events.put(("result", job, text))
                    self.active_job = None
            except Exception as error:  # noqa: BLE001 - isolate recordings, never log content/credentials
                self.events.put(("error", job, str(error) if isinstance(error, RuntimeError)
                                 else type(error).__name__))
                try:
                    self.cleanup()
                except RuntimeError:
                    close = getattr(model, "close", None)
                    if close:
                        close()
                    self.events.put(("error", job, "Microphone cleanup failed. Restart Kaho."))
                    return
                self.active_job = None


class App:
    def __init__(self, root, options, store=None):
        from pynput import keyboard, mouse

        from windows_ui import UI

        self.root, self.options = root, options
        self.settings = options_settings(options)
        self.store = store or Store(getattr(options, "data_dir", None))
        self.keyboard, self.controller = keyboard, keyboard.Controller()
        self.desktop = WindowsDesktop()
        self.events, self.keys = queue.Queue(), queue.Queue()
        self.state, self.job, self.last_text = "loading", None, ""
        self.closed, self.restart_requested, self.preview_pending = False, False, False
        self.startup_error = ""
        self.clipboard = Clipboard(root, lambda text: self.status.set(text))
        self.ui = UI(self)
        self.status = self.ui.status
        self.hotkey = Hotkey(self.settings.hotkey, self.settings.trigger, self.keys.put,
                             self.desktop.foreground, double_tap=True)
        self.selection_gesture = SelectionGesture(time.monotonic, self.desktop.foreground, self.keys.put)
        self.selection_probe = None
        self.listener = keyboard.Listener(
            on_press=lambda key: self.keys.put(("key_down", getattr(key, "name", None) or str(key))),
            on_release=lambda key: self.keys.put(("key_up", getattr(key, "name", None) or str(key))),
        )
        self.mouse_listener = mouse.Listener(
            on_click=lambda _x, _y, button, pressed: self.keys.put(
                ("key_down" if pressed else "key_up", f"mouse:{button}")),
            on_scroll=lambda *_args: self.keys.put(("selection_cancel", None)),
        )
        self.keyboard_unavailable = False
        try:
            self.listener.start()
            self.mouse_listener.start()
        except Exception:  # noqa: BLE001 - global hooks are optional for button-based recording
            self.keyboard_unavailable = True
            self.status.set("Keyboard shortcut unavailable. Use the recording buttons.")
        self.worker = Worker(self.settings, self.events, self.store)
        self.worker.thread.start()
        self.next_update = time.monotonic() + 30
        root.after(30, self.poll)
        self.store.log("Application started.")

    def copy_last(self):
        if self.last_text:
            self.clipboard.restore_pending()
            self.clipboard.write(self.last_text)
            self.status.set("Copied. Paste with Ctrl+V.")

    def frame(self):
        capture = self.worker.capture
        return capture.count.value if capture else 0

    def toggle_recording(self):
        if self.state == "ready":
            # A button click has no external destination. Keep the result in the
            # app for explicit copying rather than guessing where to paste.
            self.start(0)
        elif self.state == "recording":
            self.stop()

    def start(self, target, selection=None):
        if self.state != "ready":
            return
        # Our editor renders the result itself; injecting a paste would insert it twice.
        if self.desktop.owns_window(target):
            target = 0
        self.job = Job(target, settings=dataclasses.replace(self.settings))
        if selection:
            self.job.selection_only = True
            self.job.selection = selection["selection"]
            self.job.copy_only = not selection.get("editable", False)
            self.job.mark_instruction(True, 0)
        if self.desktop.instruction_held(self.settings.hotkey):
            self.job.mark_instruction(True, 0)
        self.state, self.preview_pending = "recording", False
        self.status.set("Opening microphone; wait for Recording before speaking...")
        self.worker.commands.put(("start", self.job))
        if target:
            self.ui.show_overlay()
        else:
            self.ui.hide_overlay()
        self.root.after(MAX_SECONDS * 1000, lambda job=self.job: self.stop_if_current(job))

    def close_selection_probe(self):
        if self.selection_probe:
            self.selection_probe[0].close()
            self.selection_probe = None

    def poll_selection(self):
        gesture = self.selection_gesture
        gesture.key = "ctrl_r" if self.settings.hotkey == "shift_r" else "shift_r"
        gesture.tick(self.state == "ready" and self.settings.hotkey != "none")
        if not self.selection_probe:
            return
        reader, target, deadline = self.selection_probe
        if (not gesture.active or self.desktop.foreground() != target or self.state != "ready"
                or not self.desktop.selection_held(gesture.key)):
            self.close_selection_probe()
            return
        if not reader.connection.poll(0) and time.monotonic() < deadline:
            return
        context = reader.take()
        self.selection_probe = None
        if context.get("protected") or not context.get("selection"):
            return
        self.start(target, selection=context)

    def stop_if_current(self, job):
        if self.job is job:
            self.stop()

    def stop(self):
        if self.state != "recording":
            return
        self.job.stop_frame = self.frame()
        self.job.stop_requested.set()
        self.worker.request_stop(self.job)
        self.job.mark_instruction(False, self.job.stop_frame)
        self.state = "working"
        self.status.set("Transcribing locally...")
        self.worker.commands.put(("stop", self.job))

    def cancel(self):
        if self.state not in ("recording", "working"):
            return
        self.job.cancelled.set()
        self.hotkey.reset()
        self.stop()
        self.status.set("Cancelling; no text will be copied or pasted.")

    def deferred_stop(self, job):
        if self.job is job and self.hotkey.pending_stop:
            self.hotkey.pending_stop = False
            self.stop()

    def selection_ready(self, job, selection):
        if job is not self.job or job.result_completed:
            return
        job.selection = selection
        self.worker.commands.put(("edit", job))

    def on_result(self, job, text, error=False, paste_deadline=None):
        if self.closed or job is not self.job or job.result_completed:
            return
        blocked = ""
        if job.copy_only:
            blocked = "Selected text is read-only or editability is unknown."
        if text and job.target and not blocked and not error and not job.cancelled.is_set():
            if self.desktop.foreground() != job.target:
                blocked = "Destination lost focus."
            elif not self.desktop.can_paste(job.target):
                now = time.monotonic()
                if paste_deadline is None:
                    paste_deadline = now + 1.0
                if now < paste_deadline:
                    self.state = "working"
                    self.status.set("Release Shift/Ctrl/Alt/Windows to paste. Waiting up to one second...")
                    self.root.after(50, lambda: self.on_result(job, text, error, paste_deadline))
                    return
                blocked = "Modifier key still held."
        # Claim completion before clipboard/key injection: it can partially succeed
        # even when it raises, so a replay must never retry this recording's paste.
        job.result_completed = True
        self.state = "ready"
        self.hotkey.reset()
        if job.cancelled.is_set():
            self.status.set("Cancelled. Ready.")
        elif error:
            self.status.set(f"Error: {text}. Ready to retry.")
            self.store.log("Recording failed.")
        elif not text:
            self.status.set("No speech/selection detected. Check microphone volume or RDP audio redirection.")
        else:
            self.last_text = text
            try:
                if job.target:
                    if blocked:
                        self.clipboard.restore_pending()
                        # Keep the same unsupported-format guard as immediate auto-paste.
                        self.clipboard.snapshot()
                        self.clipboard.write(text)
                        self.status.set(f"{blocked} Copied; paste manually in your destination.")
                    else:
                        pasted = deliver(self.root, self.desktop, self.keyboard, self.controller,
                                         job, text, self.clipboard)
                        self.status.set("Pasted. Ready." if pasted else
                                        "Focus/modifier changed. Copied; paste manually in your destination.")
                else:
                    self.status.set("Your transcript is ready. Copy it whenever you like.")
            except Exception:  # noqa: BLE001 - preserve words without leaking desktop data into logs
                self.status.set("Paste failed. Use Copy last transcript.")
            if job.settings and job.settings.history_enabled:
                try:
                    self.store.append_history(text)
                except OSError:
                    self.status.set("Transcript available, but history could not be saved.")
            self.store.log("Dictation completed.")
        if job.warning and not error and not job.cancelled.is_set():
            self.status.set(f"{self.status.get()} {job.warning}")
            self.store.log(job.warning)
        self.ui.update_overlay(self.status.get())
        self.root.after(2000, lambda: self.ui.hide_overlay() if self.state == "ready" else None)

    def on_key(self, action, target):
        if action in ("key_down", "key_up"):
            key = KEY_ALIASES.get(target, target)
            if action == "key_down":
                self.selection_gesture.press(key)
                self.hotkey.press(key)
            else:
                self.selection_gesture.release(key)
                self.hotkey.release(key)
        elif action == "selection_prepare":
            if (self.state == "ready" and self.selection_gesture.active
                    and self.mouse_listener.is_alive() and self.listener.is_alive()
                    and self.desktop.selection_held(self.selection_gesture.key)
                    and not self.desktop.owns_window(target)):
                self.close_selection_probe()
                try:
                    self.selection_probe = (ContextReader(target, False), target, time.monotonic() + 1.5)
                except (OSError, RuntimeError):
                    self.status.set("Selection could not be read. Use the hotkey and instruction key instead.")
        elif action in ("selection_stop", "selection_cancel"):
            self.close_selection_probe()
            if action == "selection_cancel":
                self.selection_gesture.pending = None
                self.selection_gesture.active = False
            if self.job and self.job.selection_only:
                self.stop() if action == "selection_stop" else self.cancel()
        elif action == "callback":
            target()
        elif action == "cancel":
            self.cancel()
        elif action == "stop" or (action == "toggle" and self.state == "recording"):
            self.stop()
        elif action in ("start", "toggle"):
            self.start(target)
        elif action == "defer_stop":
            self.root.after(900, lambda job=self.job: self.deferred_stop(job))
        elif action == "lock":
            if self.state == "recording":
                self.status.set("Recording hands-free. Tap the hotkey to stop.")
            else:
                self.hotkey.reset()
        elif action == "instruction" and self.state == "recording":
            self.job.mark_instruction(target, self.frame())
        elif action == "copy_text":
            self.clipboard.restore_pending()
            self.clipboard.write(target)
        elif action == "ui":
            if target == "quit":
                self.close()
            elif target == "restart":
                self.restart()
            elif target == "copy":
                self.copy_last()
            else:
                getattr(self.ui, target)()
        elif action == "update" and self.state == "ready":
            self.ui.offer_update(target)

    def poll(self):
        if self.closed:
            return
        if hasattr(self, "selection_gesture"):
            self.poll_selection()
        while not self.keys.empty():
            self.on_key(*self.keys.get_nowait())
            if self.closed:
                return
        while not self.events.empty():
            kind, job, value = self.events.get_nowait()
            if kind == "startup":
                if self.state == "loading":
                    self.status.set(value)
            elif kind == "ready":
                self.state = "ready"
                self.status.set(self.store.warning or value or "Ready. Audio stays on this PC.")
            elif kind == "load_error":
                self.state = "error"
                self.startup_error = f"Model could not load ({value}). Check network/cache and restart."
                self.status.set(self.startup_error)
            elif job is self.job:
                if kind == "recording" and self.state == "recording":
                    self.status.set("Recording...")
                elif kind == "phase":
                    self.status.set(value)
                elif kind == "preview":
                    self.preview_pending = False
                    if value:
                        self.ui.update_overlay(self.status.get(), preview=value)
                elif kind == "selection_needed":
                    if not job.target:
                        self.selection_ready(job, "")
                        continue
                    self.status.set("Reading selected text...")
                    try:
                        self.clipboard.copy_selection(
                            job.target, self.desktop, self.keyboard, self.controller,
                            lambda selection, job=job: self.selection_ready(job, selection),
                        )
                    except Exception:  # noqa: BLE001 - unsupported/locked clipboard must not wedge the job
                        self.selection_ready(job, "")
                elif kind in ("result", "error"):
                    self.on_result(job, value, kind == "error")
        if self.state == "recording":
            capture = self.worker.capture
            if capture and capture.ready:
                frames = self.frame()
                level = capture.level()
                self.job.peak = max(self.job.peak, level)
                instruction = self.job.instruction_start is not None
                recording_status = (
                    "Microphone signal is very low. Check input volume / RDP audio redirection."
                    if frames >= SAMPLE_RATE * 3 and self.job.peak < 0.002 else
                    f"{'Instruction' if instruction else 'Recording'} {frames / SAMPLE_RATE:.1f}s"
                    + (" - hands-free" if self.hotkey.latched else "")
                )
                self.ui.update_overlay(
                    recording_status, level,
                    elapsed=frames / SAMPLE_RATE, instruction=instruction,
                )
                if frames >= SAMPLE_RATE * 15 and frames - self.job.preview_end >= SAMPLE_RATE * 12 and (
                        not self.preview_pending and not self.job.spans and not instruction):
                    self.preview_pending = True
                    self.worker.commands.put(("preview", self.job))
                if not capture.process.is_alive():
                    self.stop()
            elif capture:
                self.ui.update_overlay("Opening microphone...")
        elif self.state == "working":
            self.ui.update_overlay(self.status.get())
        # Accept the old launch signal too, but always restore the recording window.
        for name in ("show-window", "show-history"):
            request = self.store.directory / name
            if request.exists():
                request.unlink(missing_ok=True)
                self.ui.show()
        if time.monotonic() >= self.next_update:
            self.next_update = time.monotonic() + 86400
            if self.settings.check_updates and not self.settings.offline:
                self.ui.check_updates(automatic=True)
        if not self.listener.is_alive() and not getattr(self, "keyboard_unavailable", False):
            self.keyboard_unavailable = True
            self.hotkey.reset()
            if self.state == "recording" and self.job.target:
                self.cancel()
            self.status.set("Keyboard shortcut unavailable. Use Start/Stop and Copy in this window.")
        self.root.after(30, self.poll)

    def restart(self):
        self.restart_requested = True
        self.close()

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.job:
            self.job.cancelled.set()
            self.job.stop_requested.set()
            self.worker.request_stop(self.job)
        self.listener.stop()
        self.mouse_listener.stop()
        self.close_selection_probe()
        self.worker.commands.put(("quit", None))
        self.clipboard.restore_pending()
        self.ui.close()
        self.status.set("Closing; waiting for the current model operation to stop...")
        self.finish_close()

    def finish_close(self):
        if self.worker.thread.is_alive():
            self.root.after(100, self.finish_close)
        else:
            self.root.destroy()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, argument_default=argparse.SUPPRESS)
    parser.add_argument("--model", help="Whisper model name or local folder")
    parser.add_argument("--speech-engine", choices=SPEECH_ENGINES,
                        help="auto: native whisper.cpp on ARM64; CTranslate2 on Intel/AMD")
    parser.add_argument("--language", help="Language code (en, hi, etc.) or auto")
    parser.add_argument("--hotkey", choices=HOTKEYS)
    parser.add_argument("--trigger", choices=("hold", "toggle", "both"))
    parser.add_argument("--device", type=int, help="Input device index")
    parser.add_argument("--list-devices", action="store_true")
    parser.add_argument("--offline", action="store_true", help="No network requests; cached models only")
    parser.add_argument("--vocabulary", help="Names/jargon as a transcription prompt")
    parser.add_argument("--rewrite", choices=MODES)
    parser.add_argument("--data-dir", help="Separate settings/history directory")
    parser.add_argument("--self-test", metavar="REPORT",
                        help="Write a distribution smoke-test report without recording or desktop input")
    return parser.parse_args(argv)


def main():
    options = parse_args()
    if sys.platform != "win32":
        raise SystemExit("Use kaho.py on macOS. This entry point requires Windows.")
    if getattr(options, "self_test", None):
        from windows_smoke import run_self_test

        raise SystemExit(run_self_test(options.self_test))
    if getattr(options, "list_devices", False):
        import sounddevice as sd

        print(sd.query_devices())
        return
    import tkinter as tk

    store = Store(getattr(options, "data_dir", None))
    settings = store.load()
    for key, value in vars(options).items():
        if hasattr(settings, key):
            setattr(settings, key, value)
    settings.validate()
    instance = Instance(store.directory)
    if not instance.acquire():
        return
    app = None
    try:
        root = tk.Tk()
        app = App(root, settings, store)
        root.mainloop()
    finally:
        if app and not app.closed:
            app.close()
        instance.close()
    if app and app.restart_requested:
        command = [sys.executable, *sys.argv[1:]] if getattr(sys, "frozen", False) else [sys.executable, *sys.argv]
        subprocess.Popen(command)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
