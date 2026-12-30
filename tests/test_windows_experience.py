"""Windows parity acceptance with synthetic data and no live service or desktop input."""

import dataclasses
import hashlib
import importlib.util
import io
import json
import os
import queue
import tempfile
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

import cloud
import kaho_windows as windows
import windows_services as services
from windows_features import CloudClient, Credentials, Settings
from windows_selection import SelectionGesture


class SelectionGestureTests(unittest.TestCase):
    def setUp(self):
        self.now, self.target, self.events = 0.0, 123, []
        self.gesture = SelectionGesture(lambda: self.now, lambda: self.target, self.events.append)

    def hold(self):
        self.gesture.press("shift_r")
        self.now += 0.5
        self.gesture.tick(True)

    def test_hold_and_release_start_and_stop_once(self):
        self.hold()
        self.gesture.press("shift_r")
        self.gesture.tick(True)
        self.gesture.release("shift_r")
        self.gesture.release("shift_r")
        self.assertEqual(self.events, [("selection_prepare", 123), ("selection_stop", None)])

    def test_typing_selection_shortcuts_mouse_and_short_taps_never_start(self):
        for other in ("a", "left", "ctrl_l", "mouse:Button.left", "alt_r"):
            with self.subTest(other=other):
                self.setUp()
                self.gesture.press("shift_r")
                self.gesture.press(other)
                self.now = 1
                self.gesture.tick(True)
                self.assertEqual(self.events, [])
        self.setUp()
        self.gesture.press("shift_r")
        self.gesture.release("shift_r")
        self.now = 1
        self.gesture.tick(True)
        self.assertEqual(self.events, [])

    def test_changing_focus_or_typing_after_activation_cancels(self):
        self.hold()
        self.target = 456
        self.gesture.tick(True)
        self.assertEqual(self.events[-1], ("selection_cancel", None))
        self.assertFalse(self.gesture.active)
        self.setUp()
        self.hold()
        self.gesture.press("a")
        self.assertEqual(self.events[-1], ("selection_cancel", None))

    def test_busy_state_requires_a_fresh_press_and_alternate_binding_works(self):
        self.gesture.press("shift_r")
        self.now = 1
        self.gesture.tick(False)
        self.gesture.tick(True)
        self.assertFalse(self.events)
        self.gesture.release("shift_r")
        self.gesture.key = "ctrl_r"
        self.gesture.press("ctrl_r")
        self.now = 2
        self.gesture.tick(True)
        self.assertEqual(self.events, [("selection_prepare", 123)])

    def test_released_or_empty_selection_never_opens_microphone(self):
        app = windows.App.__new__(windows.App)
        app.selection_gesture, app.settings, app.state = self.gesture, Settings(), "ready"
        reader, app.desktop, app.start = mock.Mock(), mock.Mock(), mock.Mock()
        app.desktop.foreground.return_value = 123
        app.selection_probe = reader, 123, 0
        app.poll_selection()
        reader.close.assert_called_once()
        app.start.assert_not_called()
        self.hold()
        reader.take.return_value = {"selection": "", "editable": True}
        app.selection_probe = reader, 123, 0
        app.poll_selection()
        app.start.assert_not_called()
        reader.take.return_value = {"selection": "Selected sentence.", "editable": False}
        app.selection_probe = reader, 123, 0
        app.poll_selection()
        app.start.assert_called_once_with(123, selection=reader.take.return_value)

    def test_native_guard_requires_only_the_designated_modifier_and_no_mouse_button(self):
        desktop = windows.WindowsDesktop.__new__(windows.WindowsDesktop)
        desktop.user32 = mock.Mock()
        for held, expected in (({0xA1}, True), ({0xA1, 0xA2}, False), ({0xA1, 0x01}, False), (set(), False)):
            with self.subTest(held=held):
                desktop.user32.GetAsyncKeyState.side_effect = lambda key, held=held: 0x8000 if key in held else 0
                self.assertEqual(desktop.selection_held("shift_r"), expected)


