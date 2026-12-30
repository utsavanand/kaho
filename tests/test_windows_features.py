"""Parity regressions: data privacy, instruction routing, rewrite fallback and desktop state."""

import ctypes
import json
import os
import queue
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import cloud
import kaho_windows as windows
from windows_desktop import Clipboard, ClipboardReadError, Instance, _read_context
from windows_features import (
    Credentials,
    Rewriter,
    Settings,
    Store,
    join_text,
    lost_negation,
    respell,
    validate_endpoint,
)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = Store(self.directory.name)

    def test_roundtrip_settings_and_corrupt_file_recovery(self):
        settings = Settings(rewrite="structured", hotkey="ctrl_r", language="hi", offline=True)
        self.store.save(settings)
        self.assertEqual(self.store.load(), settings)
        (self.store.directory / "settings.json").write_text("{", encoding="utf-8")
        self.assertEqual(self.store.load(), Settings())
        self.assertIn("Invalid settings", self.store.warning)

    def test_left_alt_recording_roundtrips_through_cli_and_settings(self):
        for trigger in ("toggle", "both"):
            with self.subTest(trigger=trigger):
                settings = windows.options_settings(windows.parse_args(
                    ["--hotkey", "alt_l", "--trigger", trigger]))
                self.store.save(settings)
                self.assertEqual(self.store.load(), Settings(hotkey="alt_l", trigger=trigger))

    def test_wrong_setting_types_and_endpoints_are_rejected(self):
        for settings in (Settings(offline="false"), Settings(device=-1), Settings(hotkey="invalid"),
                         Settings(api_url="http://example.org/api"), Settings(appearance="invalid")):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                settings.validate()

    def test_function_key_profiles_migrate_without_losing_preferences(self):
        for hotkey in ("f8", "f9", "f10"):
            with self.subTest(hotkey=hotkey):
                (self.store.directory / "settings.json").write_text(json.dumps({
                    "hotkey": hotkey, "rewrite": "structured", "offline": True, "language": "hi",
                }), encoding="utf-8")
                loaded = self.store.load()
                self.assertEqual(loaded, Settings(hotkey="alt_r", rewrite="structured",
                                                  offline=True, language="hi"))
                self.store.save(loaded)
                self.assertEqual(self.store.load(), loaded)

    def test_no_shortcut_roundtrips_and_does_not_start_on_keys(self):
        self.store.save(Settings(hotkey="none"))
        key = windows.Hotkey(self.store.load().hotkey, "hold", mock.Mock(), lambda: 123)
        for name in ("alt_r", "ctrl_r", "shift_r", "f8", "space", None):
            key.press(name)
            key.release(name)
        self.assertFalse(any(call.args[0][0] == "start" for call in key.emit.call_args_list))

    def test_dictionary_history_and_clear(self):
        self.store.save_dictionary("# names\nKaho\nContoso\nKaho\n")
        self.assertEqual(self.store.dictionary(), ["Kaho", "Contoso"])
        self.store.append_history("First sentence.")
        self.store.append_history("Second sentence.")
        self.assertEqual([row["text"] for row in self.store.history()],
                         ["First sentence.", "Second sentence."])
        self.store.clear_history()
        self.assertEqual(self.store.history(), [])

    def test_unrecognized_secret_fields_never_survive_save(self):
        path = self.store.directory / "settings.json"
        path.write_text(json.dumps({"api_key": "test-placeholder", "rewrite": "clean"}), encoding="utf-8")
        self.store.save(self.store.load())
        self.assertNotIn("api_key", path.read_text(encoding="utf-8"))

    @unittest.skipUnless(os.name == "nt", "Windows file locking")
    def test_second_instance_signals_main_window_and_lock_is_released(self):
        first, second = Instance(self.store.directory), Instance(self.store.directory)
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        self.assertTrue(first.acquire())
        self.assertFalse(second.acquire())
        self.assertTrue((self.store.directory / "show-window").exists())
        first.close()
        self.assertTrue(second.acquire())


