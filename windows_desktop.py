"""Windows desktop integration. No inference and no application-wide key suppression."""

import ctypes
import multiprocessing
import os
import struct
import time
from ctypes import wintypes


class ClipboardReadError(RuntimeError):
    """The clipboard cannot be preserved without discarding existing formats."""


class _KeyboardInput(ctypes.Structure):
    _fields_ = [("vk", wintypes.WORD), ("scan", wintypes.WORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]


class _MouseInput(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG), ("data", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]


class _InputData(ctypes.Union):
    _fields_ = [("keyboard", _KeyboardInput), ("mouse", _MouseInput)]


class _Input(ctypes.Structure):
    _fields_ = [("kind", wintypes.DWORD), ("data", _InputData)]


def is_remote_session():
    return os.name == "nt" and (
        os.environ.get("SESSIONNAME", "").upper().startswith("RDP")
        or bool(ctypes.windll.user32.GetSystemMetrics(0x1000))
    )


class WindowsDesktop:
    def __init__(self):
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.user32.GetForegroundWindow.argtypes = []
        self.user32.GetForegroundWindow.restype = wintypes.HWND
        self.user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        self.user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        self.user32.GetAsyncKeyState.restype = ctypes.c_short

    def foreground(self):
        return self.user32.GetForegroundWindow()

    def owns_window(self, target):
        process_id = wintypes.DWORD()
        return bool(target and self.user32.GetWindowThreadProcessId(target, ctypes.byref(process_id))
                    and process_id.value == os.getpid())

    def can_paste(self, target):
        return bool(target and self.foreground() == target and not any(
            self.user32.GetAsyncKeyState(key) & 0x8000
            for key in (0x10, 0x11, 0x12, 0x5B, 0x5C)
        ))

    def instruction_held(self, hotkey):
        keys = {"alt_r": (0xA1,), "alt_l": (0xA2,), "shift_r": (0xA0, 0xA3)}.get(
            hotkey, (0xA0, 0xA1))
        return any(self.user32.GetAsyncKeyState(key) & 0x8000 for key in keys)

    def selection_held(self, key):
        expected = 0xA3 if key == "ctrl_r" else 0xA1
        return bool(self.user32.GetAsyncKeyState(expected) & 0x8000) and not any(
            self.user32.GetAsyncKeyState(other) & 0x8000
            for other in (0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x5B, 0x5C, 0x01, 0x02, 0x04)
            if other != expected
        )

    def type_text(self, text, target):
        # Unicode packets do not use the clipboard or translate AltGr/layout shortcuts.
        encoded = text.encode("utf-16-le")
        units = struct.unpack(f"<{len(encoded) // 2}H", encoded)
        events = (_Input * (len(units) * 2))()
        for index, unit in enumerate(units):
            events[index * 2] = _Input(1, _InputData(keyboard=_KeyboardInput(0, unit, 0x0004, 0, 0)))
            events[index * 2 + 1] = _Input(1, _InputData(keyboard=_KeyboardInput(0, unit, 0x0006, 0, 0)))
        if not text or not self.can_paste(target):
            return False
        self.user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_Input), ctypes.c_int]
        self.user32.SendInput.restype = wintypes.UINT
        sent = self.user32.SendInput(len(events), events, ctypes.sizeof(_Input))
        if sent != len(events):
            raise RuntimeError("Text insertion was blocked or incomplete; check the destination before retrying.")
        return True


