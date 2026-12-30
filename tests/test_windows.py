"""Windows frontend behavior without a microphone, model download, or GUI."""

import ctypes
import json
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import kaho_windows as windows
import windows_capture
from windows_desktop import _Input


def synthetic_capture(connection, samples, count, device):
    """Spawned fixture: exercise the real Windows shared-memory and pipe protocol."""
    if device == -1:
        time.sleep(60)
        return
    samples[0], samples[1] = 0.25, 0.5
    count.value = 2
    connection.send(("started", ""))
    connection.recv()
    connection.close()


class HotkeyTests(unittest.TestCase):
    def test_altgr_alias_triggers_right_alt_and_releases_it(self):
        events = []
        hotkey = windows.Hotkey("alt_r", "hold", events.append, lambda: 123)
        hotkey.press("alt_gr")
        hotkey.press("alt_r")
        hotkey.release("alt_gr")
        self.assertEqual(events, [("start", 123), ("stop", None)])
        self.assertFalse(hotkey.down)
        hotkey.press("alt_l")
        self.assertEqual(len(events), 2)

    def test_hold_debounces_repeats_and_releases_once(self):
        events = []
        hotkey = windows.Hotkey("f8", "hold", events.append, lambda: 123)
        hotkey.press("f9")
        hotkey.release("f8")
        hotkey.press("f8")
        hotkey.press("f8")
        hotkey.release("f8")
        hotkey.release("f8")
        self.assertEqual(events, [("start", 123), ("stop", None)])

    def test_toggle_only_fires_on_distinct_presses_and_escape_cancels(self):
        events = []
        hotkey = windows.Hotkey("f9", "toggle", events.append, lambda: 456)
        hotkey.press("f9")
        hotkey.press("f9")
        hotkey.release("f9")
        hotkey.press("f9")
        hotkey.press("esc")
        self.assertEqual(events, [("toggle", 456), ("toggle", 456), ("cancel", None)])

