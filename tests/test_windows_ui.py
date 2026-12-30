"""Rendered Windows UI regressions using a disposable profile and no native input."""

import ast
import dataclasses
import os
import queue
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import kaho_windows as windows
from windows_desktop import Instance
from windows_features import Settings, Store

if os.name == "nt":
    import tkinter as tk
    from tkinter import ttk

    from windows_ui import CHOICES, PHASE_LABELS, UI


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


@unittest.skipUnless(os.name == "nt", "Windows Tk frontend")
class WindowsUITests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = tk.Tk()
        self.addCleanup(self.root.destroy)
        self.app = SimpleNamespace(
            root=self.root, state="ready", closed=False, last_text="",
            settings=Settings(offline=True, check_updates=False), store=Store(self.directory.name),
            toggle_recording=mock.Mock(), cancel=mock.Mock(), stop=mock.Mock(),
            copy_last=mock.Mock(), close=mock.Mock(), restart=mock.Mock(), hotkey=mock.Mock(),
        )
        with mock.patch.object(UI, "start_tray"):
            self.ui = UI(self.app)
        self.root.update()

    def test_record_and_cancel_controls_follow_state(self):
        self.ui.record_button.invoke()
        self.app.toggle_recording.assert_called_once()
        self.app.state = "recording"
        self.ui.status.set("Recording...")
        self.assertEqual(self.ui.record_button.cget("text"), "Stop recording")
        self.ui.cancel_button.invoke()
        self.app.cancel.assert_called_once()
        for state in ("working", "loading", "error"):
            self.app.state = state
            self.ui.status.set(state)
            self.ui.record_button.invoke()
        self.app.toggle_recording.assert_called_once()

    def test_startup_indicator_elapsed_and_ready_transition(self):
        self.app.state = "loading"
        self.ui.status.set("Downloading speech model")
        self.root.update()
        self.assertTrue(self.ui.startup_panel.winfo_ismapped())
        self.assertLessEqual(self.ui.startup_bar.winfo_height(), 4)
        self.assertTrue(self.ui.record_button.instate(["disabled"]))
        self.assertEqual(self.ui.detail.get(), "Downloading speech model")
        self.ui.startup_started -= 65
        self.root.after_cancel(self.ui.startup_timer)
        self.ui.tick_startup()
        self.assertIn("1:05", self.ui.startup_note.get())
        self.assertIn("still preparing", self.ui.startup_note.get())
        self.app.state = "ready"
        self.ui.status.set("Ready to dictate")
        self.root.update()
        self.assertFalse(self.ui.startup_panel.winfo_ismapped())
        self.assertIsNone(self.ui.startup_timer)
        self.assertTrue(self.ui.record_button.instate(["!disabled"]))
        self.assertTrue(self.ui.recording_panel.winfo_ismapped())
        self.assertTrue(self.ui.hint_label.winfo_ismapped())

    def test_startup_error_stops_activity_without_enabling_recording(self):
        self.app.state = "loading"
        self.ui.status.set("Checking cache")
        self.app.state = "error"
        self.ui.status.set("Speech model is not cached")
        self.assertFalse(self.ui.startup_active)
        self.assertIsNone(self.ui.startup_timer)
        self.assertTrue(self.ui.record_button.instate(["disabled"]))
        self.assertIn("not cached", self.ui.detail.get())
        self.root.update()
        self.assertTrue(self.ui.startup_panel.winfo_ismapped())
        self.assertFalse(self.ui.startup_track.winfo_ismapped())

    def test_compact_setup_hides_recording_chrome_and_preserves_full_error_details(self):
        self.root.geometry("500x680")
        self.root.update()
        normal_height = self.ui.recording_panel.winfo_height()
        failure = ("Model could not load (Speech model download failed. Check internet access to Hugging Face "
                   "and free disk space, then restart Kaho.). Check network/cache and restart.")
        for state, text in (("loading", ("Downloading speech model from Hugging Face. First setup can take "
                                        "several minutes; downloaded files are cached for future launches.")),
                            ("error", failure)):
            self.app.state = state
            self.ui.status.set(text)
            self.root.update()
            self.assertFalse(self.ui.recording_panel.winfo_ismapped())
            self.assertFalse(self.ui.hint_label.winfo_ismapped())
            self.assertTrue(self.ui.startup_panel.winfo_ismapped())
            self.assertLess(self.ui.startup_panel.winfo_height(), normal_height * 0.75)
            self.assertGreater(self.ui.transcript.winfo_height(), 160)
            self.assertEqual(self.ui.startup_restart_button.winfo_ismapped(), state == "error")
            for widget in descendants(self.ui.startup_panel):
                if widget.winfo_ismapped():
                    self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(),
                                         self.root.winfo_rootx() + self.root.winfo_width())
            with mock.patch("windows_ui.messagebox.showinfo") as details:
                self.ui.startup_details_button.invoke()
            self.assertEqual(details.call_args.args[1], text)
        self.ui.startup_restart_button.invoke()
        self.app.restart.assert_called_once()



    def test_hint_separates_right_shift_recording_from_left_shift_instruction(self):
        self.app.settings = dataclasses.replace(self.app.settings, hotkey="shift_r", trigger="toggle")
        self.ui.refresh_hint()
        self.assertIn("Tap Right Shift to start/stop", self.ui.hint.get())
        self.assertIn("Hold Left Shift: instruction. Release: dictation.", self.ui.hint.get())

    def test_left_alt_selection_updates_instruction_help_and_saved_binding(self):
        window = self.ui.settings()
        menus = [widget for widget in descendants(window) if isinstance(widget, ttk.Combobox)]
        hotkey = next(widget for widget in menus if "Left Alt" in widget.cget("values"))
        hotkey.set("Left Alt")
        trigger = next(widget for widget in menus if "Tap to start, tap to stop" in widget.cget("values"))
        trigger.set("Hold or tap to record")
        self.assertTrue(any(
            isinstance(widget, ttk.Label) and str(widget.cget("textvariable"))
            and "Hold Left Ctrl" in window.getvar(str(widget.cget("textvariable")))
            for widget in descendants(window)
        ))
        save = next(widget for widget in descendants(window)
                    if isinstance(widget, ttk.Button) and widget.cget("text") == "Save settings")
        save.invoke()
        self.assertEqual(self.app.store.load().hotkey, "alt_l")
        self.assertEqual(self.app.store.load().trigger, "both")
        self.assertIn("Hold Left Alt to record, or tap to start/stop", self.ui.hint.get())
        self.assertIn("Hold Left Ctrl: instruction", self.ui.hint.get())
        self.root.geometry("500x680")
        self.root.update()
        self.assertGreaterEqual(self.ui.transcript.winfo_height(), 60)

    def test_right_alt_selection_updates_prompt_help_and_preserves_combined_mode(self):
        self.app.settings = dataclasses.replace(self.app.settings, hotkey="alt_l", trigger="both")
        window = self.ui.settings()
        menus = [widget for widget in descendants(window) if isinstance(widget, ttk.Combobox)]
        hotkey = next(widget for widget in menus if "Right Alt" in widget.cget("values"))
        hotkey.set("Right Alt")
        self.assertTrue(any(
            isinstance(widget, ttk.Label) and str(widget.cget("textvariable"))
            and "Hold Right Shift" in window.getvar(str(widget.cget("textvariable")))
            for widget in descendants(window)
        ))
        save = next(widget for widget in descendants(window)
                    if isinstance(widget, ttk.Button) and widget.cget("text") == "Save settings")
        save.invoke()
        self.assertEqual(self.app.store.load().hotkey, "alt_r")
        self.assertEqual(self.app.store.load().trigger, "both")
        self.assertIn("Hold Right Alt to record, or tap to start/stop", self.ui.hint.get())
        self.assertIn("Hold Right Shift: instruction", self.ui.hint.get())

    def test_second_launch_restores_recording_window_instead_of_history(self):
        first, second = Instance(self.app.store.directory), Instance(self.app.store.directory)
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        self.assertTrue(first.acquire())
        self.assertFalse(second.acquire())
        self.app.ui = self.ui
        self.app.keys, self.app.events = queue.Queue(), queue.Queue()
        self.app.next_update = float("inf")
        self.app.listener = mock.Mock()
        self.app.poll = mock.Mock()
        for signal in ("show-window", "show-history"):
            with self.subTest(signal=signal):
                self.root.withdraw()
                request = self.app.store.directory / signal
                if signal == "show-history":
                    request.touch()
                self.assertTrue(request.exists())
                with mock.patch.object(self.ui, "history") as history:
                    windows.App.poll(self.app)
                    self.root.update()
                history.assert_not_called()
                self.assertFalse(request.exists())
                self.assertTrue(self.ui.record_button.winfo_ismapped())
                self.assertTrue(self.ui.transcript.winfo_ismapped())

    def test_transcript_and_preview_reset_on_cancel(self):
        self.app.last_text = "A completed synthetic transcript."
        self.ui.status.set("Ready.")
        self.assertEqual(self.ui.transcript.get("1.0", "end").strip(), self.app.last_text)
        self.ui.copy_button.invoke()
        self.app.copy_last.assert_called_once()
        self.app.state = "recording"
        self.ui.status.set("Recording...")
        self.ui.update_overlay("Recording 16.0s", preview="An incomplete preview.")
        self.assertIn("incomplete preview", self.ui.transcript.get("1.0", "end"))
        self.app.state = "ready"
        self.ui.status.set("Cancelled. Ready.")
        self.assertEqual(self.ui.transcript.get("1.0", "end").strip(), self.app.last_text)

    def test_shortcut_in_kaho_editor_inserts_transcript_once_without_self_paste(self):
        app = self.app
        app.ui, app.status = self.ui, self.ui.status
        app.desktop = windows.WindowsDesktop()
        app.desktop.instruction_held = mock.Mock(return_value=False)
        app.worker = mock.Mock()
        app.keyboard, app.controller, app.clipboard = mock.Mock(), mock.Mock(), mock.Mock()
        app.start = lambda target: windows.App.start(app, target)
        app.stop = lambda: windows.App.stop(app)
        app.frame = lambda: 0
        app.hotkey = windows.Hotkey(
            "shift_r", "toggle", lambda event: windows.App.on_key(app, *event),
            self.root.winfo_id,
        )

        def paste(text, *_args):
            # Native keystrokes arrive after on_result refreshes the editor.
            self.root.after(0, lambda: self.ui.transcript.insert("insert", text))
            return True

        app.clipboard.paste.side_effect = paste
        for _ in range(2):
            app.hotkey.press("shift_r")
            app.hotkey.release("shift_r")
        windows.App.on_result(app, app.job, "One synthetic transcript.")
        self.root.update()
        self.assertEqual(self.ui.transcript.get("1.0", "end-1c"), "One synthetic transcript.")
        self.assertEqual(app.job.target, 0)
        app.clipboard.paste.assert_not_called()
        app.clipboard.write.assert_not_called()

    def test_editable_text_copy_and_status_refresh_preserve_edits(self):
        self.app.clipboard = mock.Mock()
        self.app.status = self.ui.status
        self.app.copy_last.side_effect = lambda: windows.App.copy_last(self.app)
        self.ui.transcript.insert("1.0", "My corrected transcript.")
        self.root.update()
        self.ui.copy_button.invoke()
        self.app.clipboard.write.assert_called_once_with("My corrected transcript.")
        self.assertEqual(self.ui.transcript.get("1.0", "end-1c"), "My corrected transcript.")
        self.ui.status.set("Settings saved.")
        self.assertEqual(self.ui.transcript.get("1.0", "end-1c"), "My corrected transcript.")
        self.ui.select_transcript()
        self.assertEqual(self.ui.transcript.get("sel.first", "sel.last"), "My corrected transcript.")
        self.ui.transcript.delete("1.0", "end")
        self.root.update()
        self.assertEqual(str(self.ui.copy_button.cget("state")), "disabled")

    def test_cancelled_preview_restores_edited_draft_and_reenables_editor(self):
        self.ui.transcript.insert("1.0", "An edited draft.")
        self.root.update()
        self.app.state = "recording"
        self.ui.status.set("Recording...")
        self.ui.update_overlay("Recording", preview="Temporary live words.")
        self.assertEqual(str(self.ui.transcript.cget("state")), "disabled")
        self.app.state = "ready"
        self.ui.status.set("Cancelled.")
        self.root.update()
        self.assertEqual(self.ui.transcript.get("1.0", "end-1c"), "An edited draft.")
        self.assertEqual(str(self.ui.transcript.cget("state")), "normal")

    def test_named_microphone_selection_saves_device_index(self):
        with mock.patch("windows_ui.microphone_choices",
                        return_value={None: "Windows default microphone", 7: "7: Remote Audio (MME)"}):
            window = self.ui.settings()
        device = next(widget for widget in descendants(window)
                      if isinstance(widget, ttk.Combobox) and "7: Remote Audio (MME)" in widget.cget("values"))
        device.set("7: Remote Audio (MME)")
        save = next(widget for widget in descendants(window)
                    if isinstance(widget, ttk.Button) and widget.cget("text") == "Save settings")
        save.invoke()
        self.assertEqual(self.app.store.load().device, 7)

    def test_unavailable_microphone_is_preserved_when_driver_enumeration_fails(self):
        self.app.settings.device = 71
        with mock.patch("windows_ui.microphone_choices", side_effect=RuntimeError("Audio unavailable")):
            window = self.ui.settings()
        save = next(widget for widget in descendants(window)
                    if isinstance(widget, ttk.Button) and widget.cget("text") == "Save settings")
        save.invoke()
        self.assertEqual(self.app.store.load().device, 71)

    def test_speech_engine_override_is_saved_and_requests_restart(self):
        window = self.ui.settings()
        engine = next(widget for widget in descendants(window)
                      if isinstance(widget, ttk.Combobox) and "Native whisper.cpp" in widget.cget("values"))
        self.assertEqual(engine.get(), "Automatic (match this PC)")
        engine.set("CTranslate2 (x64)")
        save = next(widget for widget in descendants(window)
                    if isinstance(widget, ttk.Button) and widget.cget("text") == "Save settings")
        save.invoke()
        self.assertEqual(self.app.store.load().speech_engine, "ctranslate2")
        self.assertIn("Restart Kaho", self.ui.status.get())

    def test_writing_style_is_saved_without_changing_other_preferences(self):
        self.ui.mode.set("Structured")
        self.ui.change_mode()
        saved = self.app.store.load()
        self.assertEqual(saved.rewrite, "structured")
        self.assertTrue(saved.offline)
        self.assertFalse(saved.check_updates)

    def test_settings_offer_friendly_shortcuts_and_save_button_only_mode(self):
        window = self.ui.settings()
        self.root.update()
        menus = [widget for widget in descendants(window) if isinstance(widget, ttk.Combobox)]
        hotkey = next(widget for widget in menus if "Right Alt" in widget.cget("values"))
        self.assertNotIn("F8", hotkey.cget("values"))
        hotkey.set("No shortcut")
        save = next(widget for widget in descendants(window)
                    if isinstance(widget, ttk.Button) and widget.cget("text") == "Save settings")
        save.invoke()
        self.assertEqual(self.app.store.load().hotkey, "none")
        self.assertEqual(self.app.hotkey.key, "none")
        self.assertIn("record button", self.ui.hint.get())

    def test_main_controls_fit_minimum_window(self):
        self.root.geometry("500x680")
        self.root.update()
        self.assertGreaterEqual(self.ui.transcript.winfo_height(), 60)
        controls = [widget for widget in descendants(self.root) if isinstance(widget, ttk.Button)]
        setup_controls = (self.ui.startup_details_button, self.ui.startup_restart_button)
        for widget in [*(widget for widget in controls if widget not in setup_controls),
                       self.ui.transcript, self.ui.mode_choice]:
            with self.subTest(widget=widget):
                self.assertTrue(widget.winfo_ismapped())
                self.assertGreater(widget.winfo_height(), 15)
                self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(),
                                     self.root.winfo_rootx() + self.root.winfo_width())
                self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(),
                                     self.root.winfo_rooty() + self.root.winfo_height())

    def test_settings_controls_fit_all_tabs_at_minimum_size(self):
        for remote_session in (False, True):
            self.ui.remote_session = remote_session
            window = self.ui.settings()
            window.geometry("580x690")
            notebook = next(widget for widget in descendants(window) if isinstance(widget, ttk.Notebook))
            backend = next(widget for widget in descendants(window)
                           if isinstance(widget, ttk.Combobox) and "OpenAI" in widget.cget("values"))
            backend.set("OpenAI")
            for index in range(len(notebook.tabs())):
                notebook.select(index)
                self.root.update()
                for widget in descendants(window):
                    if isinstance(widget, (ttk.Button, ttk.Entry, ttk.Combobox, ttk.Checkbutton)):
                        if not widget.winfo_ismapped():
                            continue
                        with self.subTest(remote_session=remote_session, tab=index, widget=widget):
                            self.assertGreaterEqual(widget.winfo_height(), widget.winfo_reqheight())
                            self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(),
                                                 window.winfo_rooty() + window.winfo_height())
            window.destroy()

    def test_cloud_speech_requires_consent_and_footer_never_claims_local_audio(self):
        self.app.settings = Settings(check_updates=False)
        window = self.ui.settings()
        provider = next(widget for widget in descendants(window)
                        if isinstance(widget, ttk.Combobox) and "Deepgram" in widget.cget("values"))
        provider.set("OpenAI")
        save = next(widget for widget in descendants(window)
                    if isinstance(widget, ttk.Button) and widget.cget("text") == "Save settings")
        with (mock.patch("windows_ui.messagebox.askyesno", return_value=False) as consent,
              mock.patch("windows_ui.CloudClient.discover") as discover):
            save.invoke()
        consent.assert_called_once()
        discover.assert_not_called()
        self.assertEqual(self.app.settings.stt_backend, "local")
        window.destroy()
        self.app.settings = dataclasses.replace(self.app.settings, stt_backend="openai")
        self.ui.refresh_hint()
        self.assertEqual(self.ui.privacy_note.get(), "Cloud audio enabled")
        self.app.settings.offline = True
        self.ui.refresh_hint()
        self.assertEqual(self.ui.privacy_note.get(), "Audio stays local")

    def test_new_cloud_key_is_verified_before_vault_and_settings_writes(self):
        self.app.settings = Settings(check_updates=False)
        window = self.ui.settings()
        provider = next(widget for widget in descendants(window)
                        if isinstance(widget, ttk.Combobox) and "Deepgram" in widget.cget("values"))
        provider.set("OpenAI")
        entries = [widget for widget in descendants(window)
                   if isinstance(widget, ttk.Entry) and widget.cget("show") == "*"]
        entries[-1].insert(0, "synthetic-key")
        save = next(widget for widget in descendants(window)
                    if isinstance(widget, ttk.Button) and widget.cget("text") == "Save settings")
        steps = []
        with (mock.patch("windows_ui.messagebox.askyesno", return_value=True),
              mock.patch("windows_ui.CloudClient.discover", side_effect=lambda *_: steps.append("verify")),
              mock.patch("windows_features.Credentials.set", side_effect=lambda *_: steps.append("vault")),
              mock.patch.object(self.ui, "background", side_effect=lambda _window, work, done: done(work()))):
            save.invoke()
        self.assertEqual(steps, ["verify", "vault"])
        self.assertEqual(self.app.store.load().stt_backend, "openai")
        self.assertNotIn("synthetic-key", (self.app.store.directory / "settings.json").read_text())

    def test_report_preview_and_confirmation_are_required_and_log_is_opt_in(self):
        self.app.settings = Settings(check_updates=False)
        (self.app.store.directory / "kaho.log").write_text("Synthetic private log.")
        window = self.ui.report_bug()
        description = next(widget for widget in descendants(window) if isinstance(widget, tk.Text))
        description.insert("1.0", "Synthetic bug report.")
        review = next(widget for widget in descendants(window)
                      if isinstance(widget, ttk.Button) and widget.cget("text") == "Review and send")
        with (mock.patch("windows_ui.windows_services.send_report", return_value=7) as send,
              mock.patch("windows_ui.messagebox.showinfo"),
              mock.patch("windows_ui.messagebox.askyesno", return_value=False) as consent,
              mock.patch.object(self.ui, "background", side_effect=lambda _window, work, done: done(work()))):
            review.invoke()
            send.assert_not_called()
            preview = next(widget for widget in self.root.winfo_children()
                           if isinstance(widget, tk.Toplevel) and widget.title().startswith("Review bug report"))
            submit = next(widget for widget in descendants(preview)
                          if isinstance(widget, ttk.Button) and widget.cget("text") == "Send report")
            submit.invoke()
            send.assert_not_called()
            consent.return_value = True
            submit.invoke()
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0]["log"], "")
            self.assertNotIn("Synthetic private", str(send.call_args))

    def test_declining_an_update_never_downloads_or_launches_an_installer(self):
        self.app.settings = Settings(check_updates=False)
        update = {"version": "v3.0.0"}
        with (mock.patch("windows_ui.messagebox.askyesno", return_value=False),
              mock.patch.object(self.ui, "background") as background,
              mock.patch("windows_ui.os.startfile") as launch):
            self.ui.offer_update(update)
        background.assert_not_called()
        launch.assert_not_called()

    def test_manual_update_check_works_with_automatic_checks_disabled_but_not_offline(self):
        self.app.settings = Settings(check_updates=False)
        with mock.patch("windows_ui.threading.Thread") as thread:
            self.ui.check_updates(automatic=True)
            thread.assert_not_called()
            self.ui.check_updates()
            thread.return_value.start.assert_called_once()
            thread.reset_mock()
            self.app.settings = dataclasses.replace(self.app.settings, offline=True)
            self.ui.check_updates()
            thread.assert_not_called()

    def test_waveform_responds_to_audio_and_instruction_replaces_it(self):
        self.app.state = "recording"
        self.ui.status.set("Recording...")
        self.ui.update_overlay("Recording", elapsed=65)
        wave = self.ui.pill.find_withtag("wave")
        self.assertEqual(len(wave), 22)
        quiet = self.ui.pill.coords(wave[-1])
        self.assertEqual(self.ui.pill.itemcget("elapsed", "text"), "1:05")
        self.ui.update_overlay("Recording", level=0.2, elapsed=66)
        loud = self.ui.pill.coords(self.ui.pill.find_withtag("wave")[-1])
        self.assertGreater(loud[3] - loud[1], quiet[3] - quiet[1])
        self.ui.update_overlay("Instruction", instruction=True)
        self.assertEqual(self.ui.pill.find_withtag("wave"), ())
        self.assertEqual(self.ui.pill.itemcget("phase", "text"), PHASE_LABELS["instructing"])

    def test_overlay_is_compact_nonactivating_and_expands_only_for_live_words(self):
        import win32con
        import win32gui

        self.app.job = SimpleNamespace(target=self.root.winfo_id())
        self.app.state = "recording"
        self.ui.show_overlay()
        self.root.update()
        handle = win32gui.GetParent(self.ui.overlay.winfo_id())
        style = win32gui.GetWindowLong(handle, win32con.GWL_EXSTYLE)
        for flag in (win32con.WS_EX_NOACTIVATE, win32con.WS_EX_TOOLWINDOW,
                     win32con.WS_EX_TRANSPARENT, win32con.WS_EX_LAYERED):
            self.assertTrue(style & flag)
        self.assertEqual(self.ui.overlay.winfo_height(), 40)
        self.assertEqual(self.ui.overlay.winfo_width(), 260)
        self.ui.update_overlay("Recording", preview="A few synthetic words to show while speaking.", elapsed=17)
        self.root.update()
        self.assertEqual(self.ui.overlay.winfo_width(), 520)
        self.app.state = "ready"
        self.ui.update_overlay("Focus/modifier changed. Copied; use Ctrl+V.")
        self.root.update()
        self.assertEqual(self.ui.overlay.winfo_width(), 260)
        self.assertEqual(self.ui.overlay_pill.itemcget("phase", "text"), PHASE_LABELS["blocked"])
        self.ui.update_overlay("Your transcript is ready. Copy it whenever you like.")
        self.assertEqual(self.ui.overlay_pill.itemcget("phase", "text"), "Ready to copy")
        for reason in ("Destination lost focus.", "Modifier key still held."):
            self.ui.update_overlay(f"{reason} Copied; paste manually in your destination.")
            self.assertEqual(self.ui.overlay_pill.itemcget("phase", "text"), PHASE_LABELS["blocked"])
        self.app.state = "working"
        self.ui.update_overlay("Release Shift/Ctrl/Alt/Windows to paste.")
        self.assertEqual(self.ui.overlay_pill.itemcget("phase", "text"), "Release keys")
        self.ui.hide_overlay()
        self.assertFalse(self.ui.overlay.winfo_ismapped())

    def test_light_appearance_persists_and_renders_after_reopening(self):
        window = self.ui.settings()
        appearance = next(widget for widget in descendants(window)
                          if isinstance(widget, ttk.Combobox) and "Light" in widget.cget("values"))
        appearance.set("Light")
        save = next(widget for widget in descendants(window)
                    if isinstance(widget, ttk.Button) and widget.cget("text") == "Save settings")
        save.invoke()
        self.assertIn("Restart", self.ui.status.get())
        settings = self.app.store.load()
        self.assertEqual(settings.appearance, "light")
        self.assertEqual(dataclasses.replace(settings, appearance="dark"), Settings(offline=True, check_updates=False))
        reopened = tk.Toplevel(self.root)
        app = SimpleNamespace(**{**vars(self.app), "root": reopened, "settings": settings})
        with mock.patch.object(UI, "start_tray"):
            ui = UI(app)
        reopened.geometry("500x680")
        self.root.update()
        self.assertNotEqual(reopened.cget("background"), self.root.cget("background"))
        self.assertGreaterEqual(ui.transcript.winfo_height(), 60)
        self.assertTrue(ui.record_button.winfo_ismapped())
        reopened.destroy()


@unittest.skipUnless(os.name == "nt", "Windows Tk frontend")
class MacOSContractTests(unittest.TestCase):
    def test_windows_terminology_tracks_canonical_macos_labels(self):
        source = Path(__file__).resolve().parents[1] / "kaho.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        names = {"TRIGGERS", "REWRITE_MODES", "PHASE_LABELS"}
        values = {target.id: ast.literal_eval(node.value)
                  for node in tree.body if isinstance(node, ast.Assign)
                  for target in node.targets if isinstance(target, ast.Name) and target.id in names}
        self.assertEqual({key: CHOICES["trigger"][key] for key in values["TRIGGERS"]}, values["TRIGGERS"])
        self.assertEqual(CHOICES["rewrite"], values["REWRITE_MODES"])
        for phase in ("transcribing", "rewriting", "done", "instructing", "ready"):
            self.assertEqual(PHASE_LABELS[phase], values["PHASE_LABELS"][phase])


if __name__ == "__main__":
    unittest.main()
