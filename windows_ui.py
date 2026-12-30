"""Tk settings/history, a non-activating recording pill, and a Windows tray icon."""

import ctypes
import dataclasses
import json
import math
import os
import platform
import threading
import time
import tkinter as tk
import urllib.parse
import webbrowser
from collections import deque
from tkinter import font as tkfont
from tkinter import messagebox, ttk

import cloud
import windows_services
from windows_capture import microphone_choices
from windows_desktop import is_remote_session
from windows_features import (
    BACKEND_DEFAULTS,
    BACKENDS,
    HOTKEYS,
    LANGUAGES,
    MODES,
    STT_BACKENDS,
    VERSION,
    CloudClient,
)


@dataclasses.dataclass(frozen=True)
class Palette:
    bg: str
    surface: str
    ink: str
    muted: str
    accent: str
    accent_ink: str
    tint: str
    border: str


# Kaho's website/demo tokens; use installed Windows fonts instead of fetching web fonts.
PALETTES = {
    "dark": Palette("#0e0d0b", "#171512", "#f2ede4", "#b1a99c",
                    "#ff6b3d", "#1a0c06", "#1f1c18", "#2c2823"),
    "light": Palette("#f6f1e7", "#fffcf6", "#1c1915", "#5e574d",
                     "#d2461b", "#fffaf3", "#efe8db", "#ddd3c3"),
}
PILL_BG = "#15130f"
PILL_INK = "#e9e3d8"

CHOICES = {
    "hotkey": dict(zip(HOTKEYS, ("Right Alt", "Right Ctrl", "Right Shift", "Left Alt", "No shortcut"))),
    "trigger": {"hold": "Hold to dictate", "toggle": "Tap to start, tap to stop",
                "both": "Hold or tap to record"},
    "language": dict(zip(LANGUAGES, ("Auto-detect", "English", "Hindi", "Spanish", "French",
                                    "German", "Portuguese", "Italian", "Japanese", "Chinese"))),
    "rewrite": dict(zip(MODES, ("Off", "Clean up", "Structured", "Caveman"))),
    "backend": {key: "On this PC" if key == "local" else cloud.PROVIDERS[key]["label"] for key in BACKENDS},
    "stt_backend": {key: "On this PC" if key == "local" else cloud.PROVIDERS[key]["label"] for key in STT_BACKENDS},
    "appearance": {"dark": "Dark", "light": "Light"},
    "speech_engine": {"auto": "Automatic (match this PC)", "ctranslate2": "CTranslate2 (x64)",
                      "whispercpp": "Native whisper.cpp"},
}

PHASE_LABELS = {
    "transcribing": "Transcribing\u2026",
    "rewriting": "Rewriting\u2026",
    "done": "Pasted",
    "blocked": "Not pasted - Ctrl+V",
    "instructing": "Instruction\u2026",
    "ready": "Ready to dictate",
    "starting": "Opening microphone\u2026",
    "copy": "Ready to copy",
    "cancelled": "Cancelled",
    "error": "See Kaho for details",
}


def instruction_label(hotkey):
    return {"alt_r": "Right Shift", "alt_l": "Left Ctrl"}.get(hotkey, "Left Shift")


def app_icon():
    """Rasterize the seven-bar mark from assets/logo.svg with the existing Pillow dependency."""
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (256, 256))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((25, 25, 231, 231), radius=46, fill="#20263f")
    for x, y, length, color in ((286, 476, 72, "#f2f5fd"), (368, 404, 216, "#f2f5fd"),
                                 (450, 350, 324, "#f2f5fd"), (532, 396, 232, "#dbe3f8"),
                                 (614, 442, 140, "#9fbaf9"), (696, 472, 80, "#7aa2f7"),
                                 (778, 500, 24, "#7aa2f7")):
        draw.rounded_rectangle(((x - 20) / 4, (y - 20) / 4, (x + 20) / 4, (y + length + 20) / 4),
                               radius=5, fill=color)
    return image.resize((64, 64), Image.Resampling.LANCZOS)


class RecordingPill(tk.Canvas):
    """The macOS pill's 22 audio bars, timer and phase dots, without taking input focus."""

    def __init__(self, parent, background):
        super().__init__(parent, width=260, height=40, bg=background, highlightthickness=0, takefocus=0)
        self.levels = deque([0.0] * 22, maxlen=22)
        self.phase, self.elapsed, self.preview, self.ticks = "ready", 0, "", 0
        self.text_font = tkfont.Font(self, family="Segoe UI", size=10)
        self.timer_font = tkfont.Font(self, family="Consolas", size=10)
        self.bind("<Configure>", lambda _event: self.draw())

    def render(self, phase, level=0, elapsed=0, preview=""):
        if phase != self.phase:
            self.levels = deque([0.0] * 22, maxlen=22)
        self.phase, self.elapsed, self.preview = phase, elapsed, preview
        self.levels.append(min(1.0, max(0.0, level * 4)))
        self.ticks += 1
        self.draw()

    def draw(self):
        self.delete("all")
        width = max(40, self.winfo_width())
        self.create_oval(0, 0, 40, 40, fill=PILL_BG, outline="")
        self.create_rectangle(20, 0, width - 20, 40, fill=PILL_BG, outline="")
        self.create_oval(width - 40, 0, width, 40, fill=PILL_BG, outline="")
        if self.phase == "recording":
            self.create_oval(14, 16, 22, 24, fill="#ff453a", outline="", tags="indicator")
            for index, level in enumerate(self.levels):
                height = 2.5 + level * 20
                x = 32 + index * 4.6
                self.create_line(x, 20 - height / 2, x, 20 + height / 2, width=3,
                                 capstyle="round", fill=PILL_INK, tags="wave")
            seconds = max(0, int(self.elapsed))
            timer = f"{seconds // 60}:{seconds % 60:02d}"
            self.create_text(width - 12, 20, text=timer, anchor="e", font=self.timer_font,
                             fill="#e9b65c" if seconds >= 120 else "#b1a99c", tags="elapsed")
            words = self.preview.split()[-8:]
            room = width - 150 - self.timer_font.measure(timer)
            while words and self.text_font.measure(" ".join(words)) > room:
                words.pop(0)
            self.create_text(142, 20, text=" ".join(words), anchor="w", fill=PILL_INK,
                             font=self.text_font, tags="preview")
        else:
            color = ("#e9b65c" if self.phase in ("blocked", "instructing", "error") else
                     "#6fdc9a" if self.phase in ("ready", "done", "copy") else "#7aa2f7")
            for index in range(3):
                radius = 3 if self.phase in ("ready", "done", "copy", "blocked", "error", "cancelled") else (
                    2 + (1 + math.sin(self.ticks * 0.28 - index * 0.9)) / 2)
                x = 17 + index * 11
                self.create_oval(x - radius, 20 - radius, x + radius, 20 + radius,
                                 fill=color, outline="", tags="indicator")
            self.create_text(54, 20, text=PHASE_LABELS.get(self.phase, self.phase), anchor="w",
                             fill=PILL_INK, font=self.text_font, tags="phase")