class HotkeyParityTests(unittest.TestCase):
    def test_combined_mode_distinguishes_taps_from_holds_and_debounces(self):
        for duration in (0.1, 0.45, 0.46, 2.0):
            with self.subTest(duration=duration):
                now, events = [0.0], []
                key = windows.Hotkey("alt_l", "both", events.append, lambda: 123, True,
                                    lambda now=now: now[0])
                key.press("alt")
                key.press("alt_l")
                now[0] += duration
                key.release("alt_l")
                if duration <= 0.45:
                    self.assertEqual(events, [("start", 123), ("lock", None)])
                    key.press("alt_l")
                    key.press("alt")
                    now[0] += 2
                    key.release("alt")
                    self.assertEqual(events[-1], ("stop", None))
                    self.assertEqual(len(events), 3)
                else:
                    self.assertEqual(events, [("start", 123), ("stop", None)])
                self.assertFalse(key.down)
                self.assertFalse(key.latched)
                self.assertFalse(key.pending_stop)

    def test_combined_cancel_does_not_relatch_on_release_or_next_recording(self):
        for hands_free in (False, True):
            with self.subTest(hands_free=hands_free):
                now, events = [0.0], []
                key = windows.Hotkey("alt_l", "both", events.append, lambda: 123,
                                    clock=lambda now=now: now[0])
                key.press("alt_l")
                if hands_free:
                    key.release("alt_l")
                key.press("esc")
                key.release("alt_l")
                self.assertEqual(events[-1], ("cancel", None))
                self.assertFalse(key.latched)
                events.clear()
                key.press("alt_l")
                now[0] += 1
                key.release("alt_l")
                self.assertEqual(events, [("start", 123), ("stop", None)])

    def test_error_while_key_is_down_does_not_latch_the_next_recording(self):
        now, events = [10.0], []
        key = windows.Hotkey("f8", "hold", events.append, lambda: 123, True, lambda: now[0])
        key.press("f8")
        key.reset()  # A microphone error finishes this recording before key-up.
        key.release("f8")
        now[0] += 0.1
        key.press("f8")
        self.assertEqual(events, [("start", 123), ("start", 123)])
        self.assertFalse(key.latched)

    def test_double_tap_latches_one_recording_then_next_press_stops(self):
        now, events = [10.0], []
        key = windows.Hotkey("f8", "hold", events.append, lambda: 123, True, lambda: now[0])
        key.press("f8")
        now[0] += 0.1
        key.release("f8")
        now[0] += 0.1
        key.press("f8")
        key.release("f8")
        self.assertTrue(key.latched)
        self.assertEqual(events, [("start", 123), ("defer_stop", None), ("lock", None)])
        key.press("f8")
        key.release("f8")
        self.assertEqual(events[-1], ("stop", None))
        self.assertFalse(key.latched)

    def test_left_and_right_shift_overlap_does_not_end_instruction_early(self):
        events = []
        key = windows.Hotkey("f8", "hold", events.append, lambda: 123)
        key.press("shift_l")
        key.press("shift_r")
        key.release("shift_l")
        self.assertEqual(events, [("instruction", True)])
        key.release("shift_r")
        self.assertEqual(events[-1], ("instruction", False))

    def test_shift_hotkey_uses_right_control_for_instructions(self):
        events = []
        key = windows.Hotkey("shift_r", "hold", events.append, lambda: 123)
        key.press("ctrl_r")
        key.release("ctrl_r")
        self.assertEqual(events, [("instruction", True), ("instruction", False)])

    def test_left_shift_marks_instructions_with_other_recording_shortcuts(self):
        for shortcut in ("ctrl_r", "shift_r", "none"):
            for left_shift in ("shift", "shift_l"):
                with self.subTest(shortcut=shortcut, left_shift=left_shift):
                    events = []
                    key = windows.Hotkey(shortcut, "toggle", events.append, lambda: 123)
                    key.press(left_shift)
                    key.press(left_shift)
                    key.release(left_shift)
                    self.assertEqual(events, [("instruction", True), ("instruction", False)])

    def test_right_alt_recording_uses_only_right_shift_for_prompts(self):
        for trigger in ("hold", "toggle"):
            with self.subTest(trigger=trigger):
                events = []
                key = windows.Hotkey("alt_r", trigger, events.append, lambda: 123)
                key.press("alt_gr")
                key.press("alt_r")
                if trigger == "toggle":
                    key.release("alt_r")
                for other in ("shift", "shift_l", "ctrl", "ctrl_l", "ctrl_r", "alt", "alt_l"):
                    key.press(other)
                    key.release(other)
                key.press("shift_r")
                key.press("shift_r")
                key.release("shift_r")
                if trigger == "toggle":
                    key.press("alt_r")
                key.release("alt_gr")
                self.assertEqual(events, [
                    ("start" if trigger == "hold" else "toggle", 123),
                    ("instruction", True), ("instruction", False),
                    ("stop", None) if trigger == "hold" else ("toggle", 123),
                ])
                self.assertFalse(key.down)
                self.assertFalse(key.modifiers)

    def test_left_alt_recording_and_left_control_prompt_normalize_aliases(self):
        for trigger in ("hold", "toggle"):
            with self.subTest(trigger=trigger):
                events = []
                key = windows.Hotkey("alt_l", trigger, events.append, lambda: 123)
                key.press("alt")
                key.press("alt_l")
                if trigger == "toggle":
                    key.release("alt_l")
                key.press("ctrl")
                key.press("ctrl_l")
                key.release("ctrl_l")
                for other in ("shift", "shift_l", "shift_r", "alt_r", "alt_gr", "ctrl_r"):
                    key.press(other)
                    key.release(other)
                if trigger == "toggle":
                    key.press("alt_l")
                key.release("alt")
                self.assertEqual(events, [
                    ("start" if trigger == "hold" else "toggle", 123),
                    ("instruction", True), ("instruction", False),
                    ("stop", None) if trigger == "hold" else ("toggle", 123),
                ])
                self.assertFalse(key.down)
                self.assertFalse(key.modifiers)

    def test_left_shift_and_legacy_control_overlap_with_shift_recording(self):
        events = []
        key = windows.Hotkey("shift_r", "toggle", events.append, lambda: 123)
        key.press("shift")
        key.press("ctrl_r")
        key.release("shift")
        self.assertEqual(events, [("instruction", True)])
        key.release("ctrl_r")
        self.assertEqual(events[-1], ("instruction", False))