class DistributionTests(unittest.TestCase):
    def test_missing_native_dependency_writes_safe_failure_report(self):
        from windows_smoke import run_self_test

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "smoke.json"
            with mock.patch.dict("sys.modules", {"ctranslate2": None}):
                self.assertEqual(run_self_test(path), 1)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                             {"ok": False, "checks": [], "error": "ModuleNotFoundError"})

    def test_self_test_exits_without_opening_user_profile_or_app(self):
        for result in (0, 1):
            with (self.subTest(result=result),
                  mock.patch.object(windows.sys, "platform", "win32"),
                  mock.patch.object(windows, "parse_args",
                                    return_value=SimpleNamespace(self_test="report.json")),
                  mock.patch("windows_smoke.run_self_test", return_value=result) as smoke,
                  mock.patch.object(windows, "Store") as store,
                  mock.patch.object(windows, "App") as app,
                  self.assertRaises(SystemExit) as exit_code):
                windows.main()
            self.assertEqual(exit_code.exception.code, result)
            smoke.assert_called_once_with("report.json")
            store.assert_not_called()
            app.assert_not_called()


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.root = mock.Mock()
        self.desktop = mock.Mock()
        self.keyboard = SimpleNamespace(Key=SimpleNamespace(ctrl="ctrl"))
        self.controller = mock.MagicMock()
        self.job = windows.Job(123)

    def deliver(self, text="Hello"):
        return windows.deliver(self.root, self.desktop, self.keyboard,
                               self.controller, self.job, text)

    def test_cancelled_result_does_not_touch_clipboard_or_keyboard(self):
        self.job.cancelled.set()
        self.assertFalse(self.deliver())
        self.root.clipboard_clear.assert_not_called()
        self.controller.press.assert_not_called()

    def test_changed_focus_keeps_manual_copy_without_keystrokes(self):
        self.desktop.can_paste.return_value = False
        self.assertFalse(self.deliver())
        self.root.clipboard_append.assert_called_once_with("Hello")
        self.controller.press.assert_not_called()

    def test_paste_to_original_window(self):
        self.desktop.can_paste.return_value = True
        self.assertTrue(self.deliver())
        self.desktop.can_paste.assert_called_once_with(123)
        self.controller.pressed.assert_called_once_with("ctrl")
        self.controller.press.assert_called_once_with("v")
        self.controller.release.assert_called_once_with("v")

    def test_empty_result_does_not_clear_clipboard(self):
        self.assertFalse(self.deliver(""))
        self.root.clipboard_clear.assert_not_called()

    def test_foreground_and_modifier_guards(self):
        desktop = windows.WindowsDesktop.__new__(windows.WindowsDesktop)
        desktop.user32 = mock.Mock()
        desktop.user32.GetForegroundWindow.return_value = 123
        desktop.user32.GetAsyncKeyState.return_value = 0
        self.assertTrue(desktop.can_paste(123))
        self.assertFalse(desktop.can_paste(456))
        self.assertFalse(desktop.can_paste(None))
        for held_key in (0x10, 0x11, 0x12, 0x5B, 0x5C):
            desktop.user32.GetAsyncKeyState.side_effect = lambda key, held=held_key: 0x8000 if key == held else 0
            self.assertFalse(desktop.can_paste(123))

    def test_unicode_fallback_encodes_surrogates_without_shortcut_keys(self):
        desktop = windows.WindowsDesktop.__new__(windows.WindowsDesktop)
        desktop.user32 = mock.Mock()
        desktop.user32.GetForegroundWindow.return_value = 123
        desktop.user32.GetAsyncKeyState.return_value = 0
        desktop.user32.SendInput.side_effect = lambda count, events, size: count
        self.assertTrue(desktop.type_text("A\n\U0001f600", 123))
        count, events, size = desktop.user32.SendInput.call_args.args
        self.assertEqual((count, size), (8, ctypes.sizeof(_Input)))
        self.assertEqual([event.data.keyboard.scan for event in events],
                         [65, 65, 10, 10, 0xD83D, 0xD83D, 0xDE00, 0xDE00])
        self.assertTrue(all(event.kind == 1 and event.data.keyboard.vk == 0 for event in events))
        self.assertEqual([event.data.keyboard.flags for event in events], [4, 6] * 4)

    def test_unicode_fallback_never_injects_into_changed_focus_or_held_modifiers(self):
        for foreground, held in ((456, 0), (123, 0x8000)):
            with self.subTest(foreground=foreground, held=held):
                desktop = windows.WindowsDesktop.__new__(windows.WindowsDesktop)
                desktop.user32 = mock.Mock()
                desktop.user32.GetForegroundWindow.return_value = foreground
                desktop.user32.GetAsyncKeyState.return_value = held
                self.assertFalse(desktop.type_text("Hello", 123))
                desktop.user32.SendInput.assert_not_called()

    def test_unicode_fallback_reports_partial_or_blocked_input_without_retrying(self):
        for sent in (0, 1):
            with self.subTest(sent=sent):
                desktop = windows.WindowsDesktop.__new__(windows.WindowsDesktop)
                desktop.user32 = mock.Mock()
                desktop.user32.GetForegroundWindow.return_value = 123
                desktop.user32.GetAsyncKeyState.return_value = 0
                desktop.user32.SendInput.return_value = sent
                with self.assertRaisesRegex(RuntimeError, "blocked or incomplete"):
                    desktop.type_text("Hello", 123)
                desktop.user32.SendInput.assert_called_once()

    def test_preheld_instruction_matches_recording_shortcut(self):
        desktop = windows.WindowsDesktop.__new__(windows.WindowsDesktop)
        desktop.user32 = mock.Mock()
        for shortcut in ("alt_r", "ctrl_r", "shift_r", "alt_l", "none"):
            for held in (0xA0, 0xA1, 0xA2, 0xA3):
                with self.subTest(shortcut=shortcut, held=held):
                    desktop.user32.GetAsyncKeyState.side_effect = (
                        lambda key, held=held: 0x8000 if key == held else 0
                    )
                    expected = held in {
                        "alt_r": (0xA1,), "shift_r": (0xA0, 0xA3), "alt_l": (0xA2,),
                    }.get(shortcut, (0xA0, 0xA1))
                    self.assertEqual(desktop.instruction_held(shortcut), expected)

    def test_window_ownership_distinguishes_other_processes_and_invalid_handles(self):
        import os

        desktop = windows.WindowsDesktop.__new__(windows.WindowsDesktop)
        desktop.user32 = mock.Mock()
        for owner, thread, expected in ((os.getpid(), 17, True), (os.getpid() + 1, 17, False),
                                       (0, 0, False)):
            with self.subTest(owner=owner, thread=thread):
                def process_id(_target, pointer, owner=owner, thread=thread):
                    pointer._obj.value = owner
                    return thread

                desktop.user32.GetWindowThreadProcessId.side_effect = process_id
                self.assertEqual(desktop.owns_window(123), expected)
        desktop.user32.GetWindowThreadProcessId.reset_mock()
        self.assertFalse(desktop.owns_window(0))
        desktop.user32.GetWindowThreadProcessId.assert_not_called()


class TranscriptionTests(unittest.TestCase):
    def test_quiet_speech_reaches_vad_with_bounded_gain(self):
        import numpy as np

        model = mock.Mock()
        model.transcribe.return_value = (iter([SimpleNamespace(text="Quiet speech.")]), None)
        audio = np.full(8000, 0.005, dtype=np.float32)
        self.assertEqual(windows.transcribe(model, audio, "en", ""), "Quiet speech.")
        processed = model.transcribe.call_args.args[0]
        np.testing.assert_allclose(processed, audio * 10)
        np.testing.assert_allclose(audio, 0.005)
        self.assertTrue(model.transcribe.call_args.kwargs["vad_filter"])

    def test_silence_and_short_audio_do_not_run_inference(self):
        import numpy as np

        model = mock.Mock()
        self.assertEqual(windows.transcribe(model, np.zeros(16000), None, ""), "")
        self.assertEqual(windows.transcribe(model, np.full(16000, 0.0001), None, ""), "")
        self.assertEqual(windows.transcribe(model, np.ones(100), None, ""), "")
        model.transcribe.assert_not_called()

    def test_real_options_and_segment_joining(self):
        import numpy as np

        model = mock.Mock()
        model.transcribe.return_value = (
            iter([SimpleNamespace(text=" Hello "), SimpleNamespace(text=""),
                  SimpleNamespace(text="world.")]), None,
        )
        text = windows.transcribe(model, np.full(8000, 0.2), "en", "Kaho")
        self.assertEqual(text, "Hello world.")
        options = model.transcribe.call_args.kwargs
        self.assertEqual(options["language"], "en")
        self.assertEqual(options["initial_prompt"], "Kaho")
        self.assertTrue(options["vad_filter"])