class Clipboard:
    def __init__(self, root, status):
        import win32clipboard

        self.api = win32clipboard
        self.root = root
        self.status = status
        self.pending = None

    def snapshot(self):
        # OleGetClipboard is a live proxy, not a snapshot. Re-publishing that proxy
        # after replacing the clipboard can recurse in OLE and overflow the stack.
        self.api.OpenClipboard()
        try:
            formats, current = [], 0
            while current := self.api.EnumClipboardFormats(current):
                formats.append(current)
            if self.api.IsClipboardFormatAvailable(self.api.CF_DIB) and self.api.CF_DIB not in formats:
                formats.append(self.api.CF_DIB)
            data = []
            for kind in formats:
                if kind in (2, 9, 0x82) and self.api.CF_DIB in formats:
                    continue  # Windows recreates bitmap/palette handles from the copied DIB.
                if kind in (2, 3, 9, 14, 0x80, 0x82, 0x83, 0x8E):
                    raise RuntimeError("Clipboard contains an unsupported native handle; use Copy last.")
                try:
                    value = self.api.GetClipboardData(kind)
                except self.api.error as error:
                    raise ClipboardReadError("Clipboard format cannot be read safely.") from error
                if kind == self.api.CF_HDROP:
                    # DROPFILES with a UTF-16 double-NUL-terminated file list.
                    value = struct.pack("<IiiII", 20, 0, 0, 0, 1) + (
                        "\0".join(value) + "\0\0").encode("utf-16-le")
                if not isinstance(value, (str, bytes)):
                    raise TypeError("Clipboard format cannot be safely preserved; use Copy last.")
                data.append((kind, value))
            return data
        finally:
            self.api.CloseClipboard()

    def sequence(self):
        return self.api.GetClipboardSequenceNumber()

    def write(self, text):
        self.api.OpenClipboard(self.root.winfo_id())
        try:
            self.api.EmptyClipboard()
            self.api.SetClipboardText(text, self.api.CF_UNICODETEXT)
            for name in ("CanIncludeInClipboardHistory", "CanUploadToCloudClipboard"):
                self.api.SetClipboardData(self.api.RegisterClipboardFormat(name), struct.pack("<I", 0))
        finally:
            self.api.CloseClipboard()

    def restore(self, previous, sequence):
        self.api.OpenClipboard(self.root.winfo_id())
        try:
            if self.sequence() != sequence:
                return False
            self.api.EmptyClipboard()
            for kind, value in previous:
                self.set_data(kind, value)
            return True
        finally:
            self.api.CloseClipboard()

    def set_data(self, kind, value):
        # pywin32 <=312 can interpret numeric strings/bytes as native handles.
        # Allocate explicitly so Windows owns copied bytes, never a parsed number.
        encoding = "mbcs" if kind == 1 else "oem" if kind == 7 else "utf-16-le"
        payload = value.encode(encoding) if isinstance(value, str) else value
        if kind in (1, 7, 13):
            payload += b"\0\0" if kind == 13 else b"\0"
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        kernel.GlobalAlloc.restype = wintypes.HGLOBAL
        kernel.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel.GlobalLock.restype = ctypes.c_void_p
        kernel.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        kernel.GlobalFree.argtypes = [wintypes.HGLOBAL]
        kernel.GlobalFree.restype = wintypes.HGLOBAL
        handle = kernel.GlobalAlloc(0x0042, max(1, len(payload)))  # MOVEABLE | ZEROINIT
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            address = kernel.GlobalLock(handle)
            if not address:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                ctypes.memmove(address, payload, len(payload))
            finally:
                kernel.GlobalUnlock(handle)
            self.api.SetClipboardData(kind, handle)
            handle = None  # Ownership transfers only on success.
        finally:
            if handle:
                kernel.GlobalFree(handle)

    def restore_pending(self):
        if self.pending is None:
            return
        previous, sequence = self.pending
        self.pending = None
        try:
            self.restore(previous, sequence)
        except Exception:  # noqa: BLE001 - restoration must not crash the GUI or log clipboard data
            self.status("Clipboard restore failed; the transcript is still available in History.")

    def paste(self, text, target, desktop, keyboard, controller):
        self.restore_pending()
        try:
            previous = self.snapshot()
        except ClipboardReadError:
            if not desktop.type_text(text, target):
                raise ClipboardReadError("Focus or modifiers changed; the clipboard was left untouched.")
            return True
        self.write(text)
        sequence = self.sequence()
        if not desktop.can_paste(target):
            return False
        self.pending = (previous, sequence)
        try:
            with controller.pressed(keyboard.Key.ctrl):
                controller.press("v")
                controller.release("v")
        except Exception:
            self.restore_pending()
            raise
        self.root.after(1500, lambda: self.restore_pending()
                        if self.pending is not None and self.pending[1] == sequence else None)
        return True

    def copy_selection(self, target, desktop, keyboard, controller, complete):
        self.restore_pending()
        if not desktop.can_paste(target):
            complete("")
            return
        previous, sequence = self.snapshot(), self.sequence()
        with controller.pressed(keyboard.Key.ctrl):
            controller.press("c")
            controller.release("c")
        deadline = time.monotonic() + 0.4

        def finish():
            if not desktop.can_paste(target):
                complete("")
                return
            changed = self.sequence() != sequence
            if not changed and time.monotonic() < deadline:
                self.root.after(20, finish)
                return
            text = ""
            if changed:
                current = self.sequence()
                try:
                    self.api.OpenClipboard()
                    try:
                        if self.api.IsClipboardFormatAvailable(self.api.CF_UNICODETEXT):
                            text = self.api.GetClipboardData(self.api.CF_UNICODETEXT)
                    finally:
                        self.api.CloseClipboard()
                    self.restore(previous, current)
                except Exception:  # noqa: BLE001 - selected text is optional, never log it
                    self.status("Could not read the selection; no edit will be pasted.")
                    text = ""
            complete(text[:12000])

        self.root.after(20, finish)