class ProcessingTests(unittest.TestCase):
    def job(self, **kwargs):
        return windows.Job(123, settings=Settings(**kwargs))

    def test_instruction_spans_do_not_get_pasted_as_message(self):
        import numpy as np

        worker = windows.Worker(Settings(), queue.Queue())
        job = self.job(rewrite="off")
        job.spans = [(8000, 12000), (20000, 24000)]
        audio = np.arange(32000, dtype=np.float32)
        with (mock.patch.object(windows, "transcribe", side_effect=["Make it formal.", "Hello Mark."]) as stt,
              mock.patch.object(worker.rewriter, "rewrite", return_value="Dear Mark.") as rewrite):
            result = worker.process_audio(mock.Mock(), audio, job)
        self.assertEqual(result, "Dear Mark.")
        np.testing.assert_array_equal(stt.call_args_list[0].args[1],
                                      np.concatenate((audio[8000:12000], audio[20000:24000])))
        np.testing.assert_array_equal(stt.call_args_list[1].args[1],
                                      np.concatenate((audio[:8000], audio[12000:20000], audio[24000:])))
        rewrite.assert_called_once_with("Hello Mark.", job.settings, "Make it formal.", job.cancelled)

    def test_instruction_only_edits_selection_or_requests_copy_fallback(self):
        import numpy as np

        worker = windows.Worker(Settings(), queue.Queue())
        job = self.job()
        job.spans = [(0, 16000)]
        job.context = mock.Mock()
        job.context.take.return_value = {"selection": "Thursday"}
        with (mock.patch.object(windows, "transcribe", side_effect=["Change to Friday.", ""]),
              mock.patch.object(worker.rewriter, "rewrite", return_value="Friday")):
            self.assertEqual(worker.process_audio(mock.Mock(), np.ones(16000), job), "Friday")
        job = self.job()
        job.spans = [(0, 16000)]
        with mock.patch.object(windows, "transcribe", side_effect=["Change to Friday.", ""]):
            self.assertIsNone(worker.process_audio(mock.Mock(), np.ones(16000), job))
        self.assertEqual(worker.events.get()[0], "phase")
        self.assertEqual(worker.events.get()[0], "selection_needed")

    def test_unrecognized_instruction_preserves_message_with_warning(self):
        import numpy as np

        worker = windows.Worker(Settings(), queue.Queue())
        job = self.job()
        job.spans = [(8000, 16000)]
        with mock.patch.object(windows, "transcribe", side_effect=["", "The meeting is Thursday."]):
            self.assertEqual(worker.process_audio(mock.Mock(), np.ones(16000), job),
                             "The meeting is Thursday.")
        self.assertIn("Instruction not understood", job.warning)

    def test_rewrite_failure_warning_reaches_recording_result(self):
        import numpy as np

        worker = windows.Worker(Settings(), queue.Queue())
        job = self.job()
        job.spans = [(8000, 16000)]
        with (mock.patch.object(windows, "transcribe", side_effect=["Make it formal.", "Hello."]),
              mock.patch.object(worker.rewriter, "load", side_effect=OSError("private detail"))):
            self.assertEqual(worker.process_audio(mock.Mock(), np.ones(16000), job), "Hello.")
        self.assertIn("Rewrite unavailable", job.warning)
        self.assertNotIn("private detail", job.warning)

    def test_protected_context_never_reaches_inference(self):
        import numpy as np

        worker = windows.Worker(Settings(), queue.Queue())
        job = self.job()
        job.context = mock.Mock()
        job.context.take.return_value = {"protected": True}
        with mock.patch.object(windows, "transcribe") as stt, self.assertRaises(RuntimeError):
            worker.process_audio(mock.Mock(), np.ones(16000), job)
        stt.assert_not_called()

    def test_known_empty_selection_never_requests_copy_or_rewrites_current_line(self):
        import numpy as np

        worker = windows.Worker(Settings(), queue.Queue())
        job = self.job()
        job.spans = [(0, 16000)]
        job.context = mock.Mock()
        job.context.take.return_value = {"selection": "", "texts": []}
        with (mock.patch.object(windows, "transcribe", side_effect=["Make it formal.", ""]),
              mock.patch.object(worker.rewriter, "rewrite") as rewrite,
              self.assertRaisesRegex(RuntimeError, "Select text")):
            worker.process_audio(mock.Mock(), np.ones(16000), job)
        self.assertTrue(worker.events.empty())
        rewrite.assert_not_called()

    def test_accessibility_distinguishes_empty_selection_from_unsupported_pattern(self):
        for pattern_available in (False, True):
            with self.subTest(pattern_available=pattern_available):
                focused, connection = mock.Mock(), mock.Mock()
                focused.ProcessId, focused.IsPassword = 42, False
                focused.GetTopLevelControl.return_value.NativeWindowHandle = 123
                pattern = mock.Mock()
                pattern.GetSelection.return_value = []
                focused.GetTextPattern.return_value = pattern if pattern_available else None
                with mock.patch.dict("sys.modules", {
                    "uiautomation": mock.Mock(GetFocusedControl=mock.Mock(return_value=focused)),
                }):
                    _read_context(connection, 123, 99, False)
                connection.send.assert_called_once_with(
                    {"selection": "" if pattern_available else None, "texts": [], "editable": False})

    def test_cancellation_between_instruction_and_message_stops_pipeline(self):
        import numpy as np

        worker = windows.Worker(Settings(), queue.Queue())
        job = self.job()
        job.spans = [(8000, 16000)]

        def cancel(*_args):
            job.cancelled.set()
            return "Instruction"

        with mock.patch.object(windows, "transcribe", side_effect=cancel) as stt:
            self.assertEqual(worker.process_audio(mock.Mock(), np.ones(16000), job), "")
        self.assertEqual(stt.call_count, 1)

    def test_spelling_and_overlap_keep_constraints(self):
        self.assertEqual(respell("Use Postgre SQL and Contosso.", ["PostgreSQL", "Contoso"]),
                         "Use PostgreSQL and Contoso.")
        self.assertEqual(join_text("Do not ship on Friday.", "on Friday. Wait until Monday."),
                         "Do not ship on Friday. Wait until Monday.")
        self.assertTrue(lost_negation("We cannot ship.", "We can ship."))

    def test_final_transcription_does_not_commit_partial_preview_hallucinations(self):
        import numpy as np

        worker = windows.Worker(Settings(), queue.Queue())
        job = self.job()
        job.parts = ["Hallucinated incomplete sentence."]
        job.preview_end = 16000
        audio = np.ones(32000)
        with mock.patch.object(windows, "transcribe", return_value="Complete message.") as stt:
            self.assertEqual(worker.process_audio(mock.Mock(), audio, job), "Complete message.")
        np.testing.assert_array_equal(stt.call_args.args[1], audio)