class AppStateTests(unittest.TestCase):
    def test_update_notice_does_not_hide_startup_progress_or_error(self):
        for state in ("loading", "error", "recording", "working"):
            app = self.app()
            app.state = state
            app.on_key("update", "v2.4.11")
            app.status.set.assert_not_called()
        app = self.app()
        app.on_key("update", None)
        app.ui.offer_update.assert_called_once_with(None)

    def test_model_error_survives_later_update_result(self):
        app = self.app()
        app.state = "loading"
        app.keys, app.events = queue.Queue(), queue.Queue()
        app.listener = mock.Mock()
        app.events.put(("load_error", None, "Speech model is not cached"))
        app.poll()
        self.assertEqual(app.state, "error")
        self.assertIn("not cached", app.startup_error)
        app.status.reset_mock()
        app.keys.put(("update", "v2.4.11"))
        app.poll()
        app.status.set.assert_not_called()

    def app(self):
        app = windows.App.__new__(windows.App)
        app.root = mock.Mock()
        app.status = mock.Mock()
        app.worker = mock.Mock()
        app.worker.capture = None
        app.settings = windows.Settings()
        app.desktop = mock.Mock()
        app.desktop.instruction_held.return_value = False
        app.desktop.owns_window.return_value = False
        app.desktop.foreground.return_value = 123
        app.ui = mock.Mock()
        app.store = mock.Mock()
        app.store.directory = mock.Mock()
        app.store.directory.__truediv__ = mock.Mock(return_value=mock.Mock(exists=lambda: False))
        app.hotkey = mock.Mock()
        app.next_update = float("inf")
        app.state = "ready"
        app.job = None
        app.closed = False
        return app

    def paste_app(self):
        app = self.app()
        app.keyboard, app.controller, app.clipboard = mock.Mock(), mock.Mock(), mock.Mock()
        app.start(123)
        app.stop()
        app.desktop.can_paste.return_value = False
        return app

    def test_standalone_selection_is_captured_before_worker_start_and_readonly_result_is_copy_only(self):
        app = self.app()
        captured = []
        app.worker.commands.put.side_effect = lambda item: captured.append(
            (item[1].selection_only, item[1].selection, item[1].instruction_start, item[1].copy_only))
        app.start(123, selection={"selection": "Thursday meeting.", "editable": False})
        self.assertEqual(captured, [(True, "Thursday meeting.", 0, True)])
        app.clipboard, app.keyboard, app.controller = mock.Mock(), mock.Mock(), mock.Mock()
        with mock.patch.object(windows, "deliver") as deliver:
            app.on_result(app.job, "Friday meeting.")
        deliver.assert_not_called()
        app.clipboard.write.assert_called_once_with("Friday meeting.")

    def test_standalone_edit_is_disabled_if_mouse_hook_is_unavailable(self):
        app = self.app()
        app.selection_gesture = mock.Mock(active=True, key="shift_r")
        app.mouse_listener, app.listener = mock.Mock(), mock.Mock()
        app.mouse_listener.is_alive.return_value = False
        with mock.patch.object(windows, "ContextReader") as reader:
            app.on_key("selection_prepare", 123)
        reader.assert_not_called()

    def test_prompt_and_resume_keeps_one_recording_and_closes_spans_at_stop(self):
        app = self.app()
        app.settings = windows.Settings(hotkey="shift_r", trigger="toggle")
        app.hotkey = windows.Hotkey("shift_r", "toggle", lambda event: app.on_key(*event), lambda: 123)
        app.hotkey.press("shift_r")
        app.hotkey.release("shift_r")
        app.worker.capture = SimpleNamespace(count=SimpleNamespace(value=100))
        job = app.job
        app.hotkey.press("shift")
        self.assertEqual(job.instruction_start, 100)
        app.worker.capture.count.value = 200
        app.hotkey.release("shift")
        self.assertIsNone(job.instruction_start)
        self.assertEqual(app.state, "recording")
        app.worker.capture.count.value = 300
        app.hotkey.press("shift")
        app.worker.capture.count.value = 400
        app.hotkey.press("shift_r")
        app.hotkey.release("shift_r")
        app.hotkey.release("shift")
        self.assertEqual(job.spans, [(100, 200), (300, 400)])
        self.assertIsNone(job.instruction_start)
        self.assertIs(app.job, job)
        self.assertEqual(app.state, "working")
        self.assertEqual(app.worker.commands.put.call_args_list,
                         [mock.call(("start", job)), mock.call(("stop", job))])

    def test_instruction_held_before_start_is_closed_if_stopped_while_held(self):
        app = self.app()
        app.desktop.instruction_held.return_value = True
        app.start(123)
        self.assertEqual(app.job.instruction_start, 0)
        app.worker.capture = SimpleNamespace(count=SimpleNamespace(value=100))
        app.stop()
        self.assertEqual(app.job.spans, [(0, 100)])
        self.assertIsNone(app.job.instruction_start)

    def test_combined_hold_and_tap_record_once_with_spoken_prompts(self):
        for hands_free in (False, True):
            with self.subTest(hands_free=hands_free):
                app, now = self.app(), [0.0]
                app.settings = windows.Settings(hotkey="alt_r", trigger="both")
                app.hotkey = windows.Hotkey("alt_r", "both", lambda event, app=app: app.on_key(*event),
                                            lambda: 123, clock=lambda now=now: now[0])
                app.hotkey.press("alt_gr")
                if hands_free:
                    app.hotkey.release("alt_r")
                job = app.job
                app.worker.capture = SimpleNamespace(count=SimpleNamespace(value=100))
                app.hotkey.press("shift_r")
                app.worker.capture.count.value = 200
                app.hotkey.release("shift_r")
                self.assertEqual(app.state, "recording")
                app.worker.capture.count.value = 300
                app.hotkey.press("shift_r")
                app.worker.capture.count.value = 400
                now[0] += 1
                if hands_free:
                    app.hotkey.press("alt_r")
                app.hotkey.release("alt_gr")
                app.hotkey.release("shift_r")
                self.assertEqual(job.spans, [(100, 200), (300, 400)])
                self.assertIsNone(job.instruction_start)
                self.assertEqual(app.state, "working")
                self.assertEqual(app.worker.commands.put.call_args_list,
                                 [mock.call(("start", job)), mock.call(("stop", job))])

    def test_combined_tap_while_unavailable_does_not_leave_a_stale_latch(self):
        for state in ("loading", "working", "error"):
            with self.subTest(state=state):
                app, events = self.app(), []
                app.state = state
                app.hotkey = windows.Hotkey("alt_l", "both", events.append, lambda: 123, clock=lambda: 0)
                app.hotkey.press("alt_l")
                app.hotkey.release("alt_l")
                for event in events:
                    app.on_key(*event)
                self.assertFalse(app.hotkey.latched)
                self.assertEqual(app.state, state)
                app.status.set.assert_not_called()
                app.worker.commands.put.assert_not_called()

    def test_delayed_modifier_release_pastes_once_without_blocking_gui(self):
        app = self.paste_app()
        with mock.patch.object(windows, "deliver", return_value=True) as deliver:
            app.on_result(app.job, "Synthetic transcript.")
            self.assertEqual(app.state, "working")
            deliver.assert_not_called()
            app.clipboard.write.assert_not_called()
            app.store.append_history.assert_not_called()
            delay, complete = app.root.after.call_args.args
            self.assertEqual(delay, 50)
            app.desktop.can_paste.return_value = True
            complete()
            deliver.assert_called_once()
        self.assertEqual(app.state, "ready")
        app.store.append_history.assert_called_once_with("Synthetic transcript.")

    def test_replayed_result_pastes_and_saves_history_only_once(self):
        app = self.paste_app()
        app.desktop.can_paste.return_value = True
        with mock.patch.object(windows, "deliver", return_value=True) as deliver:
            app.on_result(app.job, "First transcript.")
            app.on_result(app.job, "Different transcript for the same recording.")
        deliver.assert_called_once()
        self.assertEqual(app.last_text, "First transcript.")
        app.store.append_history.assert_called_once_with("First transcript.")

    def test_overlapping_modifier_wait_callbacks_cannot_deliver_twice(self):
        app = self.paste_app()
        with mock.patch.object(windows, "deliver", return_value=True) as deliver:
            app.on_result(app.job, "First transcript.")
            first = app.root.after.call_args.args[1]
            app.on_result(app.job, "Different transcript for the same recording.")
            second = app.root.after.call_args.args[1]
            app.desktop.can_paste.return_value = True
            first()
            second()
        deliver.assert_called_once()
        app.store.append_history.assert_called_once_with("First transcript.")

    def test_paste_failure_is_not_automatically_retried_for_the_same_job(self):
        app = self.paste_app()
        app.desktop.can_paste.return_value = True
        with mock.patch.object(windows, "deliver", side_effect=RuntimeError("Possibly partially inserted")) as deliver:
            app.on_result(app.job, "Synthetic transcript.")
            app.on_result(app.job, "Synthetic transcript.")
        deliver.assert_called_once()
        self.assertIn("Paste failed", app.status.set.call_args.args[0])

    def test_identical_text_from_two_distinct_recordings_is_not_suppressed(self):
        app = self.paste_app()
        app.desktop.can_paste.return_value = True
        with mock.patch.object(windows, "deliver", return_value=True) as deliver:
            app.on_result(app.job, "Repeat this intentionally.")
            app.start(123)
            app.stop()
            app.on_result(app.job, "Repeat this intentionally.")
        self.assertEqual(deliver.call_count, 2)
        self.assertEqual(app.store.append_history.call_count, 2)

    def test_modifier_timeout_copies_without_injecting_keys(self):
        app = self.paste_app()
        with (mock.patch.object(windows.time, "monotonic", return_value=100) as clock,
              mock.patch.object(windows, "deliver") as deliver):
            app.on_result(app.job, "Synthetic transcript.")
            complete = app.root.after.call_args.args[1]
            clock.return_value = 101.1
            complete()
            deliver.assert_not_called()
        app.clipboard.write.assert_called_once_with("Synthetic transcript.")
        self.assertIn("Modifier key still held", app.status.set.call_args.args[0])
        self.assertEqual(app.state, "ready")

    def test_instruction_warning_survives_successful_delivery(self):
        app = self.paste_app()
        app.desktop.can_paste.return_value = True
        app.job.warning = "Instruction not understood; no spoken edit was applied."
        app.status.get.side_effect = lambda: app.status.set.call_args.args[0]
        with mock.patch.object(windows, "deliver", return_value=True):
            app.on_result(app.job, "Synthetic transcript.")
        self.assertIn("Pasted", app.status.get())
        self.assertIn(app.job.warning, app.status.get())
        self.assertEqual(app.last_text, "Synthetic transcript.")
        app.store.log.assert_any_call(app.job.warning)

    def test_focus_loss_during_wait_copies_without_pasting_into_new_window(self):
        app = self.paste_app()
        with mock.patch.object(windows, "deliver") as deliver:
            app.on_result(app.job, "Synthetic transcript.")
            complete = app.root.after.call_args.args[1]
            app.desktop.foreground.return_value = 456
            app.desktop.can_paste.return_value = True
            complete()
            deliver.assert_not_called()
        app.clipboard.write.assert_called_once_with("Synthetic transcript.")
        self.assertIn("Destination lost focus", app.status.set.call_args.args[0])

    def test_blocked_paste_preserves_unsupported_clipboard_formats(self):
        app = self.paste_app()
        app.desktop.foreground.return_value = 456
        app.clipboard.snapshot.side_effect = RuntimeError("Unsupported native handle")
        app.on_result(app.job, "Synthetic transcript.")
        app.clipboard.write.assert_not_called()
        self.assertEqual(app.last_text, "Synthetic transcript.")
        self.assertIn("Paste failed", app.status.set.call_args.args[0])

    def test_cancel_close_and_superseding_job_prevent_deferred_paste(self):
        for action in ("cancel", "close", "supersede"):
            with self.subTest(action=action), mock.patch.object(windows, "deliver") as deliver:
                app = self.paste_app()
                app.on_result(app.job, "Synthetic transcript.")
                complete = app.root.after.call_args.args[1]
                if action == "cancel":
                    app.cancel()
                elif action == "close":
                    app.closed = True
                else:
                    app.state = "ready"
                    app.start(456)
                app.desktop.can_paste.return_value = True
                complete()
                deliver.assert_not_called()
                app.clipboard.write.assert_not_called()
                app.store.append_history.assert_not_called()
                if action == "supersede":
                    self.assertEqual(app.state, "recording")

    def test_lost_keyboard_hook_keeps_button_recording_and_polling_available(self):
        app = self.app()
        app.closed = False
        app.keys, app.events = queue.Queue(), queue.Queue()
        app.listener = mock.Mock()
        app.listener.is_alive.return_value = False
        app.poll()
        self.assertEqual(app.state, "ready")
        app.toggle_recording()
        self.assertEqual(app.job.target, 0)
        app.poll()
        self.assertEqual(app.state, "recording")
        app.root.after.assert_called_with(30, app.poll)

    def test_no_audio_signal_is_reported_without_stopping_button_capture(self):
        app = self.app()
        app.closed = False
        app.keys, app.events = queue.Queue(), queue.Queue()
        app.listener = mock.Mock()
        app.start(0)
        capture = mock.Mock()
        capture.count.value = windows.SAMPLE_RATE * 4
        capture.level.return_value = 0.0
        app.worker.capture = capture
        app.poll()
        self.assertIn("signal is very low", app.ui.update_overlay.call_args.args[0])
        self.assertEqual(app.state, "recording")
        capture.level.return_value = 0.03
        app.poll()
        self.assertNotIn("signal is very low", app.ui.update_overlay.call_args.args[0])

    def test_record_button_starts_without_external_target_and_stops_once(self):
        app = self.app()
        app.toggle_recording()
        job = app.job
        self.assertEqual(job.target, 0)
        app.ui.show_overlay.assert_not_called()
        app.toggle_recording()
        app.toggle_recording()
        self.assertEqual(app.state, "working")
        self.assertEqual(app.worker.commands.put.call_args_list,
                         [mock.call(("start", job)), mock.call(("stop", job))])

    def test_button_result_never_copies_or_pastes_automatically(self):
        app = self.app()
        app.clipboard = mock.Mock()
        app.toggle_recording()
        with mock.patch.object(windows, "deliver") as deliver:
            app.on_result(app.job, "Button transcript.")
        deliver.assert_not_called()
        app.clipboard.write.assert_not_called()
        self.assertEqual(app.last_text, "Button transcript.")
        app.store.append_history.assert_called_once_with("Button transcript.")

    def test_stop_during_startup_and_repeated_release_queue_only_one_stop(self):
        app = self.app()
        app.start(123)
        job = app.job
        app.stop()
        app.stop()
        app.start(456)
        self.assertIs(app.job, job)
        self.assertEqual(app.state, "working")
        self.assertEqual(app.worker.commands.put.call_args_list,
                         [mock.call(("start", job)), mock.call(("stop", job))])

    def test_cancel_discards_and_stops_recording(self):
        app = self.app()
        app.start(123)
        app.cancel()
        self.assertTrue(app.job.cancelled.is_set())
        self.assertEqual(app.state, "working")
        app.worker.commands.put.assert_called_with(("stop", app.job))

    def test_old_recording_timer_cannot_stop_new_recording(self):
        app = self.app()
        old = windows.Job(123)
        app.start(456)
        app.stop_if_current(old)
        self.assertEqual(app.state, "recording")

    def test_cancelled_and_stale_results_never_reach_clipboard(self):
        app = self.app()
        app.start(123)
        app.cancel()
        app.closed = False
        app.keys = queue.Queue()
        app.events = queue.Queue()
        app.listener = mock.Mock()
        app.events.put(("result", windows.Job(456), "stale words"))
        app.events.put(("result", app.job, "cancelled words"))
        with mock.patch.object(windows, "deliver") as deliver:
            app.poll()
        deliver.assert_not_called()
        self.assertEqual(app.state, "ready")

    def test_quit_waits_for_model_worker_before_destroying_gui(self):
        app = self.app()
        app.closed = False
        app.listener = mock.Mock()
        app.mouse_listener = mock.Mock()
        app.selection_probe = None
        app.clipboard = mock.Mock()
        app.worker.thread.is_alive.return_value = True
        app.start(123)
        app.close()
        self.assertTrue(app.job.cancelled.is_set())
        app.worker.commands.put.assert_called_with(("quit", None))
        app.root.destroy.assert_not_called()
        app.worker.thread.is_alive.return_value = False
        app.finish_close()
        app.root.destroy.assert_called_once()

    def test_history_can_be_disabled_without_disabling_paste(self):
        app = self.app()
        app.settings.history_enabled = False
        app.keyboard = mock.Mock()
        app.controller = mock.Mock()
        app.clipboard = mock.Mock()
        app.start(123)
        with mock.patch.object(windows, "deliver", return_value=True) as deliver:
            app.on_result(app.job, "Synthetic transcript.")
        deliver.assert_called_once()
        app.store.append_history.assert_not_called()

    def test_selection_clipboard_failure_does_not_leave_app_stuck(self):
        app = self.app()
        app.start(123)
        app.stop()
        app.closed = False
        app.keys = queue.Queue()
        app.events = queue.Queue()
        app.listener = mock.Mock()
        app.keyboard, app.controller, app.clipboard = mock.Mock(), mock.Mock(), mock.Mock()
        app.clipboard.copy_selection.side_effect = RuntimeError("unsupported clipboard")
        app.events.put(("selection_needed", app.job, ""))
        app.poll()
        app.worker.commands.put.assert_called_with(("edit", app.job))
        self.assertEqual(app.job.selection, "")