class CloudExperienceTests(unittest.TestCase):
    def setUp(self):
        CloudClient._models.clear()
        self.vault = mock.Mock()
        self.vault.get.return_value = "synthetic-key"
        self.settings = Settings(stt_backend="openai", stt_url="https://gateway.example/v1")

    @unittest.skipUnless(os.name == "nt", "Windows Credential Manager adapter")
    def test_speech_keys_cannot_replace_or_delete_the_existing_rewrite_key(self):
        settings = Settings(backend="openai", stt_backend="openai")
        speech, rewrite = CloudClient(settings, "stt"), CloudClient(settings)
        with (mock.patch("win32cred.CredWrite") as write,
              mock.patch("win32cred.CredRead", return_value={"CredentialBlob": b"k\x00"}) as read,
              mock.patch("win32cred.CredDelete") as delete):
            for client in (speech, rewrite):
                client.credentials.set(client.profile, "synthetic")
                self.assertEqual(client.credentials.get(client.profile), "k")
                client.credentials.set(client.profile, "")
        names = [call.args[0]["TargetName"] for call in write.call_args_list]
        self.assertEqual(names, ["Kaho/stt/openai/https://api.openai.com", "Kaho/openai/https://api.openai.com"])
        self.assertEqual([call.args[0] for call in read.call_args_list], names)
        self.assertEqual([call.args[0] for call in delete.call_args_list], names)

    def test_auto_discovery_uses_gateway_key_and_caches_per_provider_and_kind(self):
        client = CloudClient(self.settings, "stt", self.vault)
        with mock.patch.object(client, "request", return_value={"data": [
                {"id": "gpt-4o-transcribe"}, {"id": "whisper-1"}]}) as request:
            self.assertEqual(client.resolve()[-1], "gpt-4o-transcribe")
            self.assertEqual(client.resolve()[-1], "gpt-4o-transcribe")
        request.assert_called_once()
        self.assertEqual(request.call_args.args[0], "https://gateway.example/v1/models")
        self.assertEqual(request.call_args.args[1]["Authorization"], "Bearer synthetic-key")
        self.assertNotEqual(Credentials.name(client.profile), Credentials.name(
            CloudClient(dataclasses.replace(self.settings, stt_url="https://other.example/v1"), "stt").profile))

    def test_explicit_model_does_not_discover_and_stale_auto_cache_refreshes(self):
        client = CloudClient(dataclasses.replace(self.settings, stt_model="whisper-1"), "stt", self.vault)
        with mock.patch.object(client, "discover") as discover:
            self.assertEqual(client.resolve()[-1], "whisper-1")
        discover.assert_not_called()
        client = CloudClient(self.settings, "stt", self.vault)
        with mock.patch.object(client, "request", return_value={"data": [{"id": "whisper-1"}]}) as request:
            client.resolve()
            with mock.patch("windows_features.time.monotonic", return_value=float("inf")):
                client.resolve()
        self.assertEqual(request.call_count, 2)

    def test_public_model_lists_verify_keys_at_the_configured_gateway_first(self):
        for provider, kind, check, catalog in (
                ("deepgram", "stt", "projects", {"stt": [{"architecture": "nova-3"}]}),
                ("openrouter", "rewrite", "key", {"data": [{"id": "openai/gpt-4.1"}]})):
            settings = Settings(backend=provider if kind == "rewrite" else "local",
                                api_url="https://gateway.example/v1/chat/completions",
                                stt_backend=provider if kind == "stt" else "local",
                                stt_url="https://gateway.example/v1")
            client = CloudClient(settings, kind, self.vault)
            with self.subTest(provider=provider), mock.patch.object(client, "request",
                                                                   side_effect=[{}, catalog]) as request:
                client.discover()
                self.assertEqual([call.args[0] for call in request.call_args_list],
                                 [f"https://gateway.example/v1/{check}", "https://gateway.example/v1/models"])

    @unittest.skipUnless(os.name == "nt", "Real Windows numpy runtime")
    def test_stt_upload_is_wav_with_opted_in_spelling_hints(self):
        import numpy as np

        client = CloudClient(dataclasses.replace(self.settings, stt_model="whisper-1"), "stt", self.vault)
        with mock.patch.object(client, "request", return_value={"text": "Synthetic transcript."}) as request:
            self.assertEqual(client.transcribe(np.ones(8000), 16000, "en", ["Contoso"]),
                             "Synthetic transcript.")
        url, headers, body = request.call_args.args
        self.assertEqual(url, "https://gateway.example/v1/audio/transcriptions")
        self.assertIn("multipart/form-data", headers["Content-Type"])
        self.assertIn(b"RIFF", body)
        self.assertIn(b"Contoso", body)

    def test_offline_blocks_discovery_before_reading_credentials(self):
        client = CloudClient(dataclasses.replace(self.settings, offline=True), "stt", self.vault)
        with mock.patch.object(client, "request") as request, self.assertRaises(cloud.CloudError):
            client.resolve()
        request.assert_not_called()
        self.vault.get.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Real Windows numpy runtime")
    def test_worker_cloud_failure_falls_back_and_offline_cancel_or_silence_never_upload(self):
        import numpy as np

        worker = windows.Worker(self.settings, queue.Queue())
        job = windows.Job(0, settings=self.settings)
        with (mock.patch.object(windows, "CloudClient") as client,
              mock.patch.object(windows, "transcribe", return_value="Local words.") as local):
            client.return_value.transcribe.side_effect = cloud.CloudError("HTTP 401")
            self.assertEqual(worker.decode(mock.Mock(), np.ones(8000), job, "Contoso"), "Local words.")
            self.assertIn("Cloud transcription unavailable", job.warning)
            self.assertEqual(local.call_count, 1)
            client.reset_mock()
            job.settings = dataclasses.replace(self.settings, offline=True)
            worker.decode(mock.Mock(), np.ones(8000), job, "")
            job.settings = self.settings
            worker.decode(mock.Mock(), np.zeros(8000), job, "")
            worker.decode(mock.Mock(), np.ones(100), job, "")
            job.cancelled.set()
            self.assertEqual(worker.decode(mock.Mock(), np.ones(8000), job, ""), "")
            client.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Real Windows numpy runtime")
    def test_standalone_edit_uses_captured_selection_with_rewrite_off(self):
        import numpy as np

        worker = windows.Worker(Settings(), queue.Queue())
        job = windows.Job(123, selection_only=True, selection="Thursday meeting.",
                          settings=Settings(), spans=[(0, 8000)])
        with (mock.patch.object(worker, "decode", side_effect=["Change Thursday to Friday.", ""]),
              mock.patch.object(worker.rewriter, "rewrite", return_value="Friday meeting.") as rewrite):
            self.assertEqual(worker.process_audio(mock.Mock(), np.ones(8000), job), "Friday meeting.")
        self.assertEqual(rewrite.call_args.args[:3], ("Thursday meeting.", job.settings,
                                                     "Change Thursday to Friday."))


