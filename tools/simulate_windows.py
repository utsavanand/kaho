"""Opt-in Windows desktop simulation using synthetic speech and real offline models.

Run from the checkout: .venv\\Scripts\\python.exe tools\\simulate_windows.py
Normally uses a dedicated test window and clipboard, then restores the clipboard.
The --audio-only and --instruction-only checks use neither the desktop nor the clipboard.
No microphone is opened; no private text or cloud model is used.
"""

import argparse
import contextlib
import dataclasses
import json
import multiprocessing
import queue
import struct
import sys
import tempfile
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np

import kaho_windows as kaho
from windows_capture import SAMPLE_RATE, Capture
from windows_features import Settings, Store


def target_window(connection):
    import win32con
    import win32gui

    parent = win32gui.CreateWindowEx(0, "STATIC", "Kaho synthetic test - disposable",
                                    win32con.WS_OVERLAPPEDWINDOW | win32con.WS_VISIBLE,
                                    100, 100, 650, 400, 0, 0, 0, None)
    edit = win32gui.CreateWindowEx(
        win32con.WS_EX_CLIENTEDGE, "EDIT", "",
        win32con.WS_CHILD | win32con.WS_VISIBLE | win32con.ES_MULTILINE |
        win32con.ES_AUTOVSCROLL | win32con.WS_VSCROLL, 10, 10, 610, 340, parent, 0, 0, None,
    )
    connection.send((parent, edit))
    try:
        while True:
            win32gui.PumpWaitingMessages()
            if connection.poll(0.01):
                try:
                    command, value = connection.recv()
                except EOFError:
                    break
                if command == "quit":
                    break
                if command == "set":
                    win32gui.SetWindowText(edit, value)
                elif command == "select":
                    win32gui.SendMessage(edit, win32con.EM_SETSEL, 0, -1)
                elif command == "focus":
                    win32gui.SetFocus(edit)
                elif command == "paste":
                    win32gui.SendMessage(edit, win32con.WM_PASTE, 0, 0)
                elif command == "copy":
                    win32gui.SendMessage(edit, win32con.WM_COPY, 0, 0)
                elif command == "get":
                    connection.send(win32gui.GetWindowText(edit))
    finally:
        win32gui.DestroyWindow(parent)
        connection.close()


def replay(connection, samples, count, filename):
    with wave.open(filename, "rb") as file:
        assert file.getframerate() == SAMPLE_RATE and file.getsampwidth() == 2 and file.getnchannels() == 1
        audio = np.frombuffer(file.readframes(file.getnframes()), dtype="<i2").astype(np.float32) / 32768
    output = np.frombuffer(samples, dtype=np.float32)
    connection.send(("started", ""))
    offset = 0
    while True:
        if connection.poll(0.01):
            connection.recv()
            break
        if offset < len(audio):
            end = min(offset + 1600, len(audio))
            output[offset:end] = audio[offset:end]
            count.value = end
            offset = end
    connection.close()


class ReplayCapture(Capture):
    def __init__(self, filename):
        super().__init__()
        context = multiprocessing.get_context("spawn")
        self.process = context.Process(target=replay,
                                       args=(self.child, self.samples, self.count, filename), daemon=True)


def make_speech(directory, name, text):
    import win32com.client

    path = directory / f"{name}.wav"
    voice = win32com.client.Dispatch("SAPI.SpVoice")
    voice.AllowAudioOutputFormatChangesOnNextSet = False
    stream = win32com.client.Dispatch("SAPI.SpFileStream")
    stream.Format.Type = 18  # SAFT16kHz16BitMono
    stream.Open(str(path), 3, False)
    try:
        voice.AudioOutputStream = stream
        voice.Speak(text)
    finally:
        stream.Close()
    with wave.open(str(path), "rb") as file:
        if (file.getframerate(), file.getsampwidth(), file.getnchannels()) != (SAMPLE_RATE, 2, 1):
            raise RuntimeError("Synthetic voice did not produce 16 kHz, 16-bit mono audio.")
        audio = np.frombuffer(file.readframes(file.getnframes()), dtype="<i2").copy()
    return audio