class WorkerTests(unittest.TestCase):
    def setUp(self):
        loader = mock.patch.object(windows, "load_model", return_value=(mock.Mock(), "Test engine"))
        loader.start()
        self.addCleanup(loader.stop)

    def test_startup_events_precede_ready_and_failure_never_reports_ready(self):
        for fail in (False, True):
            worker = self.worker()
            worker.commands.put(("quit", None))

            def load(settings, progress, fail=fail):
                progress("Checking cache")
                progress("Loading model")
                if fail:
                    raise RuntimeError("Model unavailable")
                return mock.Mock(), "Test engine"

            with mock.patch.object(windows, "load_model", side_effect=load):
                worker.run()
            events = list(worker.events.queue)
            self.assertEqual([event[0] for event in events],
                             ["startup", "startup", "load_error" if fail else "ready"])

    def worker(self):
        options = windows.parse_args(["--offline"])
        return windows.Worker(options, queue.Queue())

    def test_two_consecutive_recordings_and_shutdown(self):
        worker = self.worker()
        first, second = windows.Job(123), windows.Job(456)
        for job in (first, second):
            worker.commands.put(("start", job))
            worker.commands.put(("stop", job))
        worker.commands.put(("quit", None))
        with (mock.patch.dict("sys.modules", {"faster_whisper": mock.Mock()}),
              mock.patch.object(windows, "Capture") as capture,
              mock.patch.object(windows, "transcribe", side_effect=["first", "second"])):
            worker.run()
        self.assertEqual(capture.call_count, 2)
        events = list(worker.events.queue)
        self.assertEqual([event for event in events if event[0] == "result"],
                         [("result", first, "first"), ("result", second, "second")])

    def test_stop_freezes_capture_during_preview_without_waiting_for_inference(self):
        import numpy as np

        worker = self.worker()
        app = AppStateTests().app()
        app.worker = worker
        entered, resume = threading.Event(), threading.Event()
        capture = mock.Mock()
        capture.count.value = 240000
        capture.stop.return_value = np.zeros(320000, dtype=np.float32)

        def preview(*_args):
            entered.set()
            if not resume.wait(5):
                raise RuntimeError("Test did not release preview")
            return "preview"

        with (mock.patch.dict("sys.modules", {"faster_whisper": mock.Mock()}),
              mock.patch.object(windows, "Capture", return_value=capture),
              mock.patch.object(windows, "transcribe", side_effect=preview),
              mock.patch.object(worker, "process_audio", return_value="final") as process):
            app.start(123)
            job = app.job
            worker.thread.start()
            try:
                self.assertEqual(worker.events.get(timeout=5)[0], "ready")
                self.assertEqual(worker.events.get(timeout=5)[0], "recording")
                worker.commands.put(("preview", job))
                self.assertTrue(entered.wait(5))
                app.stop()
                capture.request_stop.assert_called_once()
                self.assertEqual(job.stop_frame, 240000)
                self.assertEqual(app.state, "working")
                resume.set()
                self.assertEqual(worker.events.get(timeout=5)[0], "preview")
                self.assertEqual(worker.events.get(timeout=5), ("result", job, "final"))
                self.assertEqual(len(process.call_args.args[1]), 240000)
                self.assertEqual(job.parts, [])
            finally:
                resume.set()
                worker.commands.put(("quit", None))
                worker.thread.join(5)
        self.assertFalse(worker.thread.is_alive())

    def test_stop_before_startup_does_not_open_microphone_after_release(self):
        worker = self.worker()
        app = AppStateTests().app()
        app.worker = worker
        app.start(123)
        app.stop()
        worker.commands.put(("quit", None))
        with (mock.patch.dict("sys.modules", {"faster_whisper": mock.Mock()}),
              mock.patch.object(windows, "Capture") as capture):
            worker.run()
        capture.assert_not_called()
        self.assertIn(("result", app.job, ""), list(worker.events.queue))

    def test_button_recording_does_not_read_screen_context(self):
        worker = self.worker()
        worker.store = mock.Mock()
        worker.store.dictionary.return_value = []
        job = windows.Job(0)
        worker.commands.put(("start", job))
        worker.commands.put(("stop", job))
        worker.commands.put(("quit", None))
        with (mock.patch.dict("sys.modules", {"faster_whisper": mock.Mock()}),
              mock.patch.object(windows, "Capture"),
              mock.patch.object(windows, "transcribe", return_value="Button transcript."),
              mock.patch.object(windows, "ContextReader") as context):
            worker.run()
        context.assert_not_called()
        self.assertIn(("result", job, "Button transcript."), list(worker.events.queue))

    def test_cancel_before_microphone_opens_skips_capture_and_inference(self):
        worker = self.worker()
        job = windows.Job(123)
        job.cancelled.set()
        worker.commands.put(("start", job))
        worker.commands.put(("stop", job))
        worker.commands.put(("quit", None))
        with (mock.patch.dict("sys.modules", {"faster_whisper": mock.Mock()}),
              mock.patch.object(windows, "Capture") as capture,
              mock.patch.object(windows, "transcribe") as transcribe):
            worker.run()
        capture.assert_not_called()
        transcribe.assert_not_called()
        self.assertIn(("result", job, ""), list(worker.events.queue))

    def test_microphone_failure_does_not_prevent_next_recording(self):
        worker = self.worker()
        first, second = windows.Job(123), windows.Job(456)
        for job in (first, second):
            worker.commands.put(("start", job))
            worker.commands.put(("stop", job))
        worker.commands.put(("quit", None))
        failed, working = mock.Mock(), mock.Mock()
        failed.start.side_effect = RuntimeError("no microphone")
        import numpy as np

        working.stop.return_value = np.ones(8000, dtype=np.float32)
        with (mock.patch.dict("sys.modules", {"faster_whisper": mock.Mock()}),
              mock.patch.object(windows, "Capture", side_effect=[failed, working]),
              mock.patch.object(windows, "transcribe", return_value="recovered")):
            worker.run()
        events = list(worker.events.queue)
        self.assertIn(("error", first, "no microphone"), events)
        self.assertIn(("result", second, "recovered"), events)
        failed.close.assert_called_once()