def _read_context(connection, target, own_pid, screen_words):
    selected, texts, editable = None, [], False
    try:
        import uiautomation as auto

        focused = auto.GetFocusedControl()
        if not focused or focused.ProcessId == own_pid:
            connection.send({})
            return
        top = focused.GetTopLevelControl()
        if not top or top.NativeWindowHandle != target or focused.IsPassword:
            connection.send({"protected": True})
            return
        pattern = focused.GetTextPattern()
        if pattern:
            selected = "".join(item.GetText(12000) for item in pattern.GetSelection())[:12000]
        value_pattern = focused.GetValuePattern()
        editable = bool(value_pattern and not value_pattern.IsReadOnly)
        if screen_words:
            pending, count, size = [top], 0, 0
            while pending and count < 150 and size < 8000:
                control = pending.pop()
                count += 1
                if control.IsOffscreen or control.IsPassword:
                    continue
                name = control.Name[:500]
                if name:
                    texts.append(name)
                    size += len(name)
                pattern = control.GetTextPattern()
                if pattern:
                    for text_range in pattern.GetVisibleRanges()[:5]:
                        value = text_range.GetText(min(2000, max(0, 8000 - size)))
                        texts.append(value)
                        size += len(value)
                pending.extend(reversed(control.GetChildren()[:40]))
        connection.send({"selection": selected, "texts": texts, "editable": editable})
    except Exception:  # noqa: BLE001 - unsupported/hung accessibility providers are optional context
        connection.send({"selection": selected, "texts": texts, "editable": editable})
    finally:
        connection.close()


class ContextReader:
    """A slow or broken UI Automation provider cannot block dictation."""

    def __init__(self, target, screen_words):
        context = multiprocessing.get_context("spawn")
        self.connection, child = context.Pipe(duplex=False)
        self.process = context.Process(target=_read_context,
                                       args=(child, target, os.getpid(), screen_words), daemon=True)
        self.process.start()
        child.close()

    def take(self):
        try:
            if self.connection.poll(0):
                return self.connection.recv()
            return {}
        except (EOFError, OSError):
            return {}
        finally:
            self.close()

    def close(self):
        if self.process.is_alive():
            self.process.terminate()
        self.process.join(0.5)
        if self.process.is_alive():
            self.process.kill()
            self.process.join(0.5)
        self.connection.close()


class Instance:
    def __init__(self, directory):
        self.directory = directory
        self.file = None

    def acquire(self):
        import msvcrt

        self.file = (self.directory / "instance.lock").open("a+b")
        if os.fstat(self.file.fileno()).st_size == 0:
            self.file.write(b"0")
            self.file.flush()
        self.file.seek(0)
        try:
            msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            self.file.close()
            self.file = None
            (self.directory / "show-window").touch()
            return False
        return True

    def close(self):
        if self.file:
            self.file.close()
            self.file = None