class UI:
    def __init__(self, app):
        from PIL import ImageTk

        self.app, self.root = app, app.root
        self.remote_session = is_remote_session()
        self.theme = colors = PALETTES[app.settings.appearance]
        self.tray = None
        self.overlay = None
        self.overlay_width = 260
        self.live_preview = ""
        self.elapsed = 0
        self.rendered_text = None
        self.preview_active = False
        self.startup_started = time.monotonic()
        self.startup_timer = None
        self.startup_active = False
        self.status = tk.StringVar(value="Starting Kaho. Checking the speech engine and model cache...")
        self.detail = tk.StringVar(value=self.status.get())
        self.root.title("Kaho")
        self.root.geometry("560x720")
        self.root.minsize(500, 680)
        self.root.configure(bg=colors.bg)
        self.icon = ImageTk.PhotoImage(app_icon(), master=self.root)
        self.root.iconphoto(True, self.icon)
        self.configure_styles()
        shell = ttk.Frame(self.root, padding=(28, 16))
        shell.pack(fill="both", expand=True)
        header = ttk.Frame(shell)
        header.pack(fill="x", pady=(0, 16))
        ttk.Button(header, text="Settings", command=self.settings).pack(side="right")
        ttk.Label(header, text="Kaho", style="Brand.TLabel").pack(anchor="w")
        ttk.Label(header, text="\u0915\u0939\u094b /k\u0259\u00b7ho/ - say it",
                  style="Muted.TLabel").pack(anchor="w", pady=(4, 0))

        card = ttk.Frame(shell, style="Card.TFrame", padding=(24, 10))
        card.pack(fill="x")
        self.recording_panel = ttk.Frame(card, style="Card.TFrame")
        self.recording_panel.pack(fill="x")
        self.headline = tk.StringVar(value="Say it.")
        self.subheadline = tk.StringVar(value="It's typed.")
        ttk.Label(self.recording_panel, textvariable=self.headline, style="Title.Card.TLabel").pack()
        ttk.Label(self.recording_panel, textvariable=self.subheadline, style="Accent.Card.TLabel").pack()
        ttk.Label(self.recording_panel, text="Record here. Copy your words anywhere.",
                  style="Muted.Card.TLabel").pack(pady=(4, 8))
        controls = ttk.Frame(self.recording_panel, style="Card.TFrame")
        controls.pack()
        self.record_button = ttk.Button(controls, text="Getting ready...", style="Accent.TButton",
                                        command=app.toggle_recording, state="disabled")
        self.record_button.pack(side="left")
        self.cancel_button = ttk.Button(controls, text="Cancel", command=app.cancel, state="disabled")
        self.cancel_button.pack(side="left", padx=(8, 0))
        self.pill = RecordingPill(self.recording_panel, colors.surface)
        self.pill.pack(pady=(12, 8))
        ttk.Label(self.recording_panel, textvariable=self.detail, style="Muted.Card.TLabel",
                  wraplength=380, justify="center", anchor="center").pack(fill="x")
        self.startup_panel = ttk.Frame(card, style="Card.TFrame")
        self.startup_title = tk.StringVar()
        ttk.Label(self.startup_panel, textvariable=self.startup_title,
                  style="Setup.Card.TLabel").pack(anchor="w")
        self.startup_summary = tk.StringVar()
        ttk.Label(self.startup_panel, textvariable=self.startup_summary, style="Muted.Card.TLabel",
                  wraplength=360, justify="left").pack(anchor="w", pady=(4, 8))
        self.startup_track = ttk.Frame(self.startup_panel, height=3, style="Card.TFrame")
        self.startup_track.pack_propagate(False)
        self.startup_bar = ttk.Progressbar(self.startup_track, mode="indeterminate",
                                          style="Setup.Horizontal.TProgressbar")
        self.startup_bar.pack(fill="both", expand=True)
        self.startup_note = tk.StringVar()
        self.startup_actions = ttk.Frame(self.startup_panel, style="Card.TFrame")
        self.startup_activity = ttk.Label(self.startup_actions, textvariable=self.startup_note,
                                          style="Muted.Card.TLabel")
        self.startup_details_button = ttk.Button(
            self.startup_actions, text="Details", command=self.startup_details, style="Setup.TButton")
        self.startup_details_button.pack(side="left")
        self.startup_restart_button = ttk.Button(
            self.startup_actions, text="Restart Kaho", command=app.restart, style="Setup.TButton")
        self.hint = tk.StringVar()
        self.hint_label = ttk.Label(shell, textvariable=self.hint, style="Muted.TLabel", wraplength=420,
                                    justify="center", anchor="center")
        self.hint_label.pack(fill="x", pady=10)

        style_row = ttk.Frame(shell)
        self.style_row = style_row
        style_row.pack(fill="x", pady=(0, 14))
        ttk.Label(style_row, text="Rewrite").pack(side="left")
        self.mode = tk.StringVar()
        self.mode_choice = ttk.Combobox(style_row, textvariable=self.mode, state="readonly",
                                        values=list(CHOICES["rewrite"].values()), width=17)
        self.mode_choice.pack(side="right")
        self.mode_choice.bind("<<ComboboxSelected>>", self.change_mode)

        transcript_card = ttk.Frame(shell, style="Card.TFrame", padding=12)
        transcript_card.pack(fill="both", expand=True)
        transcript_header = ttk.Frame(transcript_card, style="Card.TFrame")
        transcript_header.pack(fill="x", pady=(0, 10))
        ttk.Label(transcript_header, text="TRANSCRIPT - EDIT BEFORE COPYING",
                  style="Eyebrow.Card.TLabel").pack(side="left")
        self.copy_button = ttk.Button(transcript_header, text="Copy", command=self.copy_transcript, state="disabled")
        self.copy_button.pack(side="right")
        editor = ttk.Frame(transcript_card, style="Card.TFrame")
        editor.pack(fill="both", expand=True)
        self.transcript = tk.Text(editor, height=4, wrap="word", borderwidth=0, undo=True, maxundo=100,
                                  highlightthickness=1, highlightbackground=colors.border,
                                  highlightcolor=colors.accent, insertbackground=colors.ink,
                                  bg=colors.surface, fg=colors.ink, font=("Segoe UI", 11),
                                  padx=0, pady=4, spacing3=4, selectbackground=colors.tint,
                                  selectforeground=colors.ink)
        scroll = ttk.Scrollbar(editor, orient="vertical", command=self.transcript.yview)
        scroll.pack(side="right", fill="y")
        self.transcript.configure(yscrollcommand=scroll.set)
        self.transcript.pack(side="left", fill="both", expand=True)
        self.transcript.bind("<<Modified>>", self.transcript_changed)
        self.transcript.bind("<Control-a>", self.select_transcript)
        footer = ttk.Frame(shell)
        footer.pack(side="bottom", fill="x", pady=(14, 0), before=transcript_card)
        for label, command in (("History", self.history), ("Dictionary", self.dictionary)):
            ttk.Button(footer, text=label, style="Link.TButton", command=command).pack(side="left")
        ttk.Button(footer, text="Quit", style="Link.TButton", command=app.close).pack(side="right")
        self.privacy_note = tk.StringVar()
        ttk.Label(footer, textvariable=self.privacy_note, style="Muted.TLabel").pack(side="right", padx=8)
        self.root.bind("<Control-comma>", lambda _event: self.settings())
        self.root.protocol("WM_DELETE_WINDOW", self.hide_or_quit)
        self.status.trace_add("write", lambda *_args: self.refresh_state())
        self.refresh_hint()
        self.refresh_state()
        self.start_tray()

    def configure_styles(self):
        colors = self.theme
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", font=("Segoe UI", 10), background=colors.bg, foreground=colors.ink,
                        bordercolor=colors.border, lightcolor=colors.border, darkcolor=colors.border)
        style.configure("TFrame", background=colors.bg)
        style.configure("TLabel", background=colors.bg)
        style.configure("Muted.TLabel", foreground=colors.muted)
        style.configure("Brand.TLabel", font=("Georgia", 24))
        style.configure("Card.TFrame", background=colors.surface)
        style.configure("Card.TLabel", background=colors.surface)
        style.configure("Muted.Card.TLabel", foreground=colors.muted, background=colors.surface)
        style.configure("Setup.Card.TLabel", font=("Segoe UI Semibold", 13), background=colors.surface)
        style.configure("Setup.Horizontal.TProgressbar", thickness=3, background=colors.accent,
                        troughcolor=colors.border, borderwidth=0)
        style.configure("Title.Card.TLabel", font=("Georgia", 26), background=colors.surface)
        style.configure("Accent.Card.TLabel", font=("Georgia", 26, "italic"),
                        foreground=colors.accent, background=colors.surface)
        style.configure("Eyebrow.Card.TLabel", font=("Consolas", 9),
                        foreground=colors.muted, background=colors.surface)
        style.configure("TButton", background=colors.surface, foreground=colors.ink, borderwidth=0,
                        padding=(12, 8), focusthickness=1, focuscolor=colors.accent)
        style.map("TButton", background=[("active", colors.tint)], foreground=[("disabled", colors.muted)])
        style.configure("Accent.TButton", background=colors.accent, foreground=colors.accent_ink,
                        font=("Segoe UI Semibold", 11), padding=(24, 12), focuscolor=colors.ink)
        style.map("Accent.TButton", background=[("disabled", colors.border), ("active", colors.accent)],
                  foreground=[("disabled", colors.muted)])
        style.configure("Link.TButton", background=colors.bg, foreground=colors.muted, padding=(8, 5))
        style.configure("Setup.TButton", padding=(8, 4), background=colors.tint)
        style.configure("TCombobox", padding=7, fieldbackground=colors.surface, arrowcolor=colors.muted,
                        background=colors.tint, bordercolor=colors.border)
        style.map("TCombobox", fieldbackground=[("readonly", colors.surface)],
                  selectbackground=[("readonly", colors.surface)], selectforeground=[("readonly", colors.ink)],
                  foreground=[("disabled", colors.muted)])
        style.configure("TEntry", padding=7, fieldbackground=colors.surface, bordercolor=colors.border,
                        insertcolor=colors.ink)
        style.configure("TNotebook", background=colors.bg, borderwidth=0)
        style.configure("TNotebook.Tab", padding=(14, 10), background=colors.tint)
        style.map("TNotebook.Tab", background=[("selected", colors.surface)],
                  foreground=[("selected", colors.accent)])
        style.configure("TCheckbutton", indicatorbackground=colors.surface)
        style.map("TCheckbutton", background=[("active", colors.bg)],
                  indicatorbackground=[("selected", colors.accent)])
        self.root.option_add("*TCombobox*Listbox.font", ("Segoe UI", 10))
        for option, value in (("background", colors.surface), ("foreground", colors.ink),
                               ("selectBackground", colors.tint), ("selectForeground", colors.ink)):
            self.root.option_add(f"*TCombobox*Listbox.{option}", value)

    def refresh_hint(self):
        settings = self.app.settings
        shortcut = CHOICES["hotkey"][settings.hotkey]
        recording = ("Keyboard shortcut is off. Use the record button above." if settings.hotkey == "none"
                     else f"Hold {shortcut} to record." if settings.trigger == "hold"
                     else f"Hold {shortcut} to record, or tap to start/stop." if settings.trigger == "both"
                     else f"Tap {shortcut} to start/stop.")
        self.hint.set(f"{recording}\nHold {instruction_label(settings.hotkey)}: instruction. Release: dictation.")
        if settings.hotkey != "none":
            selection_key = "Right Ctrl" if settings.hotkey == "shift_r" else "Right Shift"
            self.hint.set(self.hint.get() + f"\nSelect text, then hold {selection_key} alone to edit.")
        self.privacy_note.set("Cloud audio enabled" if settings.stt_backend != "local" and not settings.offline
                              else "Audio stays local")
        self.mode.set(CHOICES["rewrite"][settings.rewrite])

    def refresh_state(self):
        state = self.app.state
        busy = state in ("recording", "working")
        closing = self.app.closed
        if state in ("loading", "error"):
            self.recording_panel.pack_forget()
            self.hint_label.pack_forget()
            self.startup_panel.pack(fill="x")
            self.refresh_startup_summary()
        else:
            self.startup_panel.pack_forget()
            self.recording_panel.pack(fill="x")
            self.hint_label.pack(fill="x", pady=10, before=self.style_row)
        if state == "loading" and not closing:
            if not self.startup_active:
                self.startup_active = True
                self.startup_started = time.monotonic()
                self.startup_track.pack(fill="x", before=self.startup_actions)
                self.startup_activity.pack(side="right")
                self.startup_bar.start(40)
                self.tick_startup()
        else:
            self.stop_startup()
        self.record_button.configure(
            text="Stop recording" if state == "recording" else
                 "Working..." if state == "working" else
                 "Loading..." if state == "loading" else "Start recording",
            state="normal" if state in ("ready", "recording") and not closing else "disabled",
        )
        self.cancel_button.configure(state="normal" if busy and not closing else "disabled")
        self.mode_choice.configure(state="readonly" if state in ("ready", "error") and not closing else "disabled")
        self.headline.set({"recording": "Listening.", "working": "One moment.",
                           "loading": "Getting ready.", "error": "Let's try again."}.get(state, "Say it."))
        self.subheadline.set({"recording": "Keep talking.", "working": "It's taking shape.",
                              "loading": "On your PC.", "error": "Check Settings."}.get(state, "It's typed."))
        self.detail.set(self.status.get())
        text = self.app.last_text
        self.copy_button.configure(state="normal" if text and not closing and not busy else "disabled")
        if text != self.rendered_text or (self.preview_active and not busy):
            self.rendered_text = text
            self.preview_active = False
            self.transcript.configure(state="normal", fg=self.theme.ink)
            self.transcript.delete("1.0", "end")
            self.transcript.insert("1.0", text)
            self.transcript.edit_reset()
            self.transcript.edit_modified(False)
        self.transcript.configure(state="disabled" if busy or closing else "normal")
        if not busy:
            self.live_preview = ""
            self.elapsed = 0
        self.pill.render(self.display_phase(self.status.get()))

    def refresh_startup_summary(self):
        error = self.app.state == "error"
        message = (getattr(self.app, "startup_error", "") if error else "") or self.status.get()
        self.startup_title.set("Speech setup failed" if error else "Preparing speech")
        if error:
            if "download failed" in message.lower():
                summary = "Couldn't download the model. Check your connection and free disk space."
            elif "not cached" in message.lower():
                summary = "Model isn't cached. Turn off offline mode in Settings, then restart."
            else:
                summary = "Speech isn't available yet. Open Details for the error and recovery steps."
            self.startup_restart_button.pack(side="left", padx=(8, 0))
        else:
            stages = (
                ("Downloading", "Downloading the speech model. First setup may take a few minutes."),
                ("Loading", "Loading the speech model into memory..."),
                ("Cached", "Cached model found. No download needed."),
                ("Checking", "Checking the speech model cache..."),
                ("Verifying", "Verifying native speech files..."),
                ("Using", "Using your local speech model..."),
                ("Detecting", "Choosing the speech engine for this PC..."),
            )
            summary = next((text for prefix, text in stages if message.startswith(prefix)),
                           "Starting the speech engine...")
            self.startup_restart_button.pack_forget()
        self.startup_summary.set(summary)
        self.startup_actions.pack(fill="x", pady=(8, 0))

    def startup_details(self):
        message = (getattr(self.app, "startup_error", "") if self.app.state == "error" else "")
        messagebox.showinfo("Speech setup - Kaho", message or self.status.get(), parent=self.root)

    def tick_startup(self):
        self.startup_timer = None
        if not self.startup_active or self.app.closed or self.app.state != "loading":
            return
        elapsed = int(time.monotonic() - self.startup_started)
        note = f"{elapsed // 60}:{elapsed % 60:02d} elapsed"
        if elapsed >= 60:
            note += " - still preparing"
        self.startup_note.set(note)
        self.startup_timer = self.root.after(1000, self.tick_startup)

    def stop_startup(self):
        if self.startup_timer is not None:
            self.root.after_cancel(self.startup_timer)
            self.startup_timer = None
        if self.startup_active:
            self.startup_bar.stop()
            self.startup_active = False
        self.startup_track.pack_forget()
        self.startup_activity.pack_forget()

    def transcript_changed(self, _event=None):
        if not self.transcript.edit_modified():
            return
        self.transcript.edit_modified(False)
        if self.app.state in ("recording", "working") or self.app.closed:
            return
        self.app.last_text = self.transcript.get("1.0", "end-1c")
        self.rendered_text = self.app.last_text
        self.copy_button.configure(state="normal" if self.app.last_text else "disabled")

    def select_transcript(self, _event=None):
        self.transcript.tag_add("sel", "1.0", "end-1c")
        return "break"

    def copy_transcript(self):
        if self.app.state not in ("recording", "working") and not self.app.closed:
            self.transcript_changed()
            self.app.copy_last()

    def change_mode(self, _event=None):
        if self.app.state not in ("ready", "error"):
            return
        selected = next(key for key, label in CHOICES["rewrite"].items() if label == self.mode.get())
        updated = dataclasses.replace(self.app.settings, rewrite=selected)
        try:
            self.app.store.save(updated)
        except OSError:
            self.mode.set(CHOICES["rewrite"][self.app.settings.rewrite])
            self.status.set("Could not save your writing style. Check the profile folder permissions.")
            return
        self.app.settings = updated
        self.refresh_hint()

    def show(self):
        self.root.deiconify()
        self.root.lift()

    def hide_or_quit(self):
        if self.tray:
            self.root.withdraw()
        else:
            self.app.close()

    def start_tray(self):
        try:
            import pystray

            def action(name):
                return lambda _icon, _item: self.app.keys.put(("ui", name))

            def copy_action(text):
                return lambda _icon, _item: self.app.keys.put(("copy_text", text))

            menu = pystray.Menu(
                pystray.MenuItem("Kaho - Show", action("show"), default=True),
                pystray.MenuItem("Settings", action("settings")),
                pystray.MenuItem("Edit Dictionary...", action("dictionary")),
                pystray.MenuItem("History", action("history")),
                pystray.MenuItem("Copy last transcript", action("copy")),
                pystray.MenuItem("Recent transcripts", pystray.Menu(
                    lambda: [pystray.MenuItem(
                        row["text"][:60], copy_action(row["text"]))
                        for row in reversed(self.app.store.history()[-8:])]
                )),
                pystray.MenuItem("Diagnostics / report a bug", action("diagnostics")),
                pystray.MenuItem("Report a Bug...", action("report_bug")),
                pystray.MenuItem("Check for Windows updates", action("check_updates")),
                pystray.MenuItem("Restart Kaho", action("restart")),
                pystray.MenuItem("Quit", action("quit")),
            )
            self.tray = pystray.Icon("Kaho", app_icon(), "Kaho for Windows", menu)
            self.tray.run_detached()
        except Exception:  # noqa: BLE001 - a missing notification area must leave a usable window
            self.tray = None
            self.status.set("Tray unavailable; keep this window open.")

    def make_overlay(self):
        import win32con
        import win32gui

        self.overlay = tk.Toplevel(self.root)
        self.overlay.withdraw()
        self.overlay.overrideredirect(True)
        self.overlay.attributes("-topmost", True)
        self.overlay.configure(bg=PILL_BG)
        self.overlay_pill = RecordingPill(self.overlay, PILL_BG)
        self.overlay_pill.pack(fill="both", expand=True)
        self.overlay.update_idletasks()
        handle = win32gui.GetParent(self.overlay.winfo_id())
        style = win32gui.GetWindowLong(handle, win32con.GWL_EXSTYLE)
        win32gui.SetWindowLong(handle, win32con.GWL_EXSTYLE,
                              style | win32con.WS_EX_NOACTIVATE | win32con.WS_EX_TOOLWINDOW
                              | win32con.WS_EX_TRANSPARENT | win32con.WS_EX_LAYERED)
        win32gui.SetLayeredWindowAttributes(handle, 0, 255, win32con.LWA_ALPHA)

    def place_overlay(self, width):
        import win32gui

        left, _top, right, bottom = self.overlay_bounds
        width = min(width, right - left)
        self.overlay_width = width
        self.overlay.geometry(f"{width}x40+{left + (right-left-width)//2}+{bottom-110}")
        self.overlay.update_idletasks()
        handle = win32gui.GetParent(self.overlay.winfo_id())
        # SetWindowRgn owns the region after success. No transparent-color key
        # is needed, and the pill stays rounded on both light and dark desktops.
        gdi = ctypes.windll.gdi32
        gdi.CreateRoundRectRgn.restype = ctypes.c_void_p
        ctypes.windll.user32.SetWindowRgn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool]
        gdi.DeleteObject.argtypes = [ctypes.c_void_p]
        region = gdi.CreateRoundRectRgn(0, 0, width + 1, 41, 40, 40)
        if region and not ctypes.windll.user32.SetWindowRgn(handle, region, True):
            gdi.DeleteObject(region)

    def show_overlay(self):
        if self.overlay is None:
            self.make_overlay()
        import win32api
        import win32con

        monitor = win32api.MonitorFromWindow(self.app.job.target, win32con.MONITOR_DEFAULTTONEAREST)
        self.overlay_bounds = win32api.GetMonitorInfo(monitor)["Work"]
        self.live_preview = ""
        self.elapsed = 0
        self.place_overlay(260)
        self.overlay_pill.render("starting")
        self.overlay.deiconify()

    def display_phase(self, text, instruction=False):
        lower = text.lower()
        if self.app.state == "loading":
            return "Loading model\u2026"
        if self.app.state == "error" or lower.startswith(("error:", "paste failed")):
            return "error"
        if lower.startswith("cancell"):
            return "cancelled" if self.app.state == "ready" else "Cancelling\u2026"
        if self.app.state == "recording":
            if lower.startswith("opening"):
                return "starting"
            return "instructing" if instruction else "recording"
        if self.app.state == "working":
            if lower.startswith("release shift"):
                return "Release keys"
            if "selected" in lower:
                return "Reading selection\u2026"
            return "rewriting" if "rewrit" in lower else "transcribing"
        if lower.startswith("pasted"):
            return "done"
        if lower.startswith(("focus/modifier", "destination lost focus", "modifier key still held")):
            return "blocked"
        if lower.startswith("your transcript"):
            return "copy"
        return "ready"

    def update_overlay(self, text, level=0, preview=None, *, elapsed=None, instruction=False):
        self.detail.set(text)
        if elapsed is not None:
            self.elapsed = elapsed
        if preview is not None:
            self.live_preview = preview
        phase = self.display_phase(text, instruction)
        self.pill.render(phase, level, self.elapsed, self.live_preview)
        if preview and self.app.state in ("recording", "working"):
            self.preview_active = True
            self.transcript.configure(state="normal", fg=self.theme.muted)
            self.transcript.delete("1.0", "end")
            self.transcript.insert("1.0", preview)
            self.transcript.edit_modified(False)
            self.transcript.configure(state="disabled")
        if self.overlay:
            width = 520 if self.live_preview and phase == "recording" else 260
            if self.overlay.winfo_ismapped() and width != self.overlay_width:
                self.place_overlay(width)
            self.overlay_pill.render(phase, level, self.elapsed, self.live_preview)

    def hide_overlay(self):
        if self.overlay:
            self.overlay.withdraw()

    def editor(self, title, text, save=None):
        colors = self.theme
        window = tk.Toplevel(self.root)
        window.title(title)
        window.configure(bg=colors.bg)
        window.geometry("700x500")
        window.minsize(480, 360)
        ttk.Label(window, text=title, style="Brand.TLabel").pack(anchor="w", padx=24, pady=(20, 12))
        widget = tk.Text(window, wrap="word", bg=colors.surface, fg=colors.ink, font=("Segoe UI", 11),
                         relief="flat", padx=14, pady=12, insertbackground=colors.ink,
                         selectbackground=colors.tint, selectforeground=colors.ink)
        widget.pack(fill="both", expand=True, padx=24, pady=8)
        widget.insert("1.0", text)
        if save:
            def commit():
                try:
                    save(widget.get("1.0", "end-1c"))
                    window.destroy()
                except (OSError, ValueError) as error:
                    messagebox.showerror(title, str(error), parent=window)
            ttk.Button(window, text="Save", style="Accent.TButton", command=commit).pack(
                anchor="e", padx=24, pady=(8, 20))
        return window, widget

    def dictionary(self):
        text = "\n".join(self.app.store.dictionary())
        self.editor("Dictionary - one name or term per line", text, self.app.store.save_dictionary)

    def history(self):
        colors = self.theme
        window = tk.Toplevel(self.root)
        window.title("History - Kaho")
        window.configure(bg=colors.bg)
        window.geometry("760x520")
        window.minsize(520, 380)
        ttk.Label(window, text="Your words, saved.", style="Brand.TLabel").pack(
            anchor="w", padx=24, pady=(20, 4))
        ttk.Label(window, text="Double-click an entry to copy. History stays on this PC.",
                  style="Muted.TLabel").pack(anchor="w", padx=24, pady=(0, 16))
        rows = list(reversed(self.app.store.history()))
        listing = tk.Listbox(window, bg=colors.surface, fg=colors.ink, font=("Segoe UI", 11), relief="flat",
                             borderwidth=0, highlightthickness=0, selectbackground=colors.tint,
                             selectforeground=colors.ink)
        listing.pack(fill="both", expand=True, padx=24, pady=8)
        if not rows:
            ttk.Label(window, text="No saved transcripts yet.", style="Muted.TLabel").pack(pady=8)
        for row in rows:
            listing.insert("end", f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(row['time']))}  "
                                 + row["text"].replace("\n", " ")[:160])

        def copy(_event=None):
            selection = listing.curselection()
            if selection:
                self.app.clipboard.write(rows[selection[0]]["text"])
                self.status.set("History entry copied.")

        def clear():
            if messagebox.askyesno("Clear history", "Delete all saved transcripts?", parent=window):
                self.app.store.clear_history()
                rows.clear()
                listing.delete(0, "end")

        listing.bind("<Double-Button-1>", copy)
        ttk.Button(window, text="Copy selected", style="Accent.TButton", command=copy).pack(
            side="left", padx=24, pady=(8, 20))
        ttk.Button(window, text="Clear history", command=clear).pack(side="right", padx=24, pady=(8, 20))
        window.lift()

    def settings(self):
        if self.app.state not in ("ready", "error"):
            messagebox.showinfo("Kaho", "Finish or cancel the current dictation first.", parent=self.root)
            return
        window = tk.Toplevel(self.root)
        window.title("Settings - Kaho")
        window.configure(bg=self.theme.bg)
        window.geometry("620x690")
        window.minsize(580, 690)
        ttk.Label(window, text="Kaho Settings", style="Brand.TLabel").pack(
            anchor="w", padx=24, pady=(20, 4))
        ttk.Label(window, text="A few preferences. Everything else stays out of your way.",
                  style="Muted.TLabel").pack(anchor="w", padx=24, pady=(0, 20))
        notebook = ttk.Notebook(window)
        notebook.pack(fill="both", expand=True, padx=24)
        pages = {}
        for title in ("Recording", "Writing", "Transcription", "Privacy", "Advanced"):
            pages[title] = ttk.Frame(notebook, padding=(16, 16))
            notebook.add(pages[title], text=title)
        settings = self.app.settings
        fields, widgets = {}, {}
        try:
            devices = microphone_choices()
            device_note = "Only inputs supporting 16 kHz mono are listed."
        except Exception:  # noqa: BLE001 - unavailable audio drivers must not prevent editing settings
            devices = {None: "Windows default microphone"}
            device_note = "Could not list microphones. Check Windows sound settings and reopen Settings."
        if settings.device is not None and settings.device not in devices:
            devices[settings.device] = f"{settings.device}: unavailable or unsupported input"
        choices = {**CHOICES, "device": devices}

        def field(parent, name, label):
            frame = ttk.Frame(parent)
            frame.pack(fill="x", pady=(0, 10))
            ttk.Label(frame, text=label).pack(anchor="w", pady=(0, 5))
            value = getattr(settings, name)
            if name in choices:
                value = choices[name][value]
            variable = tk.StringVar(value="" if value is None else str(value))
            fields[name] = variable
            if name in choices:
                widget = ttk.Combobox(frame, textvariable=variable, values=list(choices[name].values()),
                                      state="readonly")
            elif name in ("api_model", "stt_model"):
                widget = ttk.Combobox(frame, textvariable=variable, values=("auto",))
            else:
                widget = ttk.Entry(frame, textvariable=variable)
            widget.pack(fill="x")
            widgets[name] = widget

        def choice(name):
            return next(key for key, label in choices[name].items() if label == fields[name].get())

        for name, label in (("hotkey", "Hotkey"), ("trigger", "Trigger"),
                            ("language", "Language"), ("device", "Microphone")):
            field(pages["Recording"], name, label)
        recording_help = (
            "RDP: select Remote Audio (MME). Use Start/Stop if keys aren't forwarded."
            if self.remote_session else
            "The record button works without a shortcut. In Hold mode, double-tap for hands-free. Escape cancels."
        )
        instruction_help = tk.StringVar()

        def refresh_instruction_help(*_args):
            prompt_key = instruction_label(choice("hotkey"))
            instruction_help.set(f"{device_note}\n\nHold {prompt_key} to speak an instruction; "
                                 f"release it to continue dictating.\n\nSelect text, then hold "
                                 f"{'Right Ctrl' if choice('hotkey') == 'shift_r' else 'Right Shift'} "
                                 f"alone to edit it.\n\n{recording_help}")

        fields["hotkey"].trace_add("write", refresh_instruction_help)
        refresh_instruction_help()
        ttk.Label(pages["Recording"], textvariable=instruction_help,
                  style="Muted.TLabel", wraplength=480).pack(anchor="w")
        ttk.Button(pages["Recording"], text="Microphone permissions",
                   command=lambda: os.startfile("ms-settings:privacy-microphone")).pack(anchor="w", pady=(14, 0))

        field(pages["Writing"], "rewrite", "Rewrite")
        field(pages["Writing"], "backend", "Rewrite model")
        remote = ttk.Frame(pages["Writing"])
        field(remote, "api_url", "API URL (blank uses provider default)")
        field(remote, "api_model", "API model (auto discovers a suitable model)")
        key = tk.StringVar()
        ttk.Label(remote, text="New API key (blank keeps your saved key)").pack(anchor="w", pady=(0, 5))
        ttk.Entry(remote, textvariable=key, show="*").pack(fill="x", pady=(0, 8))
        forget = tk.BooleanVar()
        ttk.Checkbutton(remote, text="Delete the selected provider's saved key", variable=forget).pack(anchor="w")
        ttk.Label(remote, text="Keys: Windows Credential Manager. Sends text and instructions, not audio.",
                  style="Muted.TLabel", wraplength=480).pack(anchor="w", pady=(10, 0))
        ttk.Button(remote, text="Verify key and find models",
                   command=lambda: discover("rewrite")).pack(anchor="w", pady=(8, 0))
        local_note = ttk.Label(pages["Writing"], text="Rewriting runs on this PC. The first use downloads "
                              "a ~2.5 GB model.\n\nSpoken instructions apply to the whole message, "
                              "even with Rewrite Off.",
                              style="Muted.TLabel", wraplength=480)

        def show_provider():
            if choice("backend") == "local":
                remote.pack_forget()
                local_note.pack(anchor="w", pady=(8, 0))
            else:
                local_note.pack_forget()
                remote.pack(fill="x")

        def backend_changed(*_args):
            url, model = BACKEND_DEFAULTS.get(choice("backend"), ("", ""))
            fields["api_url"].set(url)
            fields["api_model"].set(model)
            key.set("")
            forget.set(False)
            show_provider()

        fields["backend"].trace_add("write", backend_changed)
        show_provider()
        field(pages["Transcription"], "stt_backend", "Transcribe with")
        field(pages["Transcription"], "stt_url", "Custom / gateway base URL (optional)")
        field(pages["Transcription"], "stt_model", "Speech model (auto discovers a suitable model)")
        stt_key, stt_forget = tk.StringVar(), tk.BooleanVar()
        ttk.Label(pages["Transcription"], text="New API key (blank keeps saved key)").pack(anchor="w")
        ttk.Entry(pages["Transcription"], textvariable=stt_key, show="*").pack(fill="x", pady=(5, 8))
        ttk.Checkbutton(pages["Transcription"], text="Delete the selected provider's saved key",
                        variable=stt_forget).pack(anchor="w")
        ttk.Button(pages["Transcription"], text="Verify key and find speech models",
                   command=lambda: discover("stt")).pack(anchor="w", pady=(10, 8))
        ttk.Label(pages["Transcription"], text="On this PC is the default. Selecting a cloud provider "
                  "sends audio plus dictionary/screen spelling hints to it. Failures fall back locally. "
                  "Live previews stay local. Keys use Windows Credential Manager.",
                  style="Muted.TLabel", wraplength=460).pack(anchor="w")

        def stt_changed(*_args):
            fields["stt_url"].set("")
            fields["stt_model"].set("auto")
            stt_key.set("")
            stt_forget.set(False)

        fields["stt_backend"].trace_add("write", stt_changed)

        def read_settings():
            return dataclasses.replace(settings, **{
                name: choice(name) if name in choices else variable.get()
                for name, variable in fields.items()}).validate()

        def discover(kind):
            try:
                profile = read_settings()
                client = CloudClient(profile, kind)
                if client.profile.backend == "local" or profile.offline:
                    raise ValueError("Select a cloud provider and turn off offline mode before verification.")
                candidate_key = (stt_key if kind == "stt" else key).get() or None
                def complete(ids):
                    if CloudClient(read_settings(), kind).profile != client.profile:
                        messagebox.showinfo("Provider changed", "Verify the new provider again.", parent=window)
                        return
                    ranked = cloud.rank_stt_models if kind == "stt" else cloud.rank_rewrite_models
                    widget = widgets["stt_model" if kind == "stt" else "api_model"]
                    widget.configure(values=("auto", *ranked(client.profile.backend, ids)))
                    messagebox.showinfo("Cloud provider", "Verified. Choose a model or keep auto.",
                                        parent=window)
                self.background(window, lambda: client.discover(candidate_key), complete)
            except ValueError as error:
                messagebox.showerror("Cloud provider", str(error), parent=window)
        for name, label, detail in (
            ("screen_words", "Use Words on Screen",
             "Helps with names and terminology. Used only when dictating into another app."),
            ("history_enabled", "Keep transcript history",
             "Stored as plain text on this PC. Clear existing entries from History."),
            ("check_updates", "Check for updates",
             "Occasionally contacts GitHub. Nothing is installed automatically."),
            ("offline", "Stay completely offline",
             "Uses cached models only. Disables cloud speech, rewriting, reports and update checks."),
        ):
            variable = tk.BooleanVar(value=getattr(settings, name))
            fields[name] = variable
            ttk.Checkbutton(pages["Privacy"], text=label, variable=variable).pack(anchor="w")
            ttk.Label(pages["Privacy"], text=detail, style="Muted.TLabel", wraplength=460).pack(
                anchor="w", padx=23, pady=(4, 20))
        field(pages["Advanced"], "model", "Speech model (restart to apply)")
        field(pages["Advanced"], "speech_engine", "Speech engine (restart to apply)")
        field(pages["Advanced"], "vocabulary", "Extra vocabulary")
        field(pages["Advanced"], "appearance", "Appearance (restart to apply)")
        for label, command in (("Restart Kaho", self.app.restart), ("Diagnostics", self.diagnostics),
                               ("Check for updates", self.check_updates)):
            ttk.Button(pages["Advanced"], text=label, command=command).pack(anchor="w", pady=(0, 10))

        def save():
            try:
                updated = read_settings()
                if (updated.backend != "local" and not updated.offline and (
                        settings.offline or (updated.backend, updated.api_url) != (settings.backend, settings.api_url))
                        and not messagebox.askyesno(
                        "Allow remote rewriting?",
                        "This sends transcript/selected text and spoken instructions to the configured "
                        "provider. Cloud speech has its own separate consent. Continue?", parent=window,
                )):
                    return
                if (updated.stt_backend != "local" and not updated.offline and (
                        settings.offline or (updated.stt_backend, updated.stt_url) !=
                        (settings.stt_backend, settings.stt_url)) and not messagebox.askyesno(
                            "Allow cloud transcription?", "Send recorded audio and dictionary/screen spelling "
                            "hints to the selected provider? Local speech remains the fallback.", parent=window)):
                    return
                changes = [(CloudClient(updated, kind), secret.get(), remove.get())
                           for kind, secret, remove in (("rewrite", key, forget), ("stt", stt_key, stt_forget))]
                checks = [(client, secret) for client, secret, remove in changes
                          if client.profile.backend != "local" and not remove and (
                              secret or (not updated.offline and (
                                  settings.offline or (client.profile.backend, client.profile.api_url) !=
                                  (CloudClient(settings, client.kind).profile.backend,
                                   CloudClient(settings, client.kind).profile.api_url))))]
                if updated.offline and any(secret for _client, secret in checks):
                    raise ValueError("Turn off offline mode to verify a new key before saving it.")

                def finish(_result=None):
                    if read_settings() != updated or [(key.get(), forget.get()), (stt_key.get(), stt_forget.get())] != [
                            (secret, remove) for _client, secret, remove in changes]:
                        messagebox.showinfo("Settings changed", "Save again to verify your new choices.", parent=window)
                        return
                    for client, secret, remove in changes:
                        if client.profile.backend != "local" and (secret or remove):
                            client.credentials.set(client.profile, "" if remove else secret)
                    self.app.store.save(updated)
                    self.app.settings = updated
                    self.app.hotkey.key, self.app.hotkey.trigger = updated.hotkey, updated.trigger
                    self.app.hotkey.reset()
                    self.refresh_hint()
                    needs_restart = (settings.model, settings.speech_engine, settings.appearance) != (
                        updated.model, updated.speech_engine, updated.appearance)
                    self.status.set("Settings saved." + (" Restart Kaho to apply speech/appearance changes."
                                                        if needs_restart else ""))
                    window.destroy()

                if checks:
                    self.background(window, lambda: [client.discover(secret or None) for client, secret in checks],
                                    finish)
                else:
                    finish()
            except Exception as error:  # noqa: BLE001 - vault/storage failures must be shown without secrets
                messagebox.showerror("Could not save settings", type(error).__name__, parent=window)

        footer = ttk.Frame(window, padding=(24, 16))
        footer.pack(side="bottom", fill="x", before=notebook)
        ttk.Label(footer, text=f"Kaho {VERSION}", style="Muted.TLabel").pack(side="left")
        ttk.Button(footer, text="Save settings", style="Accent.TButton", command=save).pack(side="right")
        ttk.Button(footer, text="Cancel", command=window.destroy).pack(side="right", padx=(0, 8))
        window.update_idletasks()
        window.minsize(max(580, window.winfo_reqwidth()), max(690, window.winfo_reqheight()))
        return window

    def diagnostics(self):
        # A local, editable draft only. Never include API keys, transcripts or screen text.
        text = (f"Kaho {VERSION}\n{platform.platform()}\nPython {platform.python_version()}\n"
                f"State: {self.app.state}\nModel: {self.app.settings.model}\n"
                f"Speech engine: {self.app.settings.speech_engine}\n"
                f"Startup error: {getattr(self.app, 'startup_error', '') or 'None'}\n"
                f"Rewrite: {self.app.settings.rewrite} / {self.app.settings.backend}\n\n"
                "Describe what happened below. Review before sharing.\n")
        window, _widget = self.editor("Diagnostics / bug report draft (not sent)", text)
        ttk.Button(window, text="Open local log", command=lambda: os.startfile(
            self.app.store.directory / "kaho.log")).pack(side="left", padx=10)
        ttk.Button(window, text="Open upstream issues (nothing submitted)",
                   command=lambda: webbrowser.open("https://github.com/utsavanand/kaho/issues")).pack(side="right")
        ttk.Button(window, text="Report a bug...", command=self.report_bug).pack(side="right")

    def background(self, window, work, complete):
        def finish(result, error):
            if self.app.closed or not window.winfo_exists():
                return
            try:
                if error:
                    messagebox.showerror("Kaho", error, parent=window)
                else:
                    complete(result)
            except Exception as failure:  # noqa: BLE001 - never surface provider payloads/credentials
                messagebox.showerror("Kaho", type(failure).__name__, parent=window)

        def run():
            try:
                result, error = work(), None
            except Exception as failure:  # noqa: BLE001 - safe failure; no automatic retries
                result, error = None, f"Operation failed ({type(failure).__name__}). Nothing was retried."
            self.app.keys.put(("callback", lambda: finish(result, error)))
        threading.Thread(target=run, daemon=True).start()

    def report_bug(self):
        window = tk.Toplevel(self.root)
        window.title("Report a Bug - Kaho")
        window.geometry("560x480")
        ttk.Label(window, text="Describe the problem. Review before sending to Kaho's developer.",
                  wraplength=510).pack(padx=20, pady=15)
        description = tk.Text(window, height=10, wrap="word")
        description.pack(fill="both", expand=True, padx=20)
        email, attach = tk.StringVar(), tk.BooleanVar(value=False)
        ttk.Label(window, text="Email (optional)").pack(anchor="w", padx=20, pady=(12, 0))
        ttk.Entry(window, textvariable=email).pack(fill="x", padx=20)
        ttk.Checkbutton(window, text="Include local log (review it for private text first)", variable=attach).pack(
            anchor="w", padx=20, pady=10)
        send = ttk.Button(window, text="Review and send", style="Accent.TButton")
        send.pack(side="right", padx=20, pady=15)

        def submit():
            if self.app.settings.offline:
                messagebox.showinfo("Offline mode", "Reports cannot be sent while offline mode is on.", parent=window)
                return
            try:
                log = ""
                if attach.get():
                    path = self.app.store.directory / "kaho.log"
                    if path.exists():
                        with path.open("rb") as stream:
                            stream.seek(max(0, path.stat().st_size - 40000))
                            log = stream.read(40000).decode("utf-8", errors="replace")
                payload = windows_services.report_payload(
                    self.app.settings, description.get("1.0", "end"), email.get(), log)
                preview, text = self.editor("Review bug report - nothing sent yet", json.dumps(payload, indent=2))
                text.configure(state="disabled")
                def confirmed():
                    if send.instate(["disabled"]):
                        return
                    if not messagebox.askyesno("Send report?", "Send exactly this report to Kaho's developer?",
                                               parent=preview):
                        return
                    if self.app.settings.offline:
                        messagebox.showinfo("Offline mode", "Report not sent.", parent=preview)
                        return
                    send.state(["disabled"])
                    preview.destroy()
                    self.background(window, lambda: windows_services.send_report(payload, self.app.settings.offline),
                                    lambda report: messagebox.showinfo("Report sent",
                                        f"Report {report} was submitted. Thank you.", parent=window))
                ttk.Button(preview, text="Send report", command=confirmed).pack(side="right", padx=15, pady=10)
            except (ValueError, OSError) as error:
                messagebox.showerror("Report", str(error) if isinstance(error, ValueError) else
                                     "Could not read the selected log.", parent=window)
        send.configure(command=submit)
        ttk.Button(window, text="Open email draft", command=lambda: webbrowser.open(
            f"mailto:{windows_services.REPORT_EMAIL}?subject=Kaho%20bug%20report&body=" +
            urllib.parse.quote(description.get("1.0", "end")[:5000]))).pack(side="left", padx=20, pady=15)
        return window

    def check_updates(self, automatic=False):
        if self.app.settings.offline or (automatic and not self.app.settings.check_updates):
            if self.app.state == "ready":
                self.status.set("Update checks are disabled.")
            return

        def check():
            try:
                self.app.keys.put(("update", windows_services.check_update()))
            except Exception:  # noqa: BLE001 - optional update checks never stop dictation
                self.app.keys.put(("update", {"error": "Update check unavailable. Try again later."}))

        threading.Thread(target=check, daemon=True).start()

    def offer_update(self, update):
        if self.app.settings.offline or self.app.state != "ready":
            return
        if not update or "error" in update:
            self.status.set(update["error"] if update else
                            "No newer verified Windows installer is published. macOS downloads are not Windows apps.")
            return
        if not messagebox.askyesno("Windows update", f"Download Kaho {update['version']} and open Windows "
                                  "App Installer? Windows will verify the signed package and publisher "
                                  "before you approve installation.", parent=self.root):
            return
        self.status.set("Downloading Windows update. The installed app is not modified.")
        last_percent = [-1]
        def progress(done, total):
            percent = int(done * 100 / total)
            if percent != last_percent[0]:
                last_percent[0] = percent
                self.app.keys.put(("callback", lambda percent=percent: self.status.set(
                    f"Downloading Windows update: {percent}%") if self.app.state == "ready" else None))
        def complete(path):
            if self.app.settings.offline or self.app.state != "ready":
                self.status.set("Update downloaded; finish dictation and check again to install.")
                return
            os.startfile(path)
            self.status.set("Windows App Installer opened. Approve there; quit Kaho if prompted.")
        self.background(self.root, lambda: windows_services.download_update(
            update, self.app.store.directory / "updates", progress,
            cancelled=lambda: self.app.closed or self.app.settings.offline),
            complete)

    def close(self):
        self.stop_startup()
        if self.tray:
            self.tray.stop()