class CaptureTests(unittest.TestCase):
    def test_microphone_picker_excludes_output_only_and_incompatible_inputs(self):
        device_api = mock.Mock()
        device_api.PortAudioError = RuntimeError
        device_api.query_devices.return_value = [
            {"name": "Speaker", "max_input_channels": 0, "hostapi": 0},
            {"name": "Remote Audio", "max_input_channels": 2, "hostapi": 0},
            {"name": "Remote Audio", "max_input_channels": 2, "hostapi": 1},
        ]
        device_api.query_hostapis.return_value = {"name": "MME"}
        device_api.check_input_settings.side_effect = [None, RuntimeError("Unsupported rate")]
        with mock.patch.dict("sys.modules", {"sounddevice": device_api}):
            self.assertEqual(windows_capture.microphone_choices(),
                             {None: "Windows default microphone", 1: "1: Remote Audio (MME)"})

    def capture(self):
        capture = windows_capture.Capture.__new__(windows_capture.Capture)
        capture.process = mock.Mock()
        capture.connection = mock.Mock()
        capture.child = mock.Mock()
        capture.started = False
        capture.count = SimpleNamespace(value=0)
        capture.stop_count = None
        capture.stop_lock = threading.Lock()
        return capture

    def test_startup_timeout_reaps_child(self):
        capture = self.capture()
        capture.connection.poll.return_value = False
        capture.process.is_alive.side_effect = [True, False, False]
        with self.assertRaisesRegex(RuntimeError, "startup timed out"):
            capture.start()
        capture.process.terminate.assert_called_once()
        capture.connection.close.assert_called_once()

    def test_stop_timeout_discards_instead_of_reading_live_memory(self):
        capture = self.capture()
        capture.started = True
        capture.process.is_alive.side_effect = [True, True, False, False]
        with self.assertRaisesRegex(RuntimeError, "did not stop"):
            capture.stop()
        capture.process.terminate.assert_called_once()

    def test_producer_error_discards_partial_recording(self):
        capture = self.capture()
        capture.started = True
        capture.process.is_alive.return_value = False
        capture.connection.poll.return_value = True
        capture.connection.recv.return_value = ("error", "Microphone interrupted")
        with self.assertRaisesRegex(RuntimeError, "Microphone interrupted"):
            capture.stop()
        capture.connection.close.assert_called_once()

    def test_success_copies_samples_before_releasing_resources(self):
        import numpy as np

        capture = self.capture()
        capture.started = True
        capture.process.is_alive.return_value = False
        capture.process.exitcode = 0
        capture.connection.poll.return_value = False
        capture.samples = np.array([0.25, 0.5, 0.0], dtype=np.float32)
        capture.count = SimpleNamespace(value=2)
        result = capture.stop()
        capture.samples[0] = 0
        np.testing.assert_array_equal(result, [0.25, 0.5])
        capture.connection.close.assert_called_once()

    def test_stop_request_freezes_samples_and_signals_only_once_before_join(self):
        import numpy as np

        capture = self.capture()
        capture.started = True
        capture.count.value = 1
        capture.samples = np.array([0.25, 0.5, 0.75], dtype=np.float32)
        self.assertEqual(capture.request_stop(), 1)
        capture.process.join.assert_not_called()
        capture.count.value = 3
        self.assertEqual(capture.request_stop(), 1)
        capture.process.is_alive.return_value = False
        capture.process.exitcode = 0
        capture.connection.poll.return_value = False
        self.assertEqual(capture.stop().tolist(), [0.25])
        capture.connection.send.assert_called_once_with("stop")

    def test_windows_pipe_closure_during_poll_is_normal_eof(self):
        import numpy as np

        capture = self.capture()
        capture.started = True
        capture.process.is_alive.return_value = False
        capture.process.exitcode = 0
        capture.connection.poll.side_effect = BrokenPipeError(109, "The pipe has been ended")
        capture.samples = np.array([0.25], dtype=np.float32)
        capture.count = SimpleNamespace(value=1)
        self.assertEqual(capture.stop().tolist(), [0.25])

    def test_real_spawn_shared_memory_and_second_recording(self):
        with mock.patch.object(windows_capture, "_record", synthetic_capture):
            for _ in range(2):
                capture = windows_capture.Capture()
                try:
                    capture.start()
                    self.assertEqual(capture.stop().tolist(), [0.25, 0.5])
                    self.assertFalse(capture.process.is_alive())
                finally:
                    capture.close()

    def test_real_stuck_child_is_terminated(self):
        with mock.patch.object(windows_capture, "_record", synthetic_capture):
            capture = windows_capture.Capture(device=-1)
            try:
                capture.process.start()
                capture.started = True
                capture.close()
                self.assertFalse(capture.process.is_alive())
            finally:
                capture.close()


if __name__ == "__main__":
    unittest.main()