class RewriteTests(unittest.TestCase):
    def model(self, output):
        model = mock.Mock()
        model.tokenize.side_effect = lambda text: list(text[::4])
        model.n_ctx.return_value = 8192

        def completion(**kwargs):
            if not kwargs.get("stream"):
                return {"choices": [{"message": {"content": "B"}, "logprobs": {"content": [
                    {"logprob": -0.01}
                ]}}]}

            def generate():
                for word in output:
                    yield {"choices": [{"delta": {"content": word}}]}
                yield {"choices": [{"delta": {}, "finish_reason": "stop"}]}
            return generate()

        model.create_chat_completion.side_effect = completion
        return model

    def test_clean_guard_rejects_lost_negation_for_local_and_cloud(self):
        for backend in ("local", "custom"):
            rewriter = Rewriter()
            with (mock.patch.object(rewriter, "load", return_value=self.model(["We can ship."])),
                  mock.patch.object(rewriter, "cloud", return_value="We can ship.")):
                self.assertEqual(rewriter.rewrite("We cannot ship.", Settings(rewrite="clean", backend=backend)),
                                 "We cannot ship.")

    def test_offline_never_calls_cloud_and_cloud_failure_falls_back(self):
        for offline in (False, True):
            rewriter = Rewriter()
            with (mock.patch.object(rewriter, "cloud", side_effect=OSError("test")) as cloud,
                  mock.patch.object(rewriter, "load", return_value=self.model(["Clean text."]))):
                text = rewriter.rewrite("Um clean text.", Settings(rewrite="clean", backend="custom", offline=offline))
            self.assertEqual(text, "Clean text.")
            self.assertEqual(cloud.call_count, 0 if offline else 1)

    def test_instruction_overrides_off_mode(self):
        rewriter = Rewriter()
        model = self.model(["Friday."])
        with mock.patch.object(rewriter, "load", return_value=model):
            self.assertEqual(rewriter.rewrite("Thursday.", Settings(), "Change to Friday."), "Friday.")
        prompt = model.create_chat_completion.call_args.kwargs["messages"][0]["content"]
        self.assertIn("Change to Friday.", prompt)

    def test_instruction_can_expand_a_short_message_without_truncation(self):
        rewriter = Rewriter()
        expanded = "\n".join(f"{index}. Please note that the meeting is scheduled for Thursday."
                             for index in range(1, 26))
        model = self.model([])

        def completion(**kwargs):
            fits = len(model.tokenize(expanded.encode("utf-8"))) <= kwargs["max_tokens"]
            yield {"choices": [{"delta": {"content": expanded if fits else "Partial list."}}]}
            yield {"choices": [{"delta": {}, "finish_reason": "stop" if fits else "length"}]}

        model.create_chat_completion.side_effect = completion
        with mock.patch.object(rewriter, "load", return_value=model):
            self.assertEqual(rewriter.rewrite("The meeting is Thursday.", Settings(),
                                             "Give me twenty-five alternative phrasings."), expanded)

    def test_cancel_during_stream_does_not_return_partial_output(self):
        cancel = threading.Event()
        rewriter = Rewriter()
        model = mock.Mock()
        model.tokenize.side_effect = lambda text: list(text[::4])
        model.n_ctx.return_value = 8192

        def stream(**_kwargs):
            yield {"choices": [{"delta": {"content": "partial"}}]}
            cancel.set()
            yield {"choices": [{"delta": {"content": " output"}}]}

        model.create_chat_completion.side_effect = stream
        with mock.patch.object(rewriter, "load", return_value=model):
            self.assertEqual(rewriter.rewrite("original", Settings(rewrite="structured"), cancelled=cancel),
                             "original")

    def test_bad_endpoint_and_redirect_do_not_send_credentials(self):
        for url in ("file:///tmp/test", "http://example.org", "https://user:pass@example.org",
                    "https://example.org/#fragment"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_endpoint(url)
        validate_endpoint("http://127.0.0.1:1234/v1/chat/completions")

    def test_incomplete_stream_preserves_original_and_closes_generator(self):
        for reason in ("length", None):
            with self.subTest(reason=reason):
                rewriter, closed = Rewriter(mock.Mock()), []
                model = self.model([])

                def generate(reason=reason, closed=closed, **_kwargs):
                    try:
                        yield {"choices": [{"delta": {"content": "Only the beginning."}}]}
                        if reason:
                            yield {"choices": [{"delta": {}, "finish_reason": reason}]}
                    finally:
                        closed.append(True)

                model.create_chat_completion.side_effect = generate
                text = "Keep every detail. " * 500
                with mock.patch.object(rewriter, "load", return_value=model):
                    self.assertEqual(rewriter.rewrite(text, Settings(rewrite="structured")), text)
                self.assertEqual(closed, [True])
                self.assertIn("incomplete", rewriter.status.call_args.args[0])

    def test_oversized_prompt_preserves_text_without_starting_generation(self):
        rewriter = Rewriter()
        model = self.model([])
        model.n_ctx.return_value = 128
        text = "Long transcript. " * 100
        with mock.patch.object(rewriter, "load", return_value=model):
            self.assertEqual(rewriter.rewrite(text, Settings(rewrite="structured")), text)
        model.create_chat_completion.assert_not_called()

    def test_confident_clean_check_skips_generation(self):
        rewriter = Rewriter()
        model = mock.Mock()
        model.create_chat_completion.return_value = {
            "choices": [{"message": {"content": "A"}, "logprobs": {"content": [{"logprob": -0.01}]}}]
        }
        with mock.patch.object(rewriter, "load", return_value=model):
            self.assertEqual(rewriter.rewrite("Already clean.", Settings(rewrite="clean")), "Already clean.")
        self.assertEqual(model.create_chat_completion.call_count, 1)


class ClipboardTests(unittest.TestCase):
    def clipboard(self):
        clipboard = Clipboard.__new__(Clipboard)
        clipboard.pending = None
        clipboard.root = mock.Mock()
        clipboard.api = mock.Mock()
        clipboard.status = mock.Mock()
        return clipboard

    def test_new_user_clipboard_wins_over_pending_restore(self):
        clipboard = self.clipboard()
        clipboard.pending = ("old object", 123)
        clipboard.api.GetClipboardSequenceNumber.return_value = 456
        clipboard.restore_pending()
        clipboard.api.EmptyClipboard.assert_not_called()

    def test_restore_keeps_materialized_rich_formats_not_live_ole_proxy(self):
        clipboard = self.clipboard()
        original = [(13, "text"), (49152, b"<b>text</b>")]
        clipboard.pending = (original, 123)
        clipboard.api.GetClipboardSequenceNumber.return_value = 123
        with mock.patch.object(clipboard, "set_data") as write:
            clipboard.restore_pending()
        self.assertEqual(write.call_args_list, [mock.call(*item) for item in original])

    def test_numeric_clipboard_values_are_copied_not_interpreted_as_handles(self):
        for kind, value, payload in ((13, "201920", "201920\0".encode("utf-16-le")),
                                     (1, b"201920", b"201920\0"), (49152, b"201920", b"201920")):
            with self.subTest(kind=kind):
                clipboard = self.clipboard()
                memory = ctypes.create_string_buffer(len(payload))
                kernel = mock.Mock()
                kernel.GlobalAlloc.return_value = 12345
                kernel.GlobalLock.return_value = ctypes.addressof(memory)
                with mock.patch("windows_desktop.ctypes.WinDLL", return_value=kernel, create=True):
                    clipboard.set_data(kind, value)
                self.assertEqual(memory.raw, payload)
                clipboard.api.SetClipboardData.assert_called_once_with(kind, 12345)
                kernel.GlobalUnlock.assert_called_once_with(12345)
                kernel.GlobalFree.assert_not_called()

    def test_failed_clipboard_transfer_releases_allocated_memory(self):
        clipboard = self.clipboard()
        memory = ctypes.create_string_buffer(16)
        kernel = mock.Mock()
        kernel.GlobalAlloc.return_value = 12345
        kernel.GlobalLock.return_value = ctypes.addressof(memory)
        clipboard.api.SetClipboardData.side_effect = OSError("Clipboard unavailable")
        with (mock.patch("windows_desktop.ctypes.WinDLL", return_value=kernel, create=True),
              self.assertRaises(OSError)):
            clipboard.set_data(13, "201920")
        kernel.GlobalFree.assert_called_once_with(12345)

    def test_snapshot_materializes_html_and_text_before_replacing_clipboard(self):
        clipboard = self.clipboard()
        clipboard.api.CF_DIB = 8
        clipboard.api.CF_HDROP = 15
        clipboard.api.EnumClipboardFormats.side_effect = [13, 49152, 0]
        clipboard.api.IsClipboardFormatAvailable.return_value = False
        clipboard.api.GetClipboardData.side_effect = ["text", b"<b>text</b>"]
        self.assertEqual(clipboard.snapshot(), [(13, "text"), (49152, b"<b>text</b>")])
        clipboard.api.CloseClipboard.assert_called_once()

    def test_unsupported_native_clipboard_handle_does_not_destroy_original(self):
        clipboard = self.clipboard()
        clipboard.api.CF_DIB = 8
        clipboard.api.EnumClipboardFormats.side_effect = [14, 0]
        clipboard.api.IsClipboardFormatAvailable.return_value = False
        with self.assertRaises(RuntimeError):
            clipboard.paste("text", 123, mock.Mock(), mock.Mock(), mock.MagicMock())
        clipboard.api.EmptyClipboard.assert_not_called()

    def test_unreadable_clipboard_format_inserts_text_without_touching_clipboard(self):
        clipboard = self.clipboard()
        clipboard.api.CF_DIB = 8
        clipboard.api.EnumClipboardFormats.side_effect = [13, 49273, 0]
        clipboard.api.IsClipboardFormatAvailable.return_value = False
        clipboard.api.error = OSError
        clipboard.api.GetClipboardData.side_effect = ["original", OSError("Format unavailable")]
        desktop, controller = mock.Mock(), mock.MagicMock()
        self.assertTrue(clipboard.paste("transcript", 123, desktop, mock.Mock(), controller))
        desktop.type_text.assert_called_once_with("transcript", 123)
        clipboard.api.CloseClipboard.assert_called_once()
        clipboard.api.EmptyClipboard.assert_not_called()
        clipboard.api.SetClipboardText.assert_not_called()
        controller.press.assert_not_called()
        self.assertIsNone(clipboard.pending)

    def test_unreadable_clipboard_and_changed_focus_does_not_claim_text_was_copied(self):
        clipboard, desktop = self.clipboard(), mock.Mock()
        desktop.type_text.return_value = False
        with (mock.patch.object(clipboard, "snapshot", side_effect=ClipboardReadError),
              self.assertRaises(ClipboardReadError)):
            clipboard.paste("transcript", 123, desktop, mock.Mock(), mock.MagicMock())
        clipboard.api.EmptyClipboard.assert_not_called()
        clipboard.api.SetClipboardText.assert_not_called()

    def test_old_restore_timer_cannot_restore_newer_paste_early(self):
        clipboard = self.clipboard()
        keyboard, controller, desktop = mock.Mock(), mock.MagicMock(), mock.Mock()
        with (mock.patch.object(clipboard, "write"),
              mock.patch.object(clipboard, "sequence", return_value=123),
              mock.patch.object(clipboard, "snapshot", return_value="original")):
            clipboard.paste("text", 123, desktop, keyboard, controller)
        old_callback = clipboard.root.after.call_args.args[1]
        clipboard.pending = ("second original", 456)
        old_callback()
        self.assertEqual(clipboard.pending, ("second original", 456))

    def test_selection_copy_aborts_if_focus_changes_before_read(self):
        clipboard = self.clipboard()
        desktop, complete = mock.Mock(), mock.Mock()
        desktop.can_paste.side_effect = [True, False]
        with mock.patch.object(clipboard, "snapshot", return_value=[]):
            clipboard.copy_selection(123, desktop, mock.Mock(), mock.MagicMock(), complete)
        clipboard.root.after.call_args.args[1]()
        complete.assert_called_once_with("")
        clipboard.api.GetClipboardData.assert_not_called()


class ProviderHTTPTests(unittest.TestCase):
    """Only loopback traffic with synthetic credentials; never call a paid provider."""

    def setUp(self):
        cloud._reasoning_choice.clear()
        self.requests = []
        requests = self.requests

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, dict(self.headers), body))
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/leaked")
                    self.end_headers()
                    return
                if self.path == "/error":
                    self.send_error(503)
                    return
                if self.path == "/reasoning" and body.get("reasoning_effort") == "none":
                    self.send_error(400)
                    return
                if self.path == "/unauthorized":
                    self.send_error(401)
                    return
                response = ({"content": [{"type": "text", "text": "Rewritten."}]} if
                            self.path == "/anthropic" else
                            {"choices": [{"message": {"content": "Rewritten."}}]})
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.rewriter = Rewriter()
        self.rewriter.credentials = mock.Mock()
        self.rewriter.credentials.get.return_value = "synthetic-test-key"

    def settings(self, backend, path=None):
        return Settings(rewrite="structured", backend=backend,
                        api_url=self.url + (path or f"/{backend}"), api_model="test-model")

    def test_openai_custom_and_anthropic_wire_protocols(self):
        for backend in ("openai", "custom", "anthropic"):
            self.assertEqual(self.rewriter.cloud(self.settings(backend), "Synthetic prompt."), "Rewritten.")
            _path, headers, body = self.requests[-1]
            self.assertEqual(body["model"], "test-model")
            self.assertEqual(body["messages"], [{"role": "user", "content": "Synthetic prompt."}])
            headers = {key.lower(): value for key, value in headers.items()}
            if backend == "anthropic":
                self.assertEqual(headers["x-api-key"], "synthetic-test-key")
                self.assertIn("max_tokens", body)
                self.assertNotIn("authorization", headers)
            else:
                self.assertEqual(headers["authorization"], "Bearer synthetic-test-key")
                self.assertNotIn("x-api-key", headers)

    def test_redirect_is_not_followed(self):
        with self.assertRaises(cloud.CloudError):
            self.rewriter.cloud(self.settings("custom", "/redirect"), "Synthetic prompt.")
        self.assertEqual([request[0] for request in self.requests], ["/redirect"])

    def test_windows_transport_retains_shared_reasoning_compatibility_and_cache(self):
        settings = self.settings("openai", "/reasoning")
        for _ in range(2):
            self.assertEqual(self.rewriter.cloud(settings, "Synthetic prompt."), "Rewritten.")
        self.assertEqual([body.get("reasoning_effort") for _path, _headers, body in self.requests],
                         ["none", "minimal", "minimal"])

    def test_windows_transport_never_retries_authorization_failure(self):
        with self.assertRaisesRegex(cloud.CloudError, "HTTP 401"):
            self.rewriter.cloud(self.settings("openai", "/unauthorized"), "Synthetic prompt.")
        self.assertEqual(len(self.requests), 1)

    def test_http_failure_preserves_text_when_local_model_is_unavailable(self):
        with mock.patch.object(self.rewriter, "load", side_effect=OSError("test")):
            self.assertEqual(self.rewriter.rewrite("Original text.", self.settings("custom", "/error")),
                             "Original text.")
        self.assertEqual(len(self.requests), 1)

    def test_credentials_are_scoped_to_every_provider_endpoint(self):
        for backend in ("openai", "anthropic", "custom"):
            first = self.settings(backend)
            second = self.settings(backend)
            second.api_url = "https://different.example/api"
            self.assertNotEqual(Credentials.name(first), Credentials.name(second))


if __name__ == "__main__":
    unittest.main()