def write_audio(path, audio):
    with wave.open(str(path), "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(SAMPLE_RATE)
        file.writeframes(np.asarray(audio, dtype="<i2").tobytes())


def simulate_audio():
    import pythoncom
    from faster_whisper import WhisperModel

    pythoncom.CoInitialize()
    try:
        model = WhisperModel("base", device="cpu", compute_type="int8", local_files_only=True)
        with tempfile.TemporaryDirectory(prefix="kaho-audio-simulation-") as directory:
            audio = make_speech(Path(directory), "quiet-speech",
                                "The meeting is on Thursday at three. Please bring the report.")
            audio = audio.astype(np.float32) / 32768
            for peak in (0.2, 0.01, 0.003):
                scaled = audio * (peak / np.max(np.abs(audio)))
                text = kaho.transcribe(model, scaled, "en", "")
                assert all(word in text.casefold() for word in ("meeting", "thursday", "report")), text
                print(f"PASS: synthetic speech at peak {peak}: {text}", flush=True)
            noise = np.random.default_rng(17).uniform(-0.005, 0.005, SAMPLE_RATE * 5).astype(np.float32)
            for label, samples in (("silence", np.zeros(SAMPLE_RATE * 5, dtype=np.float32)),
                                   ("quiet background noise", noise)):
                text = kaho.transcribe(model, samples, "en", "")
                assert not text, f"{label}: unexpected words {text!r}"
                print(f"PASS: {label} produces no transcript", flush=True)
        print("5 audio-only checks passed; no microphone, clipboard or keyboard input used.", flush=True)
    finally:
        pythoncom.CoUninitialize()


def simulate_instructions():
    import pythoncom
    from faster_whisper import WhisperModel

    pythoncom.CoInitialize()
    worker = kaho.Worker(Settings(offline=True, rewrite="off", hotkey="alt_r", trigger="both"),
                         queue.Queue())
    try:
        model = WhisperModel("base", device="cpu", compute_type="int8", local_files_only=True)
        with tempfile.TemporaryDirectory(prefix="kaho-instruction-simulation-") as directory:
            clips = [make_speech(Path(directory), name, text) for name, text in (
                ("before", "Hi Alex. The draft is not ready yet. I need another day to finish it."),
                ("instruction", ("This is for my colleague. Rewrite it in a candid friendly tone, "
                                 "in two paragraphs. Use the word honestly in the first paragraph.")),
                ("after", "I will send it by Friday. Please let me know if that causes any problems."),
            )]
            app = kaho.App.__new__(kaho.App)
            app.settings, app.worker = worker.options, worker
            app.root, app.status, app.ui, app.desktop = (mock.Mock() for _ in range(4))
            app.desktop.owns_window.return_value = False
            app.desktop.instruction_held.return_value = False
            app.state, app.job = "ready", None
            app.hotkey = kaho.Hotkey("alt_r", "both", lambda event: app.on_key(*event),
                                   lambda: 123, clock=lambda: 0.0)
            app.hotkey.press("alt_gr")
            app.hotkey.release("alt_r")
            worker.capture = SimpleNamespace(count=SimpleNamespace(value=0))
            for index, clip in enumerate(clips):
                if index == 1:
                    app.hotkey.press("shift_r")
                worker.capture.count.value += len(clip)
                if index == 1:
                    app.hotkey.release("shift_r")
                    assert app.state == "recording" and app.job.instruction_start is None
            app.hotkey.press("alt_r")
            app.hotkey.release("alt_gr")
            assert app.job.spans == [(len(clips[0]), len(clips[0]) + len(clips[1]))]
            assert [worker.commands.get_nowait()[0] for _ in range(2)] == ["start", "stop"]
            assert worker.commands.empty()
            print("PASS: Right Alt starts/stops once; Right Shift marks a prompt and resumes dictation.",
                  flush=True)
            audio = np.concatenate(clips).astype(np.float32) / 32768
            text = worker.process_audio(model, audio, app.job)
            assert all(word in app.job.instruction.casefold() for word in ("colleague", "paragraph", "honestly"))
            print(f"PASS: instruction decoded separately: {app.job.instruction}", flush=True)
            assert worker.rewriter.model is not None, "Local rewrite model was not used."
            paragraphs = [part.strip() for part in text.split("\n") if part.strip()]
            assert len(paragraphs) == 2 and "honestly" in paragraphs[0].casefold(), text
            assert all(word in text.casefold() for word in ("draft", "friday")), text
            assert not any(word in text.casefold() for word in ("rewrite", "paragraph")), text
            print(f"PASS: Rewrite Off still applies the prompt to speech before and after it:\n{text}", flush=True)
        print("3 instruction-only checks passed; no microphone, clipboard or native keyboard input used.",
              flush=True)
    finally:
        if worker.rewriter.model is not None:
            worker.rewriter.model.close()
        pythoncom.CoUninitialize()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--headless", action="store_true",
                        help="Simulate input/focus on a locked desktop; does not validate global input.")
    parser.add_argument("--clipboard-only", action="store_true",
                        help="Stress native clipboard restoration without running speech inference.")
    parser.add_argument("--audio-only", action="store_true",
                        help="Check quiet synthetic speech with real offline Whisper; no desktop or clipboard use.")
    parser.add_argument("--instruction-only", action="store_true",
                        help="Check dictation/prompt/resume with real offline Whisper and Qwen; no desktop input.")
    options = parser.parse_args()
    if sys.platform != "win32":
        raise SystemExit("This simulation requires an interactive Windows desktop.")
    if options.audio_only:
        simulate_audio()
        return
    if options.instruction_only:
        simulate_instructions()
        return
    import tkinter as tk

    import pythoncom
    import win32gui

    pythoncom.OleInitialize()
    if not options.headless:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        user32.OpenInputDesktop.restype = wintypes.HANDLE
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        desktop = user32.OpenInputDesktop(0, False, 1)
        if not desktop:
            raise SystemExit("Unlock the Windows desktop, or use --headless for simulated input/focus.")
        user32.CloseDesktop(desktop)
    print("MODE:", "simulated input/focus; real models/native target" if options.headless else
          "interactive global input; real models/native target", flush=True)
    results = []
    with tempfile.TemporaryDirectory(prefix="kaho-simulation-") as directory:
        directory = Path(directory)
        store = Store(directory / "profile")
        store.save_dictionary("PostgreSQL\nContoso\nKaho")
        root = tk.Tk()
        app = None
        process = None
        original = None
        saved = False
        own_sequence = None
        replay_path = directory / "replay.wav"
        synthetic_context = {}

        def pump(seconds=0.05):
            until = time.monotonic() + seconds
            while time.monotonic() < until:
                root.update()
                time.sleep(0.01)

        def wait(predicate, label, timeout=120):
            deadline = time.monotonic() + timeout
            while not predicate() and time.monotonic() < deadline:
                pump()
            if not predicate():
                raise AssertionError(f"Timed out: {label}; state={app.state}; status={app.status.get()}")

        def check(value, label):
            if not value:
                raise AssertionError(label)
            results.append(label)
            print("PASS:", label, flush=True)

        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe()
        process = context.Process(target=target_window, args=(child,), daemon=True)
        process.start()
        child.close()
        if not parent.poll(15):
            process.terminate()
            process.join()
            raise RuntimeError("Could not start disposable target window.")
        target, _edit = parent.recv()

        def focus(text="", select=False):
            import win32api
            import win32con

            parent.send(("set", text))
            synthetic_context.clear()
            synthetic_context.update({"selection": text if select else "", "texts": ["Contoso", "PostgreSQL"]})
            if select:
                parent.send(("select", None))
            # Windows restricts foreground changes by processes without recent input.
            if not options.headless:
                win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
                try:
                    win32gui.SetForegroundWindow(target)
                finally:
                    win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
            parent.send(("focus", None))
            pump(0.15)
            check(app.desktop.foreground() == target,
                  "Simulated target focus" if options.headless else "Controlled test window owns focus")

        def target_text():
            parent.send(("get", None))
            if not parent.poll(3):
                raise AssertionError("Target did not respond")
            return parent.recv()

        def dictate(audio, mode="off", instruction_boundary=None, selection="", toggle=False,
                    hands_free=False, streaming=False, copy_fallback=False):
            write_audio(replay_path, audio)
            app.settings = dataclasses.replace(app.settings, rewrite=mode)
            app.hotkey.trigger = "toggle" if toggle else "hold"
            focus(selection, select=bool(selection))
            if copy_fallback:
                synthetic_context["selection"] = None
            key = getattr(app.keyboard.Key, app.settings.hotkey)
            shift = app.keyboard.Key.shift_r
            previous_job = app.job
            if instruction_boundary == 0:
                app.controller.press(shift)
                pump()
            app.controller.press(key)
            if toggle or hands_free:
                app.controller.release(key)
            if hands_free:
                pump(0.1)
                app.controller.press(key)
                app.controller.release(key)
                pump(0.1)
                check(app.hotkey.latched, "Double-tap latches hands-free recording")
            wait(lambda: app.job is not previous_job and app.worker.capture is not None
                 and app.worker.capture.started, "capture startup")
            if instruction_boundary and instruction_boundary > 0:
                wait(lambda: app.frame() >= instruction_boundary, "instruction boundary")
                app.controller.press(shift)
            wait(lambda: app.frame() >= len(audio), "synthetic audio replay")
            if streaming:
                wait(lambda: bool(app.job.parts), "streaming preview")
                check(bool(app.job.parts), "Real streaming ASR preview while recording")
            # A normal hold, rather than a quick tap, must exceed the double-tap threshold.
            pump(0.5)
            released_at = time.monotonic()
            if toggle or hands_free:
                app.controller.press(key)
            app.controller.release(key)
            if instruction_boundary is not None:
                app.controller.release(shift)
            wait(lambda: app.state == "ready", "speech/rewrite/delivery", timeout=180)
            elapsed = time.monotonic() - released_at
            wait(lambda: app.clipboard.pending is None, "clipboard restoration timer", timeout=10)
            text = target_text()
            print("Synthetic result:", repr(text), "Status:", app.status.get(),
                  "Release-to-result:", round(elapsed, 2), "seconds", flush=True)
            check("failed" not in app.status.get().lower(), "Clipboard restored without native errors")
            restored = dict(app.clipboard.snapshot())
            assert_rich(restored)
            return text

        def assert_rich(restored):
            if (restored.get(app.clipboard.api.CF_UNICODETEXT) != "201920"
                    or restored.get(numeric_format) != b"201920"):
                raise AssertionError("Numeric clipboard data was not restored as data.")
            actual_rich = restored.get(rich_format)
            if actual_rich != rich_value:
                print("RTF mismatch metadata:", {
                    "present": actual_rich is not None,
                    "expected_length": len(rich_value),
                    "actual_length": len(actual_rich) if isinstance(actual_rich, (str, bytes)) else None,
                    "prefix_matches": isinstance(actual_rich, bytes) and actual_rich.startswith(rich_value),
                    "zero_padding_only": isinstance(actual_rich, bytes) and
                    actual_rich.rstrip(b"\0") == rich_value,
                    "pending_restore": app.clipboard.pending is not None,
                }, flush=True)
            check(restored.get(rich_format) == rich_value, "Rich and numeric clipboard survives automatic paste")

        try:
            context_reader = (mock.patch.object(kaho, "ContextReader", side_effect=lambda *_args:
                              SimpleNamespace(take=lambda: dict(synthetic_context), close=lambda: None))
                              if options.headless else contextlib.nullcontext())
            with context_reader, mock.patch.object(
                    kaho, "Capture", side_effect=lambda _device: ReplayCapture(str(replay_path))):
                app = kaho.App(root, Settings(offline=True, check_updates=False), store)
                if options.headless:
                    class TestController:
                        instruction = False
                        control = False

                        def press(self, key):
                            if key == app.keyboard.Key.ctrl:
                                self.control = True
                            elif self.control and key in ("c", "v"):
                                parent.send(("copy" if key == "c" else "paste", None))
                            else:
                                if key == app.keyboard.Key.shift_r:
                                    self.instruction = True
                                app.hotkey.press(getattr(key, "name", key))

                        def release(self, key):
                            if key == app.keyboard.Key.ctrl:
                                self.control = False
                            else:
                                if key == app.keyboard.Key.shift_r:
                                    self.instruction = False
                                app.hotkey.release(getattr(key, "name", key))

                        @contextlib.contextmanager
                        def pressed(self, key):
                            self.press(key)
                            try:
                                yield
                            finally:
                                self.release(key)

                    app.controller = TestController()
                    app.desktop.foreground = lambda: target
                    app.desktop.can_paste = lambda value: value == target and not app.controller.instruction
                    app.desktop.instruction_held = lambda _key: app.controller.instruction
                    app.hotkey.foreground = app.desktop.foreground
                original = app.clipboard.snapshot()
                saved = True
                original_write, original_restore = app.clipboard.write, app.clipboard.restore

                def tracked_write(text):
                    nonlocal own_sequence
                    if own_sequence is not None and app.clipboard.sequence() != own_sequence:
                        raise RuntimeError("Clipboard changed outside the simulation; preserving the newer copy.")
                    original_write(text)
                    own_sequence = app.clipboard.sequence()

                def tracked_restore(previous, sequence):
                    nonlocal own_sequence
                    observed = app.clipboard.sequence()
                    restored = original_restore(previous, sequence)
                    if restored:
                        own_sequence = app.clipboard.sequence()
                    else:
                        print(f"Clipboard restore skipped: expected sequence {sequence}, observed {observed}.",
                              flush=True)
                    return restored

                app.clipboard.write = tracked_write
                app.clipboard.restore = tracked_restore
                app.clipboard.write("201920")
                rich_format = app.clipboard.api.RegisterClipboardFormat("Rich Text Format")
                numeric_format = app.clipboard.api.RegisterClipboardFormat("Kaho synthetic numeric data")
                rich_value = b"{\\rtf1\\ansi Kaho simulation clipboard sentinel}"
                app.clipboard.api.OpenClipboard(root.winfo_id())
                try:
                    app.clipboard.api.SetClipboardData(rich_format, rich_value)
                    app.clipboard.set_data(numeric_format, b"201920")
                    dib = struct.pack("<IiiHHIIiiII", 40, 1, 1, 1, 24, 0, 4, 0, 0, 0, 0) + b"\x10\x20\x30\0"
                    app.clipboard.api.SetClipboardData(app.clipboard.api.CF_DIB, dib)
                finally:
                    app.clipboard.api.CloseClipboard()
                own_sequence = app.clipboard.sequence()
                sentinel = app.clipboard.snapshot()
                wait(lambda: app.state == "ready", "offline model startup")
                check(app.listener.is_alive(), "Global keyboard hook initialized")
                check(app.ui.tray is not None, "Windows tray icon")
                root.withdraw()

                if options.clipboard_only:
                    focus()
                    for _ in range(30):
                        app.clipboard.paste("Synthetic clipboard stress.", target,
                                            app.desktop, app.keyboard, app.controller)
                        wait(lambda: app.clipboard.pending is None, "clipboard stress restore", timeout=10)
                        assert_rich(dict(app.clipboard.snapshot()))
                    print(json.dumps({"passed": len(results), "checks": results}, indent=2), flush=True)
                    return

                greeting = make_speech(directory, "greeting",
                                       "Hello world. This is a local speech recognition test on Windows.")
                text = dictate(greeting)
                check("hello" in text.lower() and "windows" in text.lower(),
                      "Synthetic speech -> real offline ASR -> native paste")
                check(text == app.last_text, "Paste result matches final transcript")

                focus("Button recording must not paste here.")
                write_audio(replay_path, greeting)
                clipboard_before = app.clipboard.sequence()
                app.ui.record_button.invoke()
                wait(lambda: app.worker.capture is not None and app.worker.capture.ready,
                     "button recording capture")
                check(app.job.target == 0, "Record button has no external paste destination")
                wait(lambda: app.frame() >= len(greeting), "button audio replay")
                app.ui.record_button.invoke()
                wait(lambda: app.state == "ready", "button transcription")
                check("windows" in app.last_text.lower(), "Record button uses real offline speech recognition")
                check(app.ui.transcript.get("1.0", "end").strip() == app.last_text,
                      "Final transcript is displayed in the main window")
                check(target_text() == "Button recording must not paste here.",
                      "Record button never pastes into another window")
                check(app.clipboard.sequence() == clipboard_before,
                      "Button result leaves clipboard untouched until Copy")
                app.ui.copy_button.invoke()
                check(dict(app.clipboard.snapshot()).get(app.clipboard.api.CF_UNICODETEXT) == app.last_text,
                      "Copy button explicitly copies the displayed transcript")
                app.clipboard.restore(sentinel, own_sequence)

                text = dictate(greeting, toggle=True)
                check("windows" in text.lower(), "Second dictation and tap-to-toggle")
                app.hotkey.trigger = "hold"
                check("windows" in dictate(greeting, hands_free=True).lower(), "Hands-free native paste")

                clean = make_speech(directory, "clean",
                                    "Um, we should meet on Thursday, no wait Friday at three.")
                text = dictate(clean, mode="clean")
                check("friday" in text.lower() and "thursday" not in text.lower(),
                      "Real local cleanup resolves a spoken correction")

                steps = make_speech(directory, "steps",
                                    "First run the tests, then tag the release, then push the changes.")
                text = dictate(steps, mode="structured")
                check("1." in text and "2." in text and "\n" in text,
                      "Real structured rewrite creates numbered steps")

                concise = make_speech(directory, "concise",
                                      "Please check the login page on mobile, and do not change the desktop layout.")
                text = dictate(concise, mode="caveman")
                check("mobile" in text.lower() and "desktop" in text.lower() and
                      any(word in text.lower() for word in ("not", "don't", "unchanged", "preserve", "keep")),
                      "Real caveman rewrite preserves constraints")

                message = make_speech(directory, "message", "The meeting is on Thursday at three.")
                instruction = make_speech(directory, "instruction", "Change Thursday to Friday.")
                padding = np.zeros(8000, dtype=np.int16)
                combined = np.concatenate((message, padding, instruction))
                text = dictate(combined, instruction_boundary=len(message) + 2000)
                check("friday" in text.lower() and "change thursday" not in text.lower(),
                      "Shift spans separate message from spoken instruction")
                text = dictate(instruction, instruction_boundary=0,
                               selection="The meeting is on Thursday at three.")
                check("friday" in text.lower() and "thursday" not in text.lower(),
                      "Spoken instruction edits the selection in another process")
                if options.headless:
                    text = dictate(instruction, instruction_boundary=0,
                                   selection="The meeting is on Thursday at three.", copy_fallback=True)
                    check("friday" in text.lower(), "Native Ctrl+C fallback edits selection and restores clipboard")

                long_audio = make_speech(directory, "streaming",
                                         "We are planning a trip to the mountains next weekend. "
                                         "Please bring warm clothes and a bottle of water. "
                                         "The weather forecast predicts sunshine on Saturday and rain on Sunday. "
                                         "We will leave after breakfast and return before dinner. "
                                         "Remember to charge your phone and pack the camera. "
                                         "Finally, check the train schedule before buying any tickets.")
                check(len(long_audio) > SAMPLE_RATE * 15, "Long speech fixture exercises streaming threshold")
                text = dictate(long_audio, streaming=True)
                check("mountains" in text.lower() and "tickets" in text.lower(),
                      "Streaming final transcript retains beginning and end")
                check(dict(app.clipboard.snapshot()).get(app.clipboard.api.CF_DIB) == dib,
                      "Native bitmap clipboard preserved alongside rich text")

                focus("Cancellation sentinel")
                write_audio(replay_path, greeting)
                app.controller.press(getattr(app.keyboard.Key, app.settings.hotkey))
                wait(lambda: app.state == "recording", "cancel test startup")
                app.controller.press(app.keyboard.Key.esc)
                app.controller.release(app.keyboard.Key.esc)
                app.controller.release(getattr(app.keyboard.Key, app.settings.hotkey))
                wait(lambda: app.state == "ready", "cancel recovery")
                check(target_text() == "Cancellation sentinel", "Escape never pastes cancelled speech")

                with mock.patch.object(app.worker.rewriter, "cloud",
                                       side_effect=AssertionError("Offline mode attempted network")):
                    check("windows" in dictate(greeting).lower(), "Dictation recovers after cancellation")

                focus("Rewrite cancellation sentinel")
                write_audio(replay_path, long_audio)
                app.settings = dataclasses.replace(app.settings, rewrite="structured")
                app.controller.press(getattr(app.keyboard.Key, app.settings.hotkey))
                wait(lambda: app.frame() >= len(long_audio), "rewrite cancellation capture")
                pump(0.5)
                app.controller.release(getattr(app.keyboard.Key, app.settings.hotkey))
                wait(lambda: app.status.get() == "Rewriting locally...", "actual local rewrite started")
                app.controller.press(app.keyboard.Key.esc)
                app.controller.release(app.keyboard.Key.esc)
                wait(lambda: app.state == "ready", "cancel active inference")
                check(target_text() == "Rewrite cancellation sentinel",
                      "Escape during actual local rewriting prevents paste")

                focus("Microphone failure sentinel")
                failed_capture = mock.Mock()
                failed_capture.start.side_effect = RuntimeError("Synthetic microphone failure")
                with mock.patch.object(kaho, "Capture", return_value=failed_capture):
                    app.controller.press(getattr(app.keyboard.Key, app.settings.hotkey))
                    wait(lambda: app.status.get().startswith("Error:"), "microphone failure")
                    app.controller.release(getattr(app.keyboard.Key, app.settings.hotkey))
                    pump()
                check(target_text() == "Microphone failure sentinel",
                      "Microphone startup failure never pastes partial text")
                check("windows" in dictate(greeting).lower(), "Recovers from simulated microphone failure")

                focus("Focus-change sentinel")
                with mock.patch.object(app.desktop, "can_paste", return_value=False):
                    check(not app.clipboard.paste("Manual paste only.", target, app.desktop,
                                                 app.keyboard, app.controller),
                          "Focus guard rejects automatic paste")
                pump(0.1)
                check(target_text() == "Focus-change sentinel", "Focus change leaves target untouched")
                app.clipboard.restore(sentinel, own_sequence)

                focus()
                app.clipboard.paste("Temporary paste.", target, app.desktop, app.keyboard, app.controller)
                pump(0.1)
                app.clipboard.write("Later synthetic user copy.")
                pump(1.7)
                check(dict(app.clipboard.snapshot()).get(app.clipboard.api.CF_UNICODETEXT) ==
                      "Later synthetic user copy.", "Newer user copy wins over delayed restoration")
                app.clipboard.restore(sentinel, own_sequence)

                rows = store.history()
                check(len(rows) >= 7 and all("text" in row for row in rows), "Persistent transcript history")
                settings = dataclasses.replace(app.settings, language="en", hotkey="ctrl_r")
                store.save(settings)
                check(store.load() == settings, "Settings survive reload")
                check("Contoso" in store.dictionary(), "Persistent dictionary")
                for method in (app.ui.settings, app.ui.dictionary, app.ui.history, app.ui.diagnostics):
                    method()
                    pump(0.1)
                app.ui.tray.update_menu()
                check(app.listener.is_alive(), "Settings, dictionary, history and diagnostics windows")
                check(app.worker.rewriter.model is not None, "Actual local GGUF rewrite model was used")
                print(json.dumps({"passed": len(results), "checks": results}, indent=2), flush=True)
        finally:
            try:
                if app:
                    try:
                        for key in (getattr(app.keyboard.Key, app.settings.hotkey),
                                    app.keyboard.Key.shift_r, app.keyboard.Key.ctrl):
                            app.controller.release(key)
                        app.clipboard.restore_pending()
                        if saved and own_sequence is not None:
                            app.clipboard.restore(original, own_sequence)
                    finally:
                        app.close()
                        app.worker.thread.join(35)
                        if app.worker.thread.is_alive():
                            raise RuntimeError("Inference worker did not shut down.")
                        try:
                            root.destroy()
                        except tk.TclError:
                            pass
                else:
                    root.destroy()
            finally:
                if process:
                    if process.is_alive():
                        parent.send(("quit", None))
                        process.join(3)
                    if process.is_alive():
                        process.terminate()
                        process.join(3)
                    parent.close()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