class ReportingTests(unittest.TestCase):
    def test_payload_is_whitelisted_and_log_requires_explicit_input(self):
        settings = Settings(vocabulary="private dictionary", api_url="https://private.example/path")
        payload = services.report_payload(settings, "Synthetic problem.")
        self.assertEqual(payload["log"], "")
        self.assertNotIn("private", json.dumps(payload))
        self.assertEqual(services.report_payload(settings, "Problem", log="x" * 50000)["log"], "x" * 40000)
        with self.assertRaises(ValueError):
            services.report_payload(settings, " ")

    def test_offline_and_refusal_do_not_send_or_retry(self):
        payload = services.report_payload(Settings(), "Synthetic problem.")
        with mock.patch.object(services.urllib.request, "build_opener") as opener:
            with self.assertRaises(ValueError):
                services.send_report(payload, offline=True)
            opener.assert_not_called()
            opener.return_value.open.side_effect = urllib.error.HTTPError(
                services.REPORT_URL, 429, "limited", {}, None)
            with self.assertRaises(urllib.error.HTTPError):
                services.send_report(payload)
            opener.return_value.open.assert_called_once()

    def test_success_requires_confirmation_and_preserves_exact_reviewed_payload(self):
        payload = services.report_payload(Settings(), "Synthetic report.", "test@example.invalid")
        with mock.patch.object(services.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(b'{"ok":true,"id":7}')
            self.assertEqual(services.send_report(payload), 7)
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(json.loads(request.data), payload)
            opener.return_value.open.return_value = io.BytesIO(b'{"id":8}')
            with self.assertRaises(RuntimeError):
                services.send_report(payload)


class WindowsUpdateTests(unittest.TestCase):
    def release(self, version="v3.0.0"):
        name = f"Kaho-{version[1:]}-windows-x64.msix"
        return {"tag_name": version, "assets": [{"name": name, "digest": "sha256:" + "a" * 64, "size": 100,
                 "browser_download_url": f"{services.REPOSITORY}/releases/download/{version}/{name}"}]}

    def test_selects_newest_windows_package_not_mac_preview_or_downgrade(self):
        mac = {"tag_name": "v9.0.0", "assets": [{"name": "Kaho-9.0.0.dmg"}]}
        preview = {**self.release("v8.0.0"), "prerelease": True}
        self.assertEqual(services.choose_update([mac, preview, self.release(), self.release("v4.0.0")])["version"],
                         "v4.0.0")
        self.assertIsNone(services.choose_update([self.release("v1.0.0"), mac, preview]))

    def test_missing_integrity_or_external_url_never_offers_an_installer(self):
        for key, value in (("digest", None), ("size", 0), ("size", services.MAX_PACKAGE + 1),
                           ("browser_download_url", "https://other.example/app.msix"),
                           ("name", "Kaho-3.0.0-windows-x64-unsigned.msix")):
            with self.subTest(key=key):
                release = self.release()
                release["assets"][0][key] = value
                self.assertIsNone(services.choose_update([release]))

    def test_download_verifies_entire_package_and_cleans_partial_on_failure(self):
        data = b"synthetic signed-package fixture"
        update = {"url": "https://github.com/utsavanand/kaho/releases/download/v3.0.0/app.msix",
                  "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for body, cancel, succeeds in ((data, False, True), (data[:-1], False, False),
                                      (b"x" * len(data), False, False), (data, True, False)):
            with (self.subTest(body=body, cancel=cancel), tempfile.TemporaryDirectory() as directory,
                  mock.patch.object(services.urllib.request, "build_opener") as opener):
                opener.return_value.open.return_value = io.BytesIO(body)
                if succeeds:
                    path = services.download_update(update, directory)
                    self.assertEqual(path.read_bytes(), data)
                    self.assertEqual(path.suffix, ".msix")
                else:
                    with self.assertRaises((ValueError, RuntimeError)):
                        services.download_update(update, directory, cancelled=lambda cancel=cancel: cancel)
                    self.assertFalse(list(Path(directory).iterdir()))

    def test_redirect_to_untrusted_or_plaintext_host_is_rejected(self):
        handler = services.ReleaseRedirect()
        request = urllib.request.Request("https://github.com/utsavanand/kaho")
        for url in ("http://github.com/file", "https://evil.example/file", "https://user:pass@github.com/file"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                handler.redirect_request(request, None, 302, "", {}, url)

    def test_cancel_at_end_of_download_never_leaves_an_installable_file(self):
        data, cancelled = b"synthetic package", [False]
        update = {"url": "https://github.com/utsavanand/kaho/releases/download/v3.0.0/app.msix",
                  "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        with (tempfile.TemporaryDirectory() as directory,
              mock.patch.object(services.urllib.request, "build_opener") as opener):
            opener.return_value.open.return_value = io.BytesIO(data)
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                services.download_update(update, directory,
                    progress=lambda *_: cancelled.__setitem__(0, True), cancelled=lambda: cancelled[0])
            self.assertFalse(list(Path(directory).iterdir()))


@unittest.skipUnless(os.name == "nt", "Windows packaging with Pillow")
class MsixPreparationTests(unittest.TestCase):
    def test_manifest_version_publisher_escaping_and_modified_payload_rejection(self):
        spec = importlib.util.spec_from_file_location(
            "prepare_msix", Path(__file__).resolve().parents[1] / "packaging" / "prepare_msix.py")
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            (source / "Kaho.exe").write_bytes(b"synthetic executable")
            (source / "BUILD-INFO.json").write_text('{"version":"2.4.20-windows"}')
            manifest = "\n".join(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}"
                                 for path in source.iterdir())
            (source / "SHA256SUMS.txt").write_text(manifest)
            result = builder.prepare(source, root / "stage", "CN=Kaho & Friends")
            self.assertEqual(result["version"], "2.4.20.0")
            identity = ET.parse(root / "stage" / "AppxManifest.xml").find(f"{{{builder.FOUNDATION}}}Identity")
            self.assertEqual(identity.get("Publisher"), "CN=Kaho & Friends")
            (source / "Kaho.exe").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "changed"):
                builder.prepare(source, root / "rejected", "CN=Kaho")
            self.assertFalse((root / "rejected").exists())


if __name__ == "__main__":
    unittest.main()
