"""Kaho: hold the hotkey (right Option by default) anywhere, speak, release —
locally transcribed text is pasted into the focused app. See DESIGN.md."""

# The packaged audio child must dispatch before importing GUI/model packages.
import sys

# A source-installed bundle is signed too; do not add __pycache__ files inside it.
sys.dont_write_bytecode = True

import audio_capture

if __name__ == "__main__" and "--kaho-audio-helper" in sys.argv:
    audio_capture.child_main()

import collections
import ctypes
import difflib
import fcntl
import hashlib
import json
import math
import multiprocessing
import os
import platform
import queue
import re
import ssl
import subprocess
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

import AppKit
import ApplicationServices
import huggingface_hub
import numpy as np
import Quartz
import sounddevice as sd
from mlx_audio.stt.utils import load_model
from PyObjCTools import AppHelper

import cloud

# kVK_* keycodes from Carbon's Events.h. Raw keycodes, not characters: pynput
# was dropped because its character mapping calls TIS (Text Input Source) APIs
# off the main thread, which macOS 15 kills with EXC_BREAKPOINT
# (dispatch_assert_queue).
V_KEYCODE = 9
C_KEYCODE = 8
# Each hotkey pairs its keycode with the NX_DEVICE*KEYMASK bit from IOKit's
# IOLLEvent.h. The device-specific bit is essential: the aggregate
# NSEventModifierFlagOption stays set while LEFT Option is held, which made a
# right-Option release look like a press and left recording stuck on. Only
# right-side modifiers are offered — the left ones are needed for typing
# special characters and app shortcuts.
HOTKEYS = {  # name -> (keycode, device-specific modifier bit, label)
    "right_option": (61, 0x0040, "Right Option (⌥)"),
    "right_command": (54, 0x0010, "Right Command (⌘)"),
    "right_control": (62, 0x2000, "Right Control (⌃)"),
    "right_shift": (60, 0x0004, "Right Shift (⇧)"),
}

# Pressing a second right-side modifier mid-dictation splits the recording:
# everything before it is the message, everything after is an instruction for
# how to write it. Whichever modifier is not serving as the hotkey is used,
# so the two can never collide.
INSTRUCTION_FALLBACK = "right_shift"

# On-device is the default and the fallback: a key only ever adds a better
# model, it never becomes load-bearing. Nothing degrades without one, and a
# failed cloud call falls back to the on-device model. Audio leaves the Mac
# only when a cloud transcription provider is chosen; the rewrite sends text.
REWRITE_BACKENDS = {"local": "On this Mac (Qwen3 4B)"} | {
    name: cloud.PROVIDERS[name]["label"] for name in cloud.providers_for("rewrite")}
STT_BACKENDS = {"local": "On this Mac (Qwen3-ASR)"} | {
    name: cloud.PROVIDERS[name]["label"] for name in cloud.providers_for("stt")}
# Models the 2.x builds wrote into settings as fixed choices. Read as Auto,
# so upgrading moves those users onto the best model their key has.
OLD_DEFAULT_MODELS = {"gpt-5", "claude-sonnet-5"}
# How long a provider's model list is trusted before it is asked again
MODEL_LIST_MAX_AGE = 24 * 3600

KEYCHAIN_SERVICE = "com.utsavanand.kaho.apikey"


LEFT_SHIFT = (56, 0x0002)


def instruction_keys():
    """{keycode: device mask} of the modifiers that mark speech as instruction.

    Left Shift as well as the right one: it is the Shift most people reach
    for, and when only the right one counted, an instruction spoken with the
    left was transcribed into the message as if it had been dictated. Nobody
    types during a dictation, so the left key is free while recording.
    """
    name = INSTRUCTION_FALLBACK
    if settings["hotkey"] == name:
        name = "right_command"
    keycode, mask, _ = HOTKEYS[name]
    return {keycode: mask, LEFT_SHIFT[0]: LEFT_SHIFT[1]}


def instruction_held():
    """Whether an instruction key is down right now.

    Shift pressed a moment before the hotkey sends no flags-changed event
    once recording has started, so it went unnoticed and the instruction was
    dictated into the message. Most likely when editing a selection, where
    both keys go down together. The HID state carries the device-specific
    bits that tell left Shift from right.
    """
    flags = int(Quartz.CGEventSourceFlagsState(Quartz.kCGEventSourceStateHIDSystemState))
    return bool(flags & sum(instruction_keys().values()))


def instruction_label():
    name = INSTRUCTION_FALLBACK
    if settings["hotkey"] == name:
        name = "right_command"
    return HOTKEYS[name][2]


# Device bits of every modifier that can be combined with a key. Holding the
# edit key only starts a recording when it is the sole one down: right Shift
# with Command is a shortcut, not a request to edit.
MODIFIER_DEVICE_BITS = 0x207F
# How long the edit key must be held alone before the mic opens. Shift is
# pressed constantly while typing; a capital letter or a Shift-arrow presses
# another key well within this, and a quick tap releases it.
EDIT_HOLD_SECONDS = 0.3


def edit_key():
    """(keycode, device mask) of the key held to say how to edit a selection.

    The same right-side key that marks an instruction while recording, so
    "hold it and say how to write it" means the same thing either way.
    """
    name = INSTRUCTION_FALLBACK
    if settings["hotkey"] == name:
        name = "right_command"
    keycode, mask, _ = HOTKEYS[name]
    return keycode, mask


# Replaced Whisper large-v3-turbo in 2.2.0. On an M4 Max (tools/benchmark.py):
# 0.12 s vs 0.51 s on a 1.4 s clip, 0.42 vs 0.60 at 10 s, but 1.06 vs 0.78 at
# 30 s — Whisper pads every clip to 30 s, this model's cost grows with length,
# and they cross around 15-20 s. Most dictations are well under that (median
# 6.3 s over 677 logged). Lower WER too (1.3% vs 1.5% LibriSpeech clean, 3.4%
# vs 4.4% on jargon with the dictionary). Parakeet v3 was faster still but
# takes no vocabulary, so it spelled names wrong and the Dictionary would
# have been dead weight.
MODEL_REPO = "mlx-community/Qwen3-ASR-1.7B-8bit"
# Pinned HF revision: the repo name is a mutable reference, the commit is not.
# Update deliberately (huggingface.co/api/models/<repo> -> "sha") after
# checking the diff, since the model runs inside an app holding mic and
# Accessibility permissions.
MODEL_REVISION = "a8379a2e2f9e313c9292cdf1af4055ab56d50d55"
MODEL_SIZE_LABEL = "~2.3 GB"
# Exact size of that pinned revision, so the first run can show a real
# percentage. A tester waited two minutes on a bare "…" and took the app for
# dead. Re-measure when MODEL_REVISION changes.
MODEL_DOWNLOAD_BYTES = 2_467_859_030
# The Instruct-2507 (non-thinking) variant: the 1.7B model echoed long rambly
# transcripts back unchanged in clean mode, and thinking-mode Qwen3 burned 7+
# seconds per dictation. 4B-Instruct rewrites reliably in ~0.3-0.8s on M-series.
REWRITE_REPO = "mlx-community/Qwen3-4B-Instruct-2507-4bit"
REWRITE_REVISION = "50d427756c6b1b2fe0c0a10f67fbda1fc8e82c1b"
REWRITE_SIZE_LABEL = "~2.3 GB"
# Left to detect, a speech model can guess wrong on short or noisy audio —
# Whisper sent English sentences back transliterated into Hindi or Spanish.
# Pinning the language removes that failure mode. The names double as what
# Qwen3-ASR expects, and all nine are in its supported list.
# "auto" stays the default so multilingual users are not forced to choose.
LANGUAGES = {
    "auto": "Detect automatically",
    "en": "English",
    "hi": "Hindi",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "pt": "Portuguese",
    "it": "Italian",
    "ja": "Japanese",
    "zh": "Chinese",
}

# Hold is the default because it is self-limiting: let go and it stops, so a
# forgotten recording cannot run for minutes. Toggle exists because holding a
# key through a 200-word prompt is tiring, and for anyone who cannot hold a
# modifier down at all it is the difference between usable and not.
TRIGGERS = {
    "hold": "Hold to dictate",
    "toggle": "Tap to start, tap to stop",
}

REWRITE_MODES = {
    "off": "Off",
    "clean": "Clean up",
    "structured": "Structured",
    "caveman": "Caveman",
}
REWRITE_HINTS = {
    "off": "Paste exactly what was heard.",
    "clean": "Remove filler words, keep only the fix when you correct yourself, and fix punctuation. Your wording is kept.",
    "structured": "Give the dictation the shape it needs — crisp sentences, steps, or bullets.",
    "caveman": "Compress hard for prompting an LLM — every instruction kept, words minimised.",
}
# The instruction is spoken, so it arrives as loose speech ("uh, make this
# formal, short") rather than a tidy directive. It edits what the message
# says as often as how it reads: "drop the part about shipping", "the PR is
# number six". The first version only allowed changes to how it reads, and
# the on-device model then kept parts it was told to drop and left out
# details the instruction supplied. The two failure modes from the first
# round of testing still hold: answering the instruction as if it were a
# question, and quoting it into the output.
INSTRUCTION_PROMPT = (
    "You apply a spoken instruction to dictated speech.\n\n"
    "INSTRUCTION (what the user wants changed):\n{instruction}\n\n"
    "MESSAGE (what the user dictated):\n{text}\n\n"
    "Apply INSTRUCTION to the whole MESSAGE and output the result. Rules:\n"
    "- Output only the resulting message. No preamble, no explanation, no "
    "quotes around it.\n"
    "- The instruction can change how the message reads (tone, length, "
    "format) and what it says (add, correct, remove or reorder parts). Make "
    "every change it asks for.\n"
    "- Names, numbers, dates, spellings and other details in the "
    "instruction belong in the message: put each where it fits, replacing "
    "anything it corrects.\n"
    "- Never answer or comment on the instruction, and never copy its "
    "wording in as a request. It is addressed to you, not part of the "
    "message.\n"
    "- Keep everything in MESSAGE that the instruction does not change.\n"
    "- The instruction was spoken, so ignore its filler words and follow "
    "what it means."
)

REWRITE_PROMPTS = {
    # Self-corrections ("Thursday no wait Friday") were one bullet among the
    # fillers, and Qwen3-4B kept the replaced words almost every time: 2 of 60
    # resolved on Disfl-QA (tools/model_benchmark.py). Spelling out what a
    # correction looks like, with worked examples, took that to 13 of 60, and
    # 20 of 100 on rows the prompt was never tuned on. The guard cases (a real
    # "no", "not" contrasting two things, "or" between options) are there
    # because the first version deleted "I mean it" and "not the red one".
    "clean": (
        "You clean up dictated speech. Rewrite the transcript below:\n"
        "- remove filler words (um, uh, like, you know, so, basically, sort "
        "of, kind of, yeah)\n"
        "- resolve self-corrections. A speaker often starts saying something, "
        "breaks off with a phrase like \"no\", \"no wait\", \"sorry\", \"I mean\", "
        "\"or rather\", \"make that\" or \"oops\", and says the replacement. The "
        "words before the break that the replacement stands in for are wrong: "
        "delete them along with the break phrase, and put the replacement in "
        "their place. If the speaker restarts the whole sentence, keep only "
        "the restart. When \"rather\" or \"instead\" comes after the replacement "
        "(\"sell it or claim it rather\"), the same applies.\n"
        "- drop false starts and repeated words\n"
        "- fix punctuation, capitalization, and sentence breaks\n"
        "Only resolve a correction when the speaker is replacing what they "
        "just said. \"No\" as an answer, \"not\" contrasting two things, \"or\" "
        "between real options, \"I mean it\", and \"sorry\" as an apology are "
        "part of the message — keep them.\n"
        "Keep the speaker's own words, tone, and meaning. Do not summarize, "
        "shorten, reorder, or add anything else. A question stays a question: "
        "never answer it — only clean it up. Reply with the cleaned text only "
        "— no preamble, no quotes.\n"
        "\n"
        "Example transcript:\n"
        "let's meet on Thursday no wait Friday at uh three\n"
        "Example reply:\n"
        "Let's meet on Friday at three.\n"
        "\n"
        "Example transcript:\n"
        "can you ask the design team sorry the marketing team for the deck\n"
        "Example reply:\n"
        "Can you ask the marketing team for the deck?\n"
        "\n"
        "Example transcript:\n"
        "when is the no where is the offsite this year\n"
        "Example reply:\n"
        "Where is the offsite this year?\n"
        "\n"
        "Example transcript:\n"
        "we should cancel the contract or renew it rather\n"
        "Example reply:\n"
        "We should renew the contract.\n"
        "\n"
        "Example transcript:\n"
        "no I can't do Thursday, um, ship it Monday not Tuesday\n"
        "Example reply:\n"
        "No, I can't do Thursday. Ship it Monday, not Tuesday.\n"
        "\n"
        "Transcript:\n"
        "{text}"
    ),
    # Structured picks the shape from the content instead of forcing bullets
    # onto everything — a single thought stays a paragraph.
    "structured": (
        "You give dictated speech the structure it deserves, keeping the "
        "speaker's voice.\n"
        "First decide the shape, then write only the result:\n"
        "- Does the speaker walk through steps in order (first/then/after "
        "that/finally)? → a NUMBERED list, one step per line. TWO steps is "
        "already enough; never leave a sequence as a run-on sentence.\n"
        "- Do they list two or more parallel things (and…and…and, or "
        "\"there's three things\")? → a BULLET list, one item per line.\n"
        "- Otherwise (a single idea, an explanation, one or two sentences) → "
        "PROSE. Do not invent a list.\n"
        "When it is a list, do not flatten it back into one sentence — that is "
        "the most common mistake. When it is prose, do not force bullets.\n"
        "If the speaker framed the list with a statement (\"the release is "
        "blocked, there's three things\"), keep that framing as a lead-in line "
        "above the list — dropping it loses why the items matter. Every list "
        "line still starts with \"- \" or \"1. \".\n"
        "This is transcription, not composition: reuse the speaker's own words "
        "and phrasing wherever they are already clear. Never substitute more "
        "polished vocabulary for theirs, and never write a sentence whose "
        "content they did not say.\n"
        "In every case:\n"
        "- remove filler words, false starts, stutters, and repetition; fix "
        "grammar, punctuation, and sentence breaks\n"
        "- keep the speaker's own words, tone, and level of certainty — this is "
        "their voice tidied, not your summary\n"
        "- keep every substantive detail, name, and number\n"
        "- keep a condition attached to what it qualifies: \"do X, but only if "
        "Y\" stays together, never split into two items — splitting turns a "
        "conditional into an unconditional one\n"
        "- never add information, opinions, or headings the speaker did not "
        "give, and never answer questions in the transcript\n"
        "Reply with the rewritten text only — no preamble.\n\n"
        # Worked examples: rules alone left the model flattening sequences back
        # into run-on sentences and padding with invented closing lines.
        "Example transcript:\n"
        "okay so to ship this you first uh you run the tests, then you tag the "
        "release, and then after that you push\n"
        "Example reply:\n"
        "1. Run the tests\n2. Tag the release\n3. Push\n\n"
        "Example transcript:\n"
        "yeah I looked and um the bug only happens on Safari, something to do "
        "with the flexbox gap thing I think\n"
        "Example reply:\n"
        "The bug only happens on Safari — something to do with the flexbox gap, "
        "I think.\n\n"
        "Example transcript:\n"
        "so we need to um fix the header, and also update the changelog, and uh "
        "email the beta folks\n"
        "Example reply:\n"
        "- Fix the header\n- Update the changelog\n- Email the beta folks\n\n"
        "Transcript:\n{text}"
    ),
    # Caveman targets LLM prompts: an agent needs the constraints and the ask,
    # not the social scaffolding of speech.
    "caveman": (
        "You compress dictated speech into the shortest text that still "
        "carries the full meaning, for pasting into an AI assistant as a "
        "prompt.\n"
        "- keep every instruction, constraint, name, number, path, and "
        "technical term EXACTLY as spoken\n"
        "- cut all filler, hedging, politeness, and social scaffolding "
        "(\"I was thinking maybe we could\" becomes the bare instruction)\n"
        "- drop articles and auxiliary verbs where meaning survives without "
        "them; use fragments and imperatives freely\n"
        "- never drop a requirement to save words, and never invent one\n"
        "Formatting is overhead too: write ONE line, separating asks with "
        "\"; \". No bullets, no numbering, no line breaks, no trailing spaces "
        "— every one of those costs tokens the model does not need.\n"
        "Aim for roughly a third of the original length. Reply with the "
        "compressed text only.\n\n"
        "Example transcript:\n"
        "hey can you um look at the login page, it's broken on mobile I think, "
        "and maybe check the signup flow too but only if you have time\n"
        "Example reply:\n"
        "check login page broken on mobile; if time, check signup flow too\n\n"
        "Transcript:\n{text}"
    ),
}
# The speech model often returns a transcript Clean up would leave untouched, and
# generating it anyway costs 0.7-1.4 s. One forward pass reads how likely the
# first answer token is A vs B: a decision, not generation. The direction
# matters — asked "does it need cleanup?" Qwen3-4B answered yes to every
# transcript, clean or not; asked this way round it separated 15 clean and 9
# messy made-up dictations at 1.00 vs 0.00.
CLEAN_CHECK_PROMPT = (
    "Is this dictated transcript already clean enough to paste exactly as-is: "
    "no filler words (um, uh, like, you know), no false starts or "
    "self-corrections, no repeated words, and correct punctuation?\n"
    "A) Yes, paste it as-is\n"
    "B) No, it needs cleanup\n"
    "Answer with the letter only.\n\nTranscript:\n{text}"
)
# Resolving a correction means deleting words, and the model sometimes
# deletes a "not" the meaning hangs on: "what can not be achieved" came back
# "what can be achieved". Filler in the paste is a nuisance; a reversed
# sentence is wrong, so a Clean up that loses a negation is thrown away.
NEGATION = re.compile(r"\b(?:not|never|cannot)\b|n't\b", re.IGNORECASE)
# On 2.4.11 about 7% of Clean ups were thrown away for "losing" a negation
# that was only filler ("like I don't know like") or a stutter ("doesn't
# have, doesn't have"). Removing those is the job, so the raw text's repeats
# are collapsed and a filler "I don't know" the rewrite dropped whole (no
# "know" left) is not counted.
FILLER_DONT_KNOW = re.compile(r"\bI (?:don't|do not) know\b", re.IGNORECASE)


def _collapse_repeats(text):
    words = re.findall(r"[\w']+", text)
    found = True
    while found:
        found = False
        for n in range(4, 0, -1):
            for i in range(len(words) - 2 * n + 1):
                if ([w.lower() for w in words[i:i + n]]
                        == [w.lower() for w in words[i + n:i + 2 * n]]):
                    del words[i + n:i + 2 * n]
                    found = True
                    break
            if found:
                break
    return " ".join(words)


def lost_negation(before, after):
    before = _collapse_repeats(before.replace("’", "'"))
    after = after.replace("’", "'")
    fillers = len(FILLER_DONT_KNOW.findall(before))
    knows = len(re.findall(r"\bknow\b", after, re.IGNORECASE))
    count_before = len(NEGATION.findall(before)) - max(0, fillers - knows)
    return len(NEGATION.findall(after)) < count_before


# A wrong skip pastes filler the user asked to have removed; a wrong rewrite
# only costs time. So skip only when the check is close to certain.
SKIP_REWRITE_CONFIDENCE = 0.9
SAMPLE_RATE = 16_000
MIN_SECONDS = 0.3
# Speech models invent fluent text from near-silence. Measured on Whisper,
# the model before 2.2.0: 0.6s at peak 0.005 produced a paragraph of German,
# and 0.013 produced "videos" 400 times. Every real dictation in practice
# peaks at 0.05+, every hallucination under 0.02. Kept for the current model:
# the floor costs nothing on real speech.
MIN_PEAK = 0.025
# Long dictations are transcribed while the user is still talking, a stretch
# at a time, so stopping only leaves the last stretch to process: about a
# second, against 18-33 s for a three-minute dictation done at the end.
# Smaller stretches don't shorten that wait, but they cost accuracy: with the
# dictionary on, word errors went from 1.2% (whole) to 2.8% at 12 s and 4.4%
# at 5 s for one voice. 12 s was the most accurate streaming size, and
# dictations under 15 s are never split.
STREAM_AFTER_SECONDS = 15
STREAM_CHUNK_SECONDS = 12
STREAM_SEARCH_SECONDS = 3  # the earliest a cut may come before the target
# A cut goes in the longest pause after that. A real stretch needs one at
# least this long: the gaps between words inside a sentence are shorter, and
# cutting in one put a full stop mid-sentence ("forty-five. Thousand").
STREAM_MIN_PAUSE_SECONDS = 0.35
# A pause this long usually ends a sentence, while a 0.35-0.5 s one is often
# a comma. Taking the first long-enough pause cut after commas; waiting for a
# sentence-length one until STREAM_PATIENT_SECONDS into the stretch doesn't.
STREAM_SENTENCE_PAUSE_SECONDS = 0.6
STREAM_PATIENT_SECONDS = 20
# Without such a pause by then, cut at the quietest moment anyway
STREAM_MAX_SECONDS = 25
STREAM_CHECK_SECONDS = 2
# Delay before handing the clipboard back after a paste. Slow apps read the
# pasteboard well after the Cmd+V keystroke; restoring too early makes them
# paste the previous contents instead of the transcript.
CLIPBOARD_RESTORE_SECONDS = 1.5
TAP_MAX_SECONDS = 0.45  # a press shorter than this counts as a tap
# Two taps within this window lock hands-free mode. 0.5s was tighter than a
# natural double-tap: real attempts logged at 0.6-0.8s apart missed the pair,
# so the gesture silently did nothing.
DOUBLE_TAP_SECONDS = 0.9
# Ignore a stop tap arriving right after locking. Without it, the release of
# the second tap — or a third from an over-eager double-tap — cancelled the
# lock instantly, recording a fraction of a second of silence that the
# speech model then hallucinated a paragraph from.
LOCK_GRACE_SECONDS = 0.6
HISTORY_SIZE = 10
LONG_RECORDING_SECONDS = 60  # elapsed counter turns amber past this
# Upper bound on transcribe+rewrite before the overlay gives up and hides.
# Generous: a 5-minute dictation plus a rewrite stays well inside it.
PIPELINE_TIMEOUT_SECONDS = 90
# After this much inference idleness, macOS has typically paged out the model
# weights (2.3 GB for Qwen alone), and the next dictation pays 5-10 s of
# page-in — measured: median 1.1 s back-to-back vs p90 7.1 s after an hour
# idle, worst 17.8 s. A warmup fired at record-start hides that behind the
# seconds the user spends speaking.
WARM_IDLE_SECONDS = 120
LOG_PATH = os.path.expanduser("~/Library/Logs/Kaho.log")
SUPPORT_DIR = os.path.expanduser("~/Library/Application Support/Kaho")
HISTORY_PATH = os.path.join(SUPPORT_DIR, "history.jsonl")
SETTINGS_PATH = os.path.join(SUPPORT_DIR, "settings.json")
DICTIONARY_PATH = os.path.join(SUPPORT_DIR, "dictionary.txt")
# The terms ride in the model's prompt on every dictation. There is no hard
# window any more (Whisper's was 224 tokens), but each term is prefill paid
# per dictation, and a bloated list dilutes the bias on the words you do say.
DICTIONARY_MAX_TERMS = 120
# "soto" vs "sotto" scores 0.89; "sato" (a real surname) 0.67 and is left alone
RESPELL_MIN_SIMILARITY = 0.85
# Ships with macOS: 236k words, the guard that keeps respell() off real words
ENGLISH_WORDS_PATH = "/usr/share/dict/words"
# Words read off the focused window at record start, passed as extra hotwords.
# The read runs while the user is still talking, so the budget only has to
# beat the shortest dictation; it bounds a slow app (Word and Notes answer
# accessibility queries slowly enough to need it) rather than a typical one,
# which reads in 10-40 ms. A name written in the thread being replied to went
# from 3/15 to 10/15 spelled right in an offline test with these as hotwords.
SCREEN_READ_SECONDS = 0.15
# Editing a selection waits on the user's app twice: once to read it, and
# once more for ⌘C when Accessibility can't. Both are short because the
# user is waiting with nothing on screen but the pill.
SELECTION_READ_SECONDS = 0.5
SELECTION_COPY_SECONDS = 0.5
# Finding the text field to put the pill on its screen happens on the key
# press, on the main thread, so a slow app gets very little time
PILL_SCREEN_READ_SECONDS = 0.1
SCREEN_MAX_NODES = 4000
# Fewer than the dictionary's cap: these are guesses about what the user will
# say, and every one dilutes the bias on the words they actually do say
SCREEN_MAX_TERMS = 40
SCREEN_TEXT_ATTRIBUTES = ("AXValue", "AXTitle", "AXDescription")
DICTIONARY_TEMPLATE = """\
# Kaho dictionary — one term per line.
#
# The speech model picks the likeliest spelling when audio is ambiguous, so
# listing your names, products, and jargon here biases it toward yours. Lines
# starting with # are ignored. Edits apply to the next dictation; no
# restart needed.

# Uncommented because the app cannot say its own name without it: the
# speech model hears "Kaho" and writes "Kahoot".
Kaho

# Your own names, products and jargon go below.
# Duckterm
# Kubernetes
"""
TITLES = {"loading": "…", "ready": "🎙", "recording": "🔴", "error": "⚠️"}
# The one place the version is written. install.sh and packaging/Kaho.spec read
# it from here, and tools/check_docs_sync.py fails the build when the top of
# CHANGELOG.md disagrees — the Kaho.spec copy had silently sat at 1.7.3 for six
# releases, which is what a bundle built without KAHO_VERSION would have shipped.
APP_VERSION = "2.4.11"
WEBSITE_URL = "https://kaho.utsava.dev/"
RELEASE_NOTES_URL = f"https://github.com/utsavanand/kaho/releases/tag/v{APP_VERSION}"
# Asked at launch and then once a day, only for the latest version number.
# GitHub's public API needs no account; nothing about the user is sent.
LATEST_RELEASE_API = "https://api.github.com/repos/utsavanand/kaho/releases/latest"
UPDATE_INTERVAL_SECONDS = 24 * 60 * 60
BUG_REPORT_EMAIL = "getutsava@gmail.com"
# Report a Bug posts here (the website's /api/kaho-report), which files it as
# an issue in a private repo. Tried in order: the site lives at kaho.utsava.dev,
# and Vercel's own name for it is the fallback if a filter blocks that domain
# (some ISP security filters blocked all of utsava.xyz, the old one).
REPORT_URLS = (
    "https://kaho.utsava.dev/api/kaho-report",
    "https://my-digital-card-three.vercel.app/api/kaho-report",
)
REPORT_LOG_LINES = 300
# An update is only installed if it is signed by this team and notarized
UPDATE_TEAM_ID = "C8CT7D82V3"
UPDATE_DIR = os.path.expanduser("~/Library/Caches/Kaho/update")
SETTINGS_URL = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
# One Kaho per user. A tester reopened Kaho to "apply" the Accessibility grant
# without quitting it, and two copies then recorded, transcribed and tried to
# paste every dictation. flock is released by the kernel when a process dies,
# so a crash can never leave the app locked out.
INSTANCE_LOCK_PATH = os.path.join(SUPPORT_DIR, "instance.lock")
# Touched by relaunch(). The replacement starts while this copy is still
# exiting, so for a few seconds the lock being held means "handover", not
# "another Kaho is running".
RELAUNCH_MARKER_PATH = os.path.join(SUPPORT_DIR, "relaunching")
LOCK_HANDOVER_SECONDS = 8
SHOW_NOTIFICATION = "com.utsavanand.kaho.show"
# How long after opening Privacy Settings an ungranted permission stops
# looking like "still clicking" and starts looking like a stale entry: one
# left by an older or moved copy, which macOS shows switched on but ignores.
STALE_GRANT_SECONDS = 45

jobs = queue.Queue()
audio_ops = queue.Queue()  # serialized PortAudio operations, see audio_control()
standby = None  # a capture process started ahead of the next recording; audio thread only
audio_op_started = None  # monotonic start of the op in flight, None when idle
# Guards the recording handoff — state, record_buf, stream, locked — between the
# main run loop (hotkey, UI) and the audio thread. Without it _open_stream's
# check-then-publish raced a key release: stop_recording read `stream` while it
# was still None, so the stream published an instant later belonged to nobody,
# was never closed, and left the microphone live until the next recording
# overwrote the reference. Held only around these assignments, never across a
# PortAudio call — those can block for seconds, which is why they run on the
# audio thread in the first place.
recording_lock = threading.Lock()
record_buf = None  # per-recording frame list; identity marks the active recording
stream = None
monitors = []
state = "loading"  # loading | ready | recording
input_device = None
input_name = "system default"
history = collections.deque(maxlen=HISTORY_SIZE)  # (time_str, text), newest first
history_version = 0
overlay = None
history_win = None
settings_win = None
status_item = None  # StatusItem delegate, so windows can refresh the menu
permission_win = None
locked = False
# True from launch until Accessibility is granted. While it is, the hotkey
# monitor never fires and paste is refused, so the menu bar says so.
needs_accessibility = False
# (bytes so far, total) during the first-run model download, else None
download_progress = None
instance_lock = None  # the held lock file descriptor; see acquire_instance_lock
# Bumped by Escape. A job carries the value it was queued with; when they no
# longer match, the result is dropped instead of pasted. MLX inference is one
# blocking call that cannot be interrupted, so cancelling suppresses the paste
# rather than stopping the work — which is the part that matters, since the
# damage is unwanted text landing in the user's document.
job_generation = 0
# Set when a recording is handed to the worker, cleared when that job is
# finished with. Cancellability has to come from this rather than from
# whether the pill is on screen: the watchdog used to hide the pill, which
# silently made Escape stop working on a job that was still running.
job_outstanding = False


class Recording:
    """One dictation's own state, from key-down to paste.

    Cancellation and instruction ranges used to be module globals, which
    meant they belonged to whichever recording touched them last. Starting a
    second dictation before the first finished let B clear A's instruction
    ranges, and cancelling B discarded A instead. Each recording now carries
    its own, and every queued operation holds the session it came from.

    `spans` are frame ranges spoken as instruction rather than message, as
    [start, end) pairs with the open range ending in None. Held, not latched:
    the key can be pressed and released as often as the user likes, so a
    thought can be interrupted with "make this formal" and then continue.
    They are positions within one recording rather than separate recordings,
    because stopping and reopening the stream loses ~60 ms at exactly the
    moment the user is mid-sentence.
    """

    __slots__ = ("buf", "cancelled", "chunk_queued", "done_frames", "frames", "next_check",
                 "parts", "pending", "released_at", "screen_done", "screen_terms", "spans",
                 "streaming")

    def __init__(self):
        self.buf = []
        self.spans = []
        self.cancelled = False
        # Words read off the focused window by a background thread; on the
        # recording rather than a global so a slow read can only ever land
        # in the dictation it was taken for
        self.screen_terms = None
        self.screen_done = False
        self.pending = False  # released, but final audio has not reached the worker
        # Streaming of long dictations: what has been transcribed so far, as
        # (transcript, cleaned or None) per stretch, and where it ends
        self.frames = 0
        self.next_check = 0
        self.done_frames = 0
        self.parts = []
        self.chunk_queued = False
        self.streaming = True
        # When the user let go of the key. The number that matters to them
        # starts here, not when the worker picks the job up: the old timer
        # began after jobs.get(), so microphone shutdown and queue waiting
        # were invisible and a four-second stall still logged 0.00s.
        self.released_at = None

    def mark_instruction(self, held):
        """Open or close an instruction range at the current frame."""
        frame = sum(len(chunk) for chunk in self.buf)
        open_span = self.spans and self.spans[-1][1] is None
        if held and not open_span:
            self.spans.append([frame, None])
            return "opened"
        if not held and open_span:
            self.spans[-1][1] = frame
            return "closed"
        return None

    def offer_screen_terms(self, terms):
        """Store the window's words unless the job has already started without them."""
        if not self.screen_done:
            self.screen_terms = terms

    def take_screen_terms(self):
        """The window's words if the read finished in time, then forget them.

        Transcription never waits on the read: a window that answers late is
        simply not used, and nothing it returns afterwards is kept.
        """
        self.screen_done = True
        terms, self.screen_terms = self.screen_terms, None
        return terms or ()

    def frozen_spans(self):
        """Ranges with any still-open one closed at the end of the audio.

        The hotkey can be released while the instruction key is still down.
        """
        total = sum(len(chunk) for chunk in self.buf)
        return [[a, total if b is None else b] for a, b in self.spans]


# The recording being captured right now, or None. Replaced rather than
# mutated when a new one starts, so an in-flight finalizer keeps its own.
recording = None
press_time = 0.0
last_tap = 0.0
# Pending start of an edit recording while the edit key is held alone
edit_hold_timer = None
# The current recording was started by holding the edit key, so releasing
# that key ends it
edit_recording = False
lock_time = 0.0  # when hands-free last engaged, for the grace period
settings = {"hotkey": "right_option", "rewrite": "off", "language": "auto",
            # Set once the user picks a language themselves; until then it
            # follows the Mac's (see default_language)
            "language_chosen": False,
            "trigger": "hold", "rewrite_backend": "local",
            "api_url": "", "api_model": cloud.AUTO, "stt_backend": "local",
            "stt_model": cloud.AUTO, "screen_words": True, "check_updates": True,
            # "kind:provider" -> {"ids": [best first], "checked": epoch seconds}
            "cloud_models": {}}
mlx_lm = None  # imported lazily by _load_rewriter — pulls in transformers (~2s)
rewriter = None  # (model, tokenizer) once loaded
rewriter_thread = None
last_inference = 0.0  # monotonic time of the last real or warmup inference
WARMUP = object()  # sentinel job: page the models back in before the audio lands
# One warmup in flight at a time; see start_recording
warmup_queued = False
rewriter_lock = threading.Lock()  # see ensure_rewriter
asr = None  # the speech model, loaded by backend
_english_words = None  # see english_words
_common_words = None  # see common_words


# Transcripts are sensitive: create log/history files 0600 instead of the
# umask default, in case the parent directory permissions ever loosen
def _private_opener(path, flags):
    return os.open(path, flags, 0o600)


def log(msg):
    # Best-effort by design: log() runs inside the exception handlers that
    # keep the workers alive, so it must never raise (full disk, broken pipe)
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        print(line, flush=True)
    except OSError:
        pass
    try:
        with open(LOG_PATH, "a", opener=_private_opener) as f:
            f.write(line + "\n")
    except OSError:
        pass


def hotkey_label():
    return HOTKEYS[settings["hotkey"]][2]


def _settings_key(saved, key):
    """A saved value only if it could be one of ours.

    Lists and dicts are unhashable, so testing them with `in` raises rather
    than simply not matching.
    """
    value = saved.get(key)
    return value if isinstance(value, str) else None


def load_settings():
    _load_saved_settings()
    if not settings["language_chosen"] and settings["language"] == "auto":
        settings["language"] = default_language()


def default_language():
    """The Mac's own language when Kaho can transcribe it, else auto-detect.

    Auto-detect was the default, and on a short or accented English clip it
    sometimes heard Hindi and wrote Hindi (bug report #3, Nov 2026). Someone
    who dictates in more than one language picks Detect automatically
    themselves.
    """
    for tag in AppKit.NSLocale.preferredLanguages() or []:
        code = str(tag).split("-")[0].lower()
        if code in LANGUAGES and code != "auto":
            return code
    return "auto"


def _load_saved_settings():
    """Unknown values fall back to defaults — a settings file written by a
    newer version must not brick this one."""
    try:
        with open(SETTINGS_PATH) as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return
    # Valid JSON that is not an object — a list, a bare null — gives
    # AttributeError on .get, and an unhashable value breaks the `in` tests
    # below. Both crashed startup, which is the one thing this function
    # exists to prevent.
    if not isinstance(saved, dict):
        log("settings file is not an object — using defaults")
        return
    if _settings_key(saved, "hotkey") in HOTKEYS:
        settings["hotkey"] = saved["hotkey"]
    # "bullets" became "structured" in 1.6.0 — without this the saved value no
    # longer matches and the mode silently reverts to Off
    raw_mode = _settings_key(saved, "rewrite")
    mode = {"bullets": "structured"}.get(raw_mode, raw_mode)
    if mode in REWRITE_MODES:
        settings["rewrite"] = mode
    if _settings_key(saved, "language") in LANGUAGES:
        settings["language"] = saved["language"]
    if isinstance(saved.get("language_chosen"), bool):
        settings["language_chosen"] = saved["language_chosen"]
    elif settings["language"] != "auto":
        # Saved before the flag existed: anything but the old default was a choice
        settings["language_chosen"] = True
    if _settings_key(saved, "trigger") in TRIGGERS:
        settings["trigger"] = saved["trigger"]
    if _settings_key(saved, "rewrite_backend") in REWRITE_BACKENDS:
        settings["rewrite_backend"] = saved["rewrite_backend"]
    if _settings_key(saved, "stt_backend") in STT_BACKENDS:
        settings["stt_backend"] = saved["stt_backend"]
    for key in ("api_url", "api_model", "stt_model"):
        if isinstance(saved.get(key), str):
            settings[key] = saved[key]
    if settings["api_model"] in OLD_DEFAULT_MODELS or not settings["api_model"]:
        settings["api_model"] = cloud.AUTO
    if not settings["stt_model"]:
        settings["stt_model"] = cloud.AUTO
    if isinstance(saved.get("cloud_models"), dict):
        settings["cloud_models"] = {
            k: v for k, v in saved["cloud_models"].items()
            if isinstance(v, dict) and isinstance(v.get("ids"), list)
            and isinstance(v.get("checked"), (int, float))}
    for key in ("screen_words", "check_updates"):
        if isinstance(saved.get(key), bool):
            settings[key] = saved[key]


def save_settings():
    try:
        with open(SETTINGS_PATH, "w", opener=_private_opener) as f:
            json.dump(settings, f)
    except OSError as e:
        log(f"could not save settings: {e}")


def read_dictionary():
    """Terms the user wants spelled their way. Re-read per dictation — the
    file is tiny, and edits should not need a relaunch."""
    try:
        with open(DICTIONARY_PATH) as f:
            lines = f.readlines()
    except OSError:
        return []
    terms = []
    for line in lines:
        term = line.strip()
        if term and not term.startswith("#"):
            terms.append(term)
    if len(terms) > DICTIONARY_MAX_TERMS:
        log(
            f"dictionary has {len(terms)} terms; using the first "
            f"{DICTIONARY_MAX_TERMS} (every term is prompt the model reads per dictation)"
        )
        terms = terms[:DICTIONARY_MAX_TERMS]
    return terms


def _load_word_lists():
    """Read the macOS word list once into both forms. Empty if the file is
    missing — respell() then relies on its similarity and length rules alone,
    and the screen filter keeps any name-like word."""
    global _english_words, _common_words
    try:
        with open(ENGLISH_WORDS_PATH) as f:
            lines = [line.strip() for line in f]
    except OSError:
        lines = []
    _english_words = {line.lower() for line in lines}
    _common_words = {line for line in lines if line.islower()}


def english_words():
    """Every listed word, lowercased — proper names included."""
    if _english_words is None:
        _load_word_lists()
    return _english_words


def common_words():
    """Only the entries the list itself spells in lowercase.

    The list also carries proper names ("Nguyen", "Kafka"), and
    lowercasing them all — right for respell(), which must never rewrite a
    name the user said — would throw away exactly the names the screen read
    is meant to find.
    """
    if _common_words is None:
        _load_word_lists()
    return _common_words


def _listed(low, words):
    """A listed word or a regular inflection of one. The macOS list is mostly
    base forms: it has "motion" but not "motions" or "reviewed"."""
    if low in words:
        return True
    return any(
        low.endswith(end) and low[: -len(end)] in words
        for end in ("s", "es", "ed", "d", "ing", "er", "ers", "ly")
    )


def is_english(word):
    return _listed(word.lower(), english_words())


def _worth_hinting(token):
    """Whether a word from the screen is the kind the model misspells."""
    # Numbers and dates are not vocabulary
    if not re.search(r"[^\W\d_]", token):
        return False
    low = token.lower()
    # An everyday word, however it is capitalized ("The", "Carpenter")
    if _listed(low, common_words()):
        return False
    name_like = (
        token[0].isupper()
        or re.search(r"[a-z][A-Z]", token)  # camelCase
        or any(c.isdigit() for c in token)
        or not token.isascii()  # Joaquín, Dálaigh
    )
    # Lowercase jargon ("ledgerd", "kubectl") only when no list knows it at all
    return bool(name_like) or not _listed(low, english_words())


def screen_terms(texts, dictionary):
    """Names and jargon from a window's text, most frequent first.

    Terms already in the dictionary are left out — they are passed anyway.
    """
    counts = collections.Counter()
    for token in re.findall(r"[^\W_][\w'’.+-]*", " ".join(texts)):
        token = token.strip(".'’+-")
        if 3 <= len(token) <= 30 and _worth_hinting(token):
            counts[token] += 1
    known = {term.lower() for term in dictionary}
    # most_common keeps first-seen order among ties
    return [t for t, _ in counts.most_common() if t.lower() not in known][:SCREEN_MAX_TERMS]


def _compact(s):
    return re.sub(r"[\s-]", "", s).lower()


def respell(text, terms):
    """Replace near-misses of dictionary terms with the dictionary's spelling.

    The model takes the dictionary as hotwords yet still wrote "Soto" for
    "Sotto" in 8 of 12 benchmark clips. Deliberately narrow, because a wrong
    "fix" is worse than the miss: a word is only replaced when it is within
    one letter of the term's length, at least RESPELL_MIN_SIMILARITY alike,
    not itself an English word ("motto" stays "motto"), and capitalized as
    the name the model took it for — the word list misses irregular forms,
    and "the postmen came" must not become "the Postman came". Exact matches
    also get the dictionary's casing ("PostgresQL" -> "PostgreSQL"), and two
    words that join into a term are merged ("Postgre SQL" -> "PostgreSQL").
    """
    if not terms:
        return text
    by_compact = {_compact(t): t for t in terms}
    single = [t for t in terms if " " not in t]
    words = list(re.finditer(r"[A-Za-z][A-Za-z'-]*", text))
    out, pos, i = [], 0, 0
    while i < len(words):
        m = words[i]
        # Two words the model split apart, separated by one space
        if i + 1 < len(words):
            nxt = words[i + 1]
            joined = text[m.start():nxt.end()]
            if nxt.start() - m.end() == 1 and _compact(joined) in by_compact:
                out += [text[pos:m.start()], by_compact[_compact(joined)]]
                pos, i = nxt.end(), i + 2
                continue
        word = m.group()
        # Respell the stem and keep a possessive: "Soto's" -> "Sotto's"
        stem, suffix = (word[:-2], word[-2:]) if word.lower().endswith("'s") else (word, "")
        # An English word is left as spoken, even an exact match: with "Swift"
        # in the dictionary, "a swift reply" must not become "a Swift reply"
        if is_english(stem):
            replacement = None
        else:
            replacement = by_compact.get(stem.lower()) or _near_miss(stem, single)
        if replacement and replacement != stem:
            out += [text[pos:m.start()], replacement + suffix]
            pos = m.end()
        i += 1
    out.append(text[pos:])
    return "".join(out)


def _near_miss(word, terms):
    low = word.lower()
    if len(low) < 4:
        return None
    best, best_ratio = None, RESPELL_MIN_SIMILARITY
    for term in terms:
        if abs(len(term) - len(low)) > 1:
            continue
        # A capitalized term ("Postman") only claims a word the model also
        # capitalized; a lowercase one ("kubectl") claims either
        if term[0].isupper() and not word[0].isupper():
            continue
        ratio = difflib.SequenceMatcher(None, low, term.lower()).ratio()
        if ratio >= best_ratio:
            best, best_ratio = term, ratio
    return best


def ensure_dictionary_file():
    if os.path.exists(DICTIONARY_PATH):
        return
    try:
        with open(DICTIONARY_PATH, "w", opener=_private_opener) as f:
            f.write(DICTIONARY_TEMPLATE)
    except OSError as e:
        log(f"could not create the dictionary file: {e}")


def append_history(text):
    global history_version
    history.appendleft((time.strftime("%H:%M"), text))
    history_version += 1
    try:
        with open(HISTORY_PATH, "a", opener=_private_opener) as f:
            f.write(json.dumps({"t": time.time(), "text": text}) + "\n")
    except OSError as e:
        log(f"could not persist history entry: {e}")


def read_history_file():
    """Returns [(epoch, text)], oldest first, skipping damaged lines — a
    truncated final write must never take the whole app down."""
    try:
        with open(HISTORY_PATH) as f:
            lines = f.readlines()
    except OSError:
        return []
    entries = []
    for line in lines:
        try:
            e = json.loads(line)
            epoch = float(e["t"])
            # json accepts NaN and Infinity, and float() takes them happily,
            # so a damaged timestamp passed this check and then crashed
            # time.localtime() at startup instead of being skipped here.
            if not math.isfinite(epoch):
                raise ValueError("non-finite timestamp")
            entries.append((epoch, str(e["text"])))
        except (ValueError, KeyError, TypeError):
            log("skipping a malformed history line")
    return entries


def load_history():
    global history_version
    for epoch, text in read_history_file()[-HISTORY_SIZE:]:
        history.appendleft((time.strftime("%H:%M", time.localtime(epoch)), text))
    history_version += 1


# Bluetooth mics (AirPods etc.) switch to the low-quality HFP codec when
# recording starts, losing ~1s of audio during the switch — so prefer the
# built-in mic over the system default.
def pick_input_device():
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0 and ("MacBook" in d["name"] or "Built-in" in d["name"]):
            return i, d["name"]
    return None, sd.query_devices(kind="input")["name"] + " (system default)"


# Serialize capture ownership on one executor. Native microphone calls now run
# in replaceable child processes: a CoreAudio hang cannot pin this executor and
# permanently disable later recordings. Models stay in the parent process.
def audio_control():
    global audio_op_started
    while True:
        op = audio_ops.get()
        audio_op_started = time.monotonic()
        try:
            op()
        except Exception as e:  # noqa: BLE001
            log(f"audio operation failed: {e!r}")
        audio_op_started = None


# A stop that is merely slow is not a wedge. CoreAudio can take seconds to
# release a device — observed at 4 s after cancelling a hands-free recording
# — and the old 5 s threshold reported that as permanently stuck, sending the
# user to Restart Kaho for something that recovered on its own a moment
# later. A genuine deadlock never returns at all, so a minute is still
# decisive while leaving slow releases alone.
WEDGE_SECONDS = 60


def audio_wedged():
    started = audio_op_started
    return started is not None and time.monotonic() - started > WEDGE_SECONDS


def audio_stalling():
    """True while an audio op has run long enough to be worth mentioning.

    Short of the wedge threshold, so the pill can say the device is being
    slow before it says to restart. A thread blocked inside CoreAudio cannot
    be interrupted from Python — no timeout, no signal, no kill — so saying
    so early is the only honest option between "fine" and "restart".
    """
    started = audio_op_started
    return started is not None and time.monotonic() - started > WEDGE_SECONDS / 6


def bundle_path():
    """The Kaho.app this code runs from (it may not end in .app from source)."""
    # NOT NSBundle.mainBundle(): a source install runs out of Homebrew's
    # Python.app, so that returns the Python framework and reopening it does
    # nothing at all — the app would quit and never come back. This file
    # lives in Kaho.app/Contents/Resources (Contents/Frameworks when frozen),
    # so walk up to the bundle.
    resources = os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(os.path.dirname(resources))


def relaunch(target=None, reason="to clear the wedged audio device"):
    """Quit and start a fresh copy — of this bundle, or of `target`.

    First written as the only way out of a wedged audio device: PortAudio's
    stop can block forever inside CoreAudio (observed in FinishStoppingStream
    after a long dictation), and that thread cannot be interrupted from here.
    Also used once Accessibility is granted and after moving to Applications.
    """
    path = target or bundle_path()
    if not path.endswith(".app"):
        log(f"not running from an app bundle ({path}) — quit and start it again by hand")
        AppKit.NSApp.terminate_(None)
        return
    try:
        with open(RELAUNCH_MARKER_PATH, "w"):
            pass
    except OSError:
        pass  # without it the replacement waits less; it still starts
    # `open -n` after a delay: the replacement has to start once this copy is
    # gone, or macOS just activates the dying instance instead of launching one
    subprocess.Popen(
        ["/bin/sh", "-c", f'sleep 1; open -n "{path}"'],
        start_new_session=True,
    )
    log(f"relaunching {path} {reason}")
    AppKit.NSApp.terminate_(None)


def relaunch_pending(now=None):
    """True if a relaunch started in the last few seconds (see RELAUNCH_MARKER_PATH)."""
    try:
        age = (now or time.time()) - os.path.getmtime(RELAUNCH_MARKER_PATH)
    except OSError:
        return False
    return age < LOCK_HANDOVER_SECONDS * 2


def acquire_instance_lock(path, wait=0.0):
    """Hold the single-instance lock: the open file descriptor, or None if
    another Kaho holds it for longer than `wait` seconds."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(0.2)


def classify_location(bundle, home):
    """Where the app is running from: applications, translocated, disk image
    or elsewhere. Only the first keeps its permissions reliably."""
    if "/AppTranslocation/" in bundle:
        # Gatekeeper runs a quarantined app that was never moved from a
        # random read-only path, and a grant made there doesn't follow it
        return "translocated"
    if bundle.startswith("/Volumes/"):
        return "disk image"
    for apps in ("/Applications/", os.path.join(home, "Applications") + "/"):
        if bundle.startswith(apps):
            return "applications"
    return "elsewhere"


def translocated_original(path):
    """Where a translocated bundle really lives, or None if it can't be told.

    Security.framework's SecTranslocate SPI — what Sparkle and LetsMove use;
    there is no public API for this.
    """
    try:
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        sec = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
        cf.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
        cf.CFURLCreateFromFileSystemRepresentation.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_bool]
        cf.CFURLGetFileSystemRepresentation.restype = ctypes.c_bool
        cf.CFURLGetFileSystemRepresentation.argtypes = [
            ctypes.c_void_p, ctypes.c_bool, ctypes.c_char_p, ctypes.c_long]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        sec.SecTranslocateCreateOriginalPathForURL.restype = ctypes.c_void_p
        sec.SecTranslocateCreateOriginalPathForURL.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        raw = path.encode()
        url = cf.CFURLCreateFromFileSystemRepresentation(None, raw, len(raw), True)
        if not url:
            return None
        original = sec.SecTranslocateCreateOriginalPathForURL(url, None)
        cf.CFRelease(url)
        if not original:
            return None
        buf = ctypes.create_string_buffer(4096)
        ok = cf.CFURLGetFileSystemRepresentation(original, True, buf, len(buf))
        cf.CFRelease(original)
        return buf.value.decode() if ok else None
    except (OSError, AttributeError):
        return None


def trash(path):
    """Move to the Trash — never delete: an older Kaho.app may be one the
    user wants back."""
    ok, _, error = AppKit.NSFileManager.defaultManager().trashItemAtURL_resultingItemURL_error_(
        AppKit.NSURL.fileURLWithPath_(path), None, None
    )
    if not ok:
        raise OSError(f"could not move {path} to the Trash: {error}")


APPLICATIONS_DIRS = ("/Applications", "~/Applications")


def copy_to_applications(source, destinations=APPLICATIONS_DIRS):
    """Copy the bundle into Applications and return where it went, or None.

    /Applications first, ~/Applications for accounts that can't write
    there. Quarantine is cleared on the copy: Gatekeeper already assessed
    this notarized app, and a still-quarantined copy that was never moved by
    the Finder gets translocated all over again.
    """
    for apps in destinations:
        apps = os.path.expanduser(apps)
        dest = os.path.join(apps, "Kaho.app")
        try:
            os.makedirs(apps, exist_ok=True)
            if os.path.exists(dest):
                if os.path.realpath(dest) == os.path.realpath(source):
                    return dest
                trash(dest)
            subprocess.run(["ditto", source, dest], check=True, capture_output=True, timeout=180)
            subprocess.run(["xattr", "-dr", "com.apple.quarantine", dest],
                           check=False, capture_output=True, timeout=60)
            return dest
        except (OSError, subprocess.SubprocessError) as e:
            log(f"could not copy Kaho into {apps}: {e}")
    return None


LOCATION_DESCRIPTIONS = {
    "translocated": "a temporary copy macOS made of the download",
    "disk image": "the disk image",
}


def check_install_location():
    """Offer to move a downloaded Kaho into Applications, before anything
    asks for a permission. Returns True when this copy is quitting so the
    moved one can start.

    Only the frozen app: a source install is built straight into
    /Applications by install.sh.
    """
    if not getattr(sys, "frozen", False):
        return False
    bundle = bundle_path()
    where = classify_location(bundle, os.path.expanduser("~"))
    if where == "applications":
        return False
    source = (translocated_original(bundle) if where == "translocated" else None) or bundle
    log(f"running from {where} ({source}) — offering to move to Applications")
    described = LOCATION_DESCRIPTIONS.get(where, os.path.dirname(source))
    choice = run_alert(
        "Move Kaho to Applications?",
        f"Kaho is running from {described}. macOS ties Kaho's permissions to "
        "where the app lives, so a copy run from here can lose them and stop "
        "pasting.\n\nKaho will copy itself to Applications and reopen from there.",
        ["Move to Applications", "Not Now"],
    )
    if choice != 0:
        log("move to Applications declined — continuing from here")
        return False
    dest = copy_to_applications(source)
    if dest:
        relaunch(dest, "from Applications")
        return True
    choice = run_alert(
        "Kaho couldn't move itself",
        "Drag Kaho into the Applications folder yourself, then open it from "
        "there. It will keep its permissions once it lives in Applications.",
        ["Show Kaho", "Open Applications", "Not Now"],
    )
    if choice == 0:
        AppKit.NSWorkspace.sharedWorkspace().activateFileViewerSelectingURLs_(
            [AppKit.NSURL.fileURLWithPath_(source)]
        )
    elif choice == 1:
        subprocess.run(["open", "/Applications"], check=False)
    return False


def start_screen_read(session):
    """Collect the focused window's names and jargon for this recording.

    The frontmost app is looked up here, on the main thread, at key-down — the
    window the user is about to dictate into. The read itself runs on its own
    thread: accessibility queries are synchronous IPC into the other app, and
    a busy app answers slowly.
    """
    app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    pid = app.processIdentifier() if app is not None else None
    threading.Thread(target=_read_screen, args=(session, pid), daemon=True).start()


def _read_screen(session, pid):
    # Never logs the words or any window text: only how many, and how long
    t0 = time.monotonic()
    if pid is None:
        log("[screen skipped: no focused app]")
        return
    if pid == os.getpid():
        log("[screen skipped: Kaho's own window]")
        return
    try:
        texts = window_texts(pid)
    except Exception as e:  # noqa: BLE001
        # Type only: an exception's message could quote the window
        log(f"[screen skipped: {type(e).__name__}]")
        return
    terms = screen_terms(texts, read_dictionary())
    session.offer_screen_terms(terms)
    log(f"[screen {len(terms)} words, {(time.monotonic() - t0) * 1000:.0f} ms]")


def _ax(element, attribute):
    err, value = ApplicationServices.AXUIElementCopyAttributeValue(element, attribute, None)
    return value if err == 0 else None


def _ax_rect(element):
    """(x, y, width, height) of an element, in screen coordinates measured
    from the top left of the primary display, or None."""
    position, size = _ax(element, "AXPosition"), _ax(element, "AXSize")
    if position is None or size is None:
        return None
    ok_p, point = ApplicationServices.AXValueGetValue(
        position, ApplicationServices.kAXValueCGPointType, None)
    ok_s, extent = ApplicationServices.AXValueGetValue(
        size, ApplicationServices.kAXValueCGSizeType, None)
    if not (ok_p and ok_s):
        return None
    return point.x, point.y, extent.width, extent.height


def focused_rect():
    """Where the user is typing: the focused element, else its window."""
    try:
        system = ApplicationServices.AXUIElementCreateSystemWide()
        ApplicationServices.AXUIElementSetMessagingTimeout(system, PILL_SCREEN_READ_SECONDS)
        element = _ax(system, "AXFocusedUIElement")
        if element is None:
            return None
        return _ax_rect(element) or _ax_rect(_ax(element, "AXWindow"))
    except Exception:  # noqa: BLE001
        # Another app's accessibility tree can be anything; the pill then
        # falls back to the mouse's screen
        return None


def screen_containing(point, frames):
    """Index of the frame containing a Cocoa point (origin bottom left)."""
    x, y = point
    for i, (fx, fy, fw, fh) in enumerate(frames):
        if fx <= x < fx + fw and fy <= y < fy + fh:
            return i
    return None


def screen_for_rect(rect, frames):
    """Index of the screen holding the centre of an accessibility rect.

    Accessibility measures from the primary display's top left, y down;
    Cocoa from its bottom left, y up. frames[0] is the primary display.
    """
    x, y, w, h = rect
    return screen_containing((x + w / 2, frames[0][3] - (y + h / 2)), frames)


def window_texts(pid):
    """The visible text of an app's focused window, within the time and node budget."""
    app = ApplicationServices.AXUIElementCreateApplication(pid)
    # Electron apps (Slack, VS Code, Notion) only build an accessibility tree
    # once asked, and the tree arrives after this read — so the first
    # dictation into one gets nothing, and later ones get the text.
    ApplicationServices.AXUIElementSetAttributeValue(app, "AXManualAccessibility", True)
    window = _ax(app, "AXFocusedWindow")
    if window is None:
        return []
    texts, stack, visited = [], [window], 0
    deadline = time.monotonic() + SCREEN_READ_SECONDS
    while stack and visited < SCREEN_MAX_NODES and time.monotonic() < deadline:
        element = stack.pop()
        visited += 1
        for attribute in SCREEN_TEXT_ATTRIBUTES:
            value = _ax(element, attribute)
            if isinstance(value, str) and value.strip():
                texts.append(value)
        # Reversed, so the walk reads top to bottom as the window does
        stack.extend(reversed(list(_ax(element, "AXChildren") or ())))
    return texts


def start_recording():
    global state, record_buf, recording
    if state != "ready":
        return
    if audio_wedged():
        # Say so on screen, not just in the log: this used to fail silently,
        # and the only symptom was dictation quietly not working
        log(
            "audio device is not responding — recording skipped. "
            "Use Restart Kaho in the menu to recover."
        )
        overlay.show_wedged()
        return
    with recording_lock:
        # Re-checked under the lock: the audio thread also moves `state` back to
        # "ready" when a mic open fails
        if state != "ready":
            return
        state = "recording"
        # A fresh object, not a reset: a finalizer still running for the
        # previous recording keeps the one it was given
        recording = Recording()
        buf = recording.buf
        record_buf = buf
    if settings["screen_words"]:
        start_screen_read(recording)
    overlay.show()
    if instruction_held():
        recording.mark_instruction(True)
        overlay.setPhase_("instructing")
    # Fire a warmup while the user is still speaking: the page-in of idle
    # model weights overlaps the recording instead of delaying the paste.
    # Same queue as real jobs, so it can never race the model.
    if state == "recording" and time.monotonic() - last_inference > WARM_IDLE_SECONDS:
        # One at a time: last_inference only moves when the worker actually
        # runs it, so several quick recordings each queued another warmup
        # and the real transcriptions waited behind the pile.
        global warmup_queued
        if not warmup_queued:
            warmup_queued = True
            jobs.put(WARMUP)
    session = recording
    audio_ops.put(lambda: _open_stream(buf, session))


def _capture_device():
    # PortAudio indices can differ between independently initialized
    # processes after hotplug. Resolve the selected name in the child.
    return input_name if input_device is not None else None


def _new_capture(callback=None, on_error=None):
    return audio_capture.InputStream(
        device=_capture_device(), samplerate=SAMPLE_RATE, channels=1, dtype="float32",
        callback=callback, on_error=on_error, log=log,
    )


def prepare_standby():
    """Start the next recording's capture process now, on the audio thread.

    The key press then only opens the microphone. Starting the process takes
    about 200 ms, over a second on a cold launch, and words spoken before the
    microphone opens are lost. The standby imports sounddevice and waits, with
    the microphone closed.
    """
    global standby
    if standby is not None and standby.usable() and standby.device == _capture_device():
        return
    _discard_standby()
    try:
        s = _new_capture()
        s.prepare()
    except Exception as e:  # noqa: BLE001
        # Not fatal: the next recording starts its own process, as before
        log(f"could not prepare the next microphone capture: {e!r}")
        return
    standby = s


def _take_standby():
    global standby
    s, standby = standby, None
    if s is not None and s.usable() and s.device == _capture_device():
        return s
    if s is not None:
        _close_quietly(s)
    return None


def _discard_standby():
    global standby
    s, standby = standby, None
    if s is not None:
        _close_quietly(s)


def _close_quietly(s):
    try:
        s.close()
    except audio_capture.CaptureError as e:
        log(f"could not discard the standby microphone process: {e}")


def _open_stream(buf, session=None):
    global stream, state, locked
    s = None
    try:
        def interrupted(message):
            def finish_interrupted():
                if record_buf is buf and state == "recording":
                    log(f"microphone interrupted — preserving captured speech: {message}")
                    stop_recording()
            AppHelper.callAfter(finish_interrupted)

        def capture(data, *_):
            buf.append(data)  # the reader supplies an owned array
            if session is not None:
                maybe_stream(session, len(data))

        s = _take_standby()
        if s is None:
            s = _new_capture(callback=capture, on_error=interrupted)
        else:
            s.callback, s.on_error = capture, interrupted
        s.start()
    except Exception as e:  # noqa: BLE001
        # Not just PortAudioError: anything else escaped to audio_control,
        # which logged it and moved on — leaving state at "recording" with
        # the pill up and the hotkey doing nothing, because start_recording
        # refuses to start when a recording is supposedly already running.
        #
        # start() can also fail after the stream was constructed, and an
        # unclosed stream keeps the device claimed — which makes the next
        # open fail too, turning one bad open into a permanent one.
        if s is not None:
            try:
                s.close()
            except Exception as close_error:  # noqa: BLE001
                log(f"could not close the failed stream: {close_error!r}")
        log(f"mic open failed: {e!r}\n(System Settings > Privacy & Security > Microphone)")
        prepare_standby()
        with recording_lock:
            current = buf is record_buf and state == "recording"
            if current:
                state = "ready"
                locked = False
        if current:
            AppHelper.callAfter(overlay.hide)
        return
    # Publishing under the same lock stop_recording holds is what keeps the
    # shutdown owned by exactly one side: either stop_recording already took
    # this recording down — it then passed s=None to _finish_recording and we
    # close the stream here — or it has yet to run and will find the stream in
    # `stream` and close it there.
    with recording_lock:
        current = buf is record_buf and state == "recording"
        if current:
            stream = s
    if not current:
        # Released before the stream finished opening — discard
        _shutdown_stream(s)


def _shutdown_stream(s):
    # close() must run even when stop() raises, or the abandoned stream can
    # keep the microphone device busy and wedge every later open
    try:
        s.stop()
    except (sd.PortAudioError, audio_capture.CaptureError) as e:
        log(f"mic stop failed: {e}")
    finally:
        try:
            s.close()
        except (sd.PortAudioError, audio_capture.CaptureError) as e:
            log(f"mic close failed: {e}")


def stop_recording():
    global state, stream, record_buf
    with recording_lock:
        if state != "recording":
            return
        state = "ready"
        # `stream` is still None when the open is in flight; _open_stream then
        # sees the recording is gone and closes its own stream
        s, buf, session = stream, record_buf, recording
        if session is not None:
            session.released_at = time.monotonic()
            session.pending = True
        stream = None
        record_buf = None
    # The pill stays up: the worker switches it to "Transcribing…" and hides
    # it when the paste lands. _finish_recording hides it for dropped audio,
    # and the watchdog below covers the case where the audio thread is wedged
    # in CoreAudio and _finish_recording never runs at all.
    overlay.setPhase_("transcribing")
    overlay.armWatchdog()
    audio_ops.put(lambda: _finish_recording(s, buf, session))


def _audio_or_drop_reason(buf):
    """Returns (audio, log line, pill message); exactly one of audio/pill is set.

    The pill message is what makes a drop visible. Writing only to the log
    meant a mic turned down read as the app being dead: the owner had the
    system input volume at 27, so speech peaked around 0.048 against a 0.025
    floor, and a run of quiet dictations vanished with nothing on screen.
    A too-short press is excluded on purpose — that is a stray keypress, and
    flashing a complaint at it would be noise.
    """
    if not buf:
        return None, "dropped: no audio captured", "No audio — check the mic"
    audio = np.concatenate(buf)[:, 0]
    secs = len(audio) / SAMPLE_RATE
    if secs < MIN_SECONDS:
        return None, f"dropped: {secs:.2f}s is under the {MIN_SECONDS}s minimum", None
    peak = float(np.abs(audio).max())
    if peak < 1e-6:
        return None, (
            f"dropped: {secs:.1f}s of pure silence — macOS delivered no mic signal "
            "(check System Settings > Privacy & Security > Microphone)"
        ), "No mic signal — check permissions"
    if peak < MIN_PEAK:
        return None, f"dropped: {secs:.1f}s too quiet to be speech (peak {peak:.3f})", \
            "Too quiet — turn up input volume"
    return audio, f"recorded {secs:.1f}s on '{input_name}' (peak {peak:.3f}), transcribing...", None


def _finish_recording(s, buf, session=None):
    """Hand the recording to the worker, then release the device.

    Freeze and drain the capture pipe first, then enqueue the immutable audio
    before native shutdown. The old callback kept appending to buf after release;
    moving its stream reference did not stop it. Child cleanup has a hard deadline
    and cannot leave the audio executor permanently unable to open the next mic.
    """
    if s is not None:
        try:
            s.freeze()
        except audio_capture.CaptureError as e:
            if session is not None:
                session.pending = False
            log(f"could not finalize microphone capture: {e}")
            _shutdown_stream(s)
            AppHelper.callAfter(overlay.showProblem_, "Mic interrupted — try again")
            prepare_standby()
            return
    # This recording's own cancel flag, not a global one: cancelling a later
    # dictation used to discard whichever recording finalized next.
    generation = job_generation
    if session is not None and session.cancelled:
        AppHelper.callAfter(overlay.hide)
    else:
        audio, message, pill = _audio_or_drop_reason(buf)
        log(message)
        if audio is None:
            if pill:
                AppHelper.callAfter(overlay.showProblem_, pill)
            else:
                AppHelper.callAfter(overlay.hide)
        else:
            spans = session.frozen_spans() if session is not None else []
            released = session.released_at if session is not None else None
            global job_outstanding
            job_outstanding = True
            jobs.put((audio, generation, spans, released, session))

    if session is not None:
        session.pending = False

    if s is not None:
        t0 = time.monotonic()
        _shutdown_stream(s)
        if time.monotonic() - t0 > 3:
            log("audio device was slow to release — another audio app may be fighting for the mic")
    prepare_standby()


def schedule_deferred_stop(tap_time):
    """Stop recording unless a second tap arrives first.

    A tap alone should end the dictation, but a tap that turns out to be the
    first half of a double-tap must not tear the audio stream down — reopening
    it ~60ms later returns a stream that records silence.
    """
    # Captured now: the timer must only ever stop the recording it was
    # scheduled for. Checking last_tap alone was not enough — a cancel resets
    # it to 0.0, so a timer left over from an abandoned tap could match again
    # and stop a recording the user had just started.
    session = recording

    def fire(_timer):
        # A newer tap, a lock, or a different recording superseded this one
        if locked or last_tap != tap_time or recording is not session:
            return
        stop_recording()

    AppKit.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
        DOUBLE_TAP_SECONDS, False, fire
    )


def handle_flags_changed(event):
    global locked, press_time, last_tap, lock_time
    keycode, device_mask, _ = HOTKEYS[settings["hotkey"]]
    instr_keys = instruction_keys()
    if handle_edit_key(event):
        return
    if event.keyCode() in instr_keys and state == "recording" and recording:
        # Held while any of them is down, so letting go of one Shift while
        # the other is still pressed doesn't end the instruction
        held = event.modifierFlags() & sum(instr_keys.values())
        changed = recording.mark_instruction(bool(held))
        if changed == "opened":
            overlay.setPhase_("instructing")
        elif changed == "closed":
            # Back to dictating: the pill returns to the level meter so the
            # two halves are always distinguishable on screen
            overlay.setPhase_("recording")
        return
    if event.keyCode() != keycode:
        return
    now = time.monotonic()
    if settings["trigger"] == "toggle":
        # One tap starts, the next stops. Only key-down matters, so the hold
        # and double-tap timing below is skipped entirely rather than being
        # made conditional in six places.
        if event.modifierFlags() & device_mask:
            if state == "recording":
                locked = False
                stop_recording()
            else:
                start_recording()
                # Only latch if it actually started: start_recording declines
                # when the audio device is wedged, and a stale lock would then
                # make the next tap try to stop a recording that never began
                if state == "recording":
                    # Reuses the hands-free flag so the recording outlives the
                    # key release, which is the whole point of toggle mode
                    locked = True
                    lock_time = now
        return
    if event.modifierFlags() & device_mask:  # key down
        if locked:
            # A tap arriving within the grace period is the tail of the
            # double-tap that just locked, not a deliberate stop
            if now - lock_time < LOCK_GRACE_SECONDS:
                return
            locked = False
            stop_recording()
        elif state == "recording" and now - last_tap < DOUBLE_TAP_SECONDS:
            # Second tap of a double-tap arriving before the pending stop ran.
            # Leave the live stream alone; key-up decides lock vs stop.
            press_time = now
        else:
            press_time = now
            start_recording()
    else:  # key up
        if locked or state != "recording":
            return
        if now - press_time < TAP_MAX_SECONDS:
            # Double-tap: keep recording hands-free until the next tap.
            # The stream is NOT stopped between the two taps. Tearing it down
            # and reopening ~60ms later handed back a stream that captured
            # silence — PortAudio had not finished releasing the device — so
            # hands-free recorded a quiet room while the user spoke.
            # last_tap starts at 0.0, so `now - last_tap` was only small
            # enough to match on a genuine second tap — but monotonic()
            # counts from boot, meaning the very first tap after a launch
            # near boot matched too, and thereafter the stale 0.0 never
            # updated because it was assigned in the else branch only.
            # Recording it on every tap makes the window mean what it says.
            first_tap = last_tap == 0.0
            recent = not first_tap and now - last_tap < DOUBLE_TAP_SECONDS
            last_tap = now
            if recent:
                locked = True
                lock_time = now
                last_tap = 0.0  # consumed; the next tap starts a fresh pair
                log(f"hands-free recording — tap {hotkey_label()} to stop")
                return
            # First short tap: hold the stream open briefly in case a second
            # tap is coming. Stopping immediately is what forced the reopen
            # that captured silence.
            schedule_deferred_stop(now)
            return
        stop_recording()


def handle_edit_key(event):
    """Hold the edit key alone with text selected to say how to change it.

    The mic opens once it has been held EDIT_HOLD_SECONDS with nothing else
    pressed, and everything said is an instruction for the selection.
    Releasing it ends the recording. Returns True when the event was handled.
    """
    global edit_recording
    code, mask = edit_key()
    if event.keyCode() != code:
        cancel_edit_hold()
        return False
    flags = event.modifierFlags()
    if state == "recording":
        if edit_recording and not flags & mask:
            edit_recording = False
            stop_recording()
            return True
        # Otherwise the usual instruction key inside a dictation
        return False
    # Whatever recording it started is over (Escape, the watchdog...)
    edit_recording = False
    if state != "ready" or overlay.is_working():
        cancel_edit_hold()
        return True
    if flags & mask and not flags & MODIFIER_DEVICE_BITS & ~mask:
        schedule_edit_hold()
    else:
        cancel_edit_hold()
    return True


def schedule_edit_hold():
    global edit_hold_timer
    cancel_edit_hold()
    edit_hold_timer = AppKit.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
        EDIT_HOLD_SECONDS, False, start_edit_recording
    )


def cancel_edit_hold():
    global edit_hold_timer
    if edit_hold_timer is not None:
        edit_hold_timer.invalidate()
        edit_hold_timer = None


def start_edit_recording(_timer=None):
    """The edit key has been held alone long enough: listen for the edit."""
    global edit_hold_timer, edit_recording
    edit_hold_timer = None
    if state != "ready" or overlay.is_working():
        return
    if ax_selected_text() == "":
        # The app says nothing is selected: Shift held for something else
        return
    start_recording()
    if state == "recording":
        edit_recording = True
        # instruction_held() already opened the span; this covers a key
        # released in the instant before the HID state was read
        if recording.mark_instruction(True) == "opened":
            overlay.setPhase_("instructing")


def interrupt_edit_key(_event=None):
    """Another key or a click while the edit key is down: it was Shift for
    a capital, a Shift-arrow or a Shift-click, not an edit."""
    global edit_recording
    cancel_edit_hold()
    if edit_recording and state == "recording":
        edit_recording = False
        cancel_pending_job()


ESCAPE_KEYCODE = 53


def cancel_pending_job():
    """Escape: drop whatever is in flight instead of pasting it.

    MLX inference is a single blocking call, so the transcription or rewrite
    already running cannot be stopped — bumping the generation makes the
    worker throw the result away when it finishes. Recording, by contrast,
    really is stopped.
    """
    global job_generation, locked
    pending = recording is not None and recording.pending
    if state != "recording" and not overlay.is_working() and not pending:
        return False
    job_generation += 1
    if pending:
        recording.cancelled = True
    if state == "recording":
        # Marked on this recording, not on a global: the generation counter
        # cannot cover it either, because _finish_recording runs later on the
        # audio thread and reads the counter after the bump has landed.
        if recording is not None:
            recording.cancelled = True
        locked = False
        stop_recording()
        log("cancelled the recording")
    else:
        log("cancelled — the result will be discarded")
    overlay.hide()
    return True


def handle_key_down(event):
    if event.keyCode() == ESCAPE_KEYCODE:
        return cancel_pending_job()
    interrupt_edit_key()
    return False


def handle_global_key_down(event):
    # Global monitors require a void return. Passing the boolean-returning
    # handler directly makes PyObjC raise on every keypress, even when idle.
    handle_key_down(event)


MOUSE_DOWN_MASK = (AppKit.NSEventMaskLeftMouseDown | AppKit.NSEventMaskRightMouseDown
                   | AppKit.NSEventMaskOtherMouseDown)


# NSEvent monitors instead of a CGEventTap: same job for a single modifier
# key, but gated on Accessibility only — a tap would additionally require
# the Input Monitoring permission (this is how Wispr Flow gets away with
# fewer grants). With Accessibility missing the global monitor silently
# never fires, hence the startup permission check.
def install_hotkey_monitors():
    global monitors
    monitors = [
        AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
            AppKit.NSEventMaskFlagsChanged, handle_flags_changed
        ),
        AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
            AppKit.NSEventMaskFlagsChanged, lambda e: (handle_flags_changed(e), e)[1]
        ),
        # Escape cancels. Global so it works while dictating into another app,
        # which is the only place a dictation is ever in flight.
        AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
            AppKit.NSEventMaskKeyDown, handle_global_key_down
        ),
        # Locally, swallow the Escape that cancels so it does not also reach
        # the focused window; pass every other key through untouched.
        AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
            AppKit.NSEventMaskKeyDown, lambda e: None if handle_key_down(e) else e
        ),
        # A Shift-click extends a selection; it must not also start an edit
        AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
            MOUSE_DOWN_MASK, interrupt_edit_key
        ),
        AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
            MOUSE_DOWN_MASK, lambda e: (interrupt_edit_key(e), e)[1]
        ),
    ]


def looks_hallucinated(text):
    """True when the model has fallen into a repetition loop.

    Even above the silence floor it sometimes emits one word hundreds of
    times ("videos videos videos..."). Pasting that into the user's editor
    is worse than pasting nothing, so the worker drops it.
    """
    words = text.split()
    if len(words) < 20:
        return False
    # A genuine sentence reuses words; 400 repeats of one token does not.
    unique_ratio = len({w.lower().strip(".,!?") for w in words}) / len(words)
    return unique_ratio < 0.12


def transcribe(audio, use_dictionary=True, screen=(), use_cloud=True):
    """`screen` words bias the model but never feed respell(): a word that
    happens to be on screen must not rewrite a word the user said.

    `use_cloud=False` for warmups: they exist to page in the local model,
    and must never send a half second of silence to a paid API.
    """
    terms = read_dictionary() if use_dictionary else []
    hotwords = terms + list(screen)
    text = transcribe_cloud(audio, hotwords) if use_cloud else None
    if text is None:
        # Whisper needed condition_on_previous_text=False to stop one 30 s
        # window's bad guess seeding the next. This model decodes the whole
        # dictation in one pass, so there is no window-to-window context to cut.
        text = asr.generate(
            audio,
            hotwords=hotwords or None,
            # None lets the model detect; it takes the language's name, not its code
            language=None if settings["language"] == "auto" else LANGUAGES[settings["language"]],
        ).text.strip()
    cleaned = strip_hotword_echo(text, hotwords)
    if cleaned != text:
        dropped = len(text.split()) - len(cleaned.split())
        log(f"dropped {dropped} words: the model wrote out its hint words instead of speech")
        if not cleaned:
            return ""
        text = cleaned
    return respell(text, terms)


def transcribe_cloud(audio, hotwords):
    """The chosen cloud provider's transcript, or None to use the local model."""
    provider = settings["stt_backend"]
    if provider == "local":
        return None
    key = get_api_key(provider)
    if not key:
        log(f"{provider}: no API key stored — transcribing on this Mac")
        return None
    model = resolve_model("stt", provider, key)
    if not model:
        log(f"{provider}: no transcription model available — transcribing on this Mac")
        return None
    t0 = time.monotonic()
    try:
        text = cloud.transcribe(
            provider, key, model, audio, SAMPLE_RATE,
            language=None if settings["language"] == "auto" else settings["language"],
            terms=hotwords, custom_url=settings["api_url"], context=https_context())
    except cloud.CloudError as e:
        log(f"{provider} transcription failed: {e} — transcribing on this Mac")
        return None
    log(f"[transcribed via {provider} {model} {time.monotonic() - t0:.2f}s]")
    return text


# Fewest hint words, back to back in the prompt's order, that count as the
# model writing out its prompt rather than the user saying them
ECHO_MIN_HINTS = 5
# The cloud transcription prompt's own words (cloud.transcribe), which come
# back with the list when a cloud model echoes it
_ECHO_PREAMBLE = ("words", "that", "may", "come", "up")


def _echo_words(text):
    """Words for matching: lowercased, split on spaces and commas, with
    sentence punctuation trimmed (hyphens and dots inside a word stay)."""
    return [(m.start(), m.end(), m.group().strip(".;:!?\"'()").lower())
            for m in re.finditer(r"[^\s,]+", text)]


def strip_hotword_echo(text, hotwords):
    """The transcript with any written-out hint-word list cut out of it.

    The hint words reach the model as one comma-separated line in its
    prompt. On audio with no speech in it (a stray tap, a breath, a long
    pause) it writes that line out. 2.4.6 dropped a transcript that was
    nothing but the list, but in a long dictation, transcribed in stretches
    while the user talks, a pause lands inside a stretch with speech around
    it: on Nov 25 the list was pasted twice in the middle of a 179 s
    dictation, run into the words on either side ("…a dialog box kaho,
    Sotto, Duckterm, … Inbox, PRs Also, think of…").

    So the list is cut wherever it appears: any run of ECHO_MIN_HINTS or
    more hint words back to back in the prompt's order, however many times
    it repeats. Speech that names a few of them has words of its own
    between, and a spoken list is in the speaker's order, not the prompt's.
    """
    canon, owner = [], []
    for word in _ECHO_PREAMBLE:
        canon.append(word)
        owner.append(-1)
    for n, hint in enumerate(hotwords):
        for _, _, word in _echo_words(hint):
            canon.append(word)
            owner.append(n)
    tokens = _echo_words(text)
    live = list(range(len(tokens)))
    cut = set()
    while live:
        words = [tokens[i][2] for i in live]
        m = difflib.SequenceMatcher(None, words, canon, autojunk=False).find_longest_match(
            0, len(words), 0, len(canon))
        if len({owner[k] for k in range(m.b, m.b + m.size)} - {-1}) < ECHO_MIN_HINTS:
            break
        run = live[m.a:m.a + m.size]
        cut.update(run)
        live = live[:m.a] + live[m.a + m.size:]
    if not cut:
        return text
    # Each run of cut words goes as one span, commas between them included
    out, pos, i = [], 0, 0
    while i < len(tokens):
        if i not in cut:
            i += 1
            continue
        j = i
        while j + 1 in cut:
            j += 1
        out.append(text[pos:tokens[i][0]])
        pos = tokens[j][1]
        # The list's own trailing comma, if it had one
        if text[pos:pos + 1] == ",":
            pos += 1
        i = j + 1
    out.append(text[pos:])
    # Rejoin around the gaps: no doubled spaces, no space before punctuation
    cleaned = re.sub(r"\s+([,.!?])", r"\1", re.sub(r"\s{2,}", " ", "".join(out)))
    cleaned = cleaned.strip(" ,")
    return cleaned if re.search(r"\w", cleaned) else ""


def echoes_hotwords(text, hotwords):
    """True when the whole transcript is the hint-word list rather than speech."""
    return bool(text.strip()) and not strip_hotword_echo(text, hotwords)


def ensure_rewriter():
    """Start the loader unless the model is already loaded or on its way.

    The check and the start have to be atomic: this is called from the backend
    thread at startup and from the menu and the settings window on the main
    thread, and two callers landing together each downloaded and loaded their
    own copy of a 2.3 GB model.
    """
    global rewriter_thread
    with rewriter_lock:
        if rewriter or (rewriter_thread and rewriter_thread.is_alive()):
            return
        rewriter_thread = threading.Thread(target=_load_rewriter, daemon=True)
        rewriter_thread.start()


def _load_rewriter():
    global mlx_lm, rewriter
    try:
        # Deferred import: pulls in transformers (~2s), skipped entirely when
        # rewrite stays off
        import mlx_lm
        log(f"loading rewrite model {REWRITE_REPO}@{REWRITE_REVISION[:8]} (first run downloads ~2.3 GB)...")
        t0 = time.monotonic()
        path = huggingface_hub.snapshot_download(REWRITE_REPO, revision=REWRITE_REVISION)
        model, tokenizer = mlx_lm.load(path)
        # Warmup: pays Metal kernel compilation now instead of on the first
        # real dictation
        mlx_lm.generate(model, tokenizer, prompt="hi", max_tokens=1)
        rewriter = (model, tokenizer)
        log(f"rewrite model ready in {time.monotonic() - t0:.1f}s")
    except Exception as e:  # noqa: BLE001
        # The repr alone has twice sent a debugging session down the wrong
        # path: an ImportError names the missing module, not the import that
        # went looking for it
        log(f"rewrite model failed to load: {e!r} — dictations paste unrewritten")
        log(traceback.format_exc().rstrip())


def clean_as_is_probability(text):
    """How sure the rewrite model is that Clean up would change nothing."""
    import mlx.core as mx

    model, tokenizer = rewriter
    ids = tokenizer.apply_chat_template(
        [{"role": "user", "content": CLEAN_CHECK_PROMPT.format(text=text)}],
        add_generation_prompt=True,
        enable_thinking=False,
    )
    letters = mx.array([tokenizer.encode(c, add_special_tokens=False)[0] for c in "AB"])
    logits = model(mx.array([ids]))[0, -1]
    return mx.softmax(logits[letters].astype(mx.float32))[0].item()


def rewrite(text, mode):
    """Returns the rewritten text, or None to paste the transcript as-is."""
    # Checked before the local model, not after: a cloud backend has to work
    # even when the on-device model never loaded
    backend = settings["rewrite_backend"]
    if backend != "local":
        t0 = time.monotonic()
        out = call_rewrite_api(backend, REWRITE_PROMPTS[mode].format(text=text))
        if out:
            log(f"[rewrite {mode} via {backend} {time.monotonic() - t0:.2f}s]")
            return out
    if rewriter is None:
        log("rewrite skipped: model not loaded yet — pasted the raw transcript")
        return None
    if mode == "clean":
        t0 = time.monotonic()
        # A failed check must not cost the rewrite: fall through and generate
        try:
            p = clean_as_is_probability(text)
        except Exception as e:  # noqa: BLE001
            log(f"clean check failed: {e!r} — rewriting anyway")
            p = 0.0
        if p >= SKIP_REWRITE_CONFIDENCE:
            log(f"[rewrite skipped {time.monotonic() - t0:.2f}s] already clean (p={p:.2f})")
            return None
    model, tokenizer = rewriter
    t0 = time.monotonic()
    # A failed rewrite must never cost the user their words — fall back to
    # pasting the raw transcript. The template call is inside the try for the
    # same reason: it raises on a tokenizer without a chat template.
    try:
        prompt = tokenizer.apply_chat_template(
            [{"role": "user", "content": REWRITE_PROMPTS[mode].format(text=text)}],
            add_generation_prompt=True,
            enable_thinking=False,  # Qwen3: answer directly, no chain-of-thought
        )
        out = mlx_lm.generate(
            model,
            tokenizer,
            prompt=prompt,
            max_tokens=2 * len(tokenizer.encode(text)) + 64,
        ).strip()
    except Exception as e:  # noqa: BLE001
        log(f"rewrite failed: {e!r} — pasted the raw transcript")
        return None
    if not out:
        log("rewrite returned nothing — pasted the raw transcript")
        return None
    if mode == "clean" and lost_negation(text, out):
        log("rewrite dropped a negation — pasted the raw transcript")
        return None
    log(f"[rewrite {mode} {time.monotonic() - t0:.2f}s]")
    return out


def get_api_key(backend):
    """The stored key for a backend, or "" if there is none.

    Keychain rather than settings.json: the settings file is plain JSON in
    Application Support, and an API key sitting in it is a credential leaked
    to anything that can read the user's home directory.
    """
    out = subprocess.run(
        ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
         "-a", backend, "-w"],
        capture_output=True, text=True, check=False,
    )
    return out.stdout.strip() if out.returncode == 0 else ""


def set_api_key(backend, key):
    if not key:
        subprocess.run(
            ["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE,
             "-a", backend],
            capture_output=True, check=False,
        )
        return
    # -U updates in place rather than erroring when one already exists
    subprocess.run(
        ["security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE,
         "-a", backend, "-w", key],
        capture_output=True, check=False,
    )


def call_rewrite_api(backend, prompt):
    """Send one prompt to a cloud model. Returns the text, or None on failure.

    Returning None rather than raising is deliberate: every caller falls back
    to the on-device model, so a dead network or a bad key costs latency and
    quality, never the user's words.
    """
    key = get_api_key(backend)
    if not key:
        log(f"{backend}: no API key stored — using the on-device model")
        return None
    model = resolve_model("rewrite", backend, key)
    if not model:
        log(f"{backend}: no model available — using the on-device model")
        return None
    try:
        return cloud.chat(backend, key, model, prompt, custom_url=settings["api_url"],
                          context=https_context()) or None
    except cloud.CloudError as e:
        # CloudError never carries the key or the response body: both can
        # put the transcript or the credential into a log the user may share
        log(f"{backend} request failed: {e} — using the on-device model")
        return None


def resolve_model(kind, provider, key):
    """The model to use: the user's pick, else the best the key can use.

    The list is fetched once and kept for MODEL_LIST_MAX_AGE; a dictation
    only waits on it the first time after a key is set without one.
    """
    chosen = settings["stt_model" if kind == "stt" else "api_model"]
    if chosen and chosen != cloud.AUTO:
        return chosen
    entry = settings["cloud_models"].get(f"{kind}:{provider}")
    if not entry:
        refresh_models(provider, key)
        entry = settings["cloud_models"].get(f"{kind}:{provider}")
    return entry["ids"][0] if entry and entry["ids"] else None


def refresh_models(provider, key=None, ids=None):
    """Ask the provider which models the key can use and rank them for each
    job it does. Returns False when the list could not be fetched."""
    if ids is None:
        key = key or get_api_key(provider)
        if not key:
            return False
        try:
            ids = cloud.list_models(provider, key, settings["api_url"], https_context())
        except cloud.CloudError as e:
            log(f"{provider}: could not list models ({e})")
            return False
    now = time.time()
    for kind in cloud.PROVIDERS[provider]["kinds"]:
        ranked = (cloud.rank_rewrite_models(provider, ids) if kind == "rewrite"
                  else cloud.rank_stt_models(provider, ids))
        settings["cloud_models"][f"{kind}:{provider}"] = {"ids": ranked[:40], "checked": now}
        if ranked:
            log(f"{provider}: best {'transcription' if kind == 'stt' else 'rewrite'} "
                f"model is {ranked[0]}")
    save_settings()
    return True


def refresh_stale_models():
    """In the background, re-ask each provider in use, at most once a day,
    so Auto moves to a newer model when the provider ships one."""
    for provider in {settings["rewrite_backend"], settings["stt_backend"]} - {"local"}:
        checked = min((v["checked"] for k, v in settings["cloud_models"].items()
                       if k.endswith(f":{provider}")), default=0)
        if time.time() - checked > MODEL_LIST_MAX_AGE:
            refresh_models(provider)
    AppHelper.callAfter(refresh_settings_ui)


def rewrite_with_instruction(text, instruction):
    """Rewrite the dictation the way the spoken instruction asked.

    Returns None to paste the transcript unchanged, matching rewrite().
    """
    backend = settings["rewrite_backend"]
    if backend != "local":
        t0 = time.monotonic()
        out = call_rewrite_api(
            backend, INSTRUCTION_PROMPT.format(instruction=instruction, text=text))
        if out:
            log(f'[instructed via {backend} {time.monotonic() - t0:.2f}s] "{instruction}"')
            return out
        # call_rewrite_api already said why; fall through to on-device
    if rewriter is None:
        log("instruction ignored: rewrite model not loaded — pasted as-is")
        return None
    model, tokenizer = rewriter
    t0 = time.monotonic()
    # The template call is inside the try with the generation: it can raise
    # on a tokenizer without a chat template, and outside it that threw away
    # a transcript the user had already successfully dictated.
    try:
        prompt = tokenizer.apply_chat_template(
            [{"role": "user", "content": INSTRUCTION_PROMPT.format(
                instruction=instruction, text=text)}],
            add_generation_prompt=True,
            enable_thinking=False,
        )
        out = mlx_lm.generate(
            model, tokenizer, prompt=prompt,
            # Room to expand: "make it a formal email" legitimately produces
            # more words than were dictated
            max_tokens=3 * len(tokenizer.encode(text)) + 128,
        ).strip()
    except Exception as e:  # noqa: BLE001
        log(f"instructed rewrite failed: {e!r} — pasted the raw transcript")
        return None
    if not out:
        log("instructed rewrite returned nothing — pasted the raw transcript")
        return None
    log(f'[instructed {time.monotonic() - t0:.2f}s] "{instruction}"')
    return out


def set_clipboard(text):
    subprocess.run("pbcopy", input=text.encode(), check=True)


# Clipboard managers (Maccy, Paste, Raycast) archive everything that lands on
# the pasteboard. These types are the community convention asking them not to:
# a dictated transcript is transient, and often private.
TRANSIENT_TYPES = (
    "org.nspasteboard.TransientType",
    "org.nspasteboard.AutoGeneratedType",
)


def secure_input_holder():
    """Best-effort name of the process holding secure input. Failure path
    only — ioreg is slow, and the name just makes the log line actionable."""
    try:
        out = subprocess.run(
            ["ioreg", "-l", "-w", "0"], capture_output=True, text=True, timeout=4, check=False
        ).stdout
        m = re.search(r'"kCGSSessionSecureInputPID"=(\d+)', out)
        if m:
            name = subprocess.run(
                ["ps", "-p", m.group(1), "-o", "comm="],
                capture_output=True, text=True, timeout=2, check=False,
            ).stdout.strip()
            return os.path.basename(name) or None
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def paste_blocked_reason():
    """Why a synthetic Cmd+V would go nowhere, or None if it should land.

    Checked per paste, not just at startup: Accessibility can be revoked
    while running, and secure input comes and goes with password prompts.
    """
    if not Quartz.CGPreflightPostEventAccess():
        return (
            "Accessibility permission is missing — enable Kaho in "
            "System Settings > Privacy & Security > Accessibility"
        )
    if _carbon.IsSecureEventInputEnabled():
        holder = secure_input_holder()
        held = f" (held by {holder})" if holder else ""
        return (
            f"secure input is active{held} — a password prompt or a terminal "
            "with Secure Keyboard Entry is blocking synthetic keystrokes"
        )
    return None


def press_command(keycode):
    """Send ⌘ plus a key to the front app."""
    for key_down in (True, False):
        event = Quartz.CGEventCreateKeyboardEvent(None, keycode, key_down)
        Quartz.CGEventSetFlags(event, Quartz.kCGEventFlagMaskCommand)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)


def read_selection():
    """The text selected in the front app, or None if there is none.

    Accessibility first. Only when the app can't answer at all (some
    terminals and web views) does Kaho copy the selection with ⌘C. An app
    that answers with an empty selection really has nothing selected, and
    ⌘C there could copy something else: VS Code copies the whole line.
    """
    selected = ax_selected_text()
    if selected is None:
        return copy_selection()
    return selected if selected.strip() else None


def _focused_element():
    system = ApplicationServices.AXUIElementCreateSystemWide()
    # A hung app would otherwise block for the system default of about six
    # seconds
    ApplicationServices.AXUIElementSetMessagingTimeout(system, SELECTION_READ_SECONDS)
    return _ax(system, "AXFocusedUIElement")


def ax_selected_text():
    """The selection as Accessibility reports it: "" for none, None when the
    app can't say."""
    focused = _focused_element()
    selected = _ax(focused, "AXSelectedText") if focused is not None else None
    return selected if isinstance(selected, str) else None


def selection_read_only():
    """True only when the app says its selection can't be typed over, like a
    sent message in a chat or a terminal's scrollback. Pasting there does
    nothing, so the edit would silently vanish."""
    focused = _focused_element()
    if focused is None:
        return False
    err, settable = ApplicationServices.AXUIElementIsAttributeSettable(
        focused, "AXSelectedText", None)
    return err == 0 and not settable


def copy_selection():
    """Copy the selection with ⌘C, then put the user's clipboard back."""
    pb = AppKit.NSPasteboard.generalPasteboard()
    before = pb.changeCount()
    previous = pb.stringForType_(AppKit.NSPasteboardTypeString)
    press_command(C_KEYCODE)
    deadline = time.monotonic() + SELECTION_COPY_SECONDS
    while pb.changeCount() == before:
        if time.monotonic() >= deadline:
            # Nothing selected, or the app ignored ⌘C
            return None
        time.sleep(0.02)
    copied = pb.stringForType_(AppKit.NSPasteboardTypeString)
    if previous is not None:
        pb.clearContents()
        pb.setString_forType_(previous, AppKit.NSPasteboardTypeString)
    return copied if copied and copied.strip() else None


def paste(text):
    """Paste the transcript, then hand the clipboard back.

    Overwriting the clipboard on every dictation was the documented v1
    behaviour, and it is a genuine annoyance: copy something, dictate, and the
    copy is gone. Restoring is guarded by changeCount so a clipboard the user
    changed in the meantime is never clobbered.
    """
    pb = AppKit.NSPasteboard.generalPasteboard()
    previous = pb.stringForType_(AppKit.NSPasteboardTypeString)

    pb.clearContents()
    pb.declareTypes_owner_([AppKit.NSPasteboardTypeString, *TRANSIENT_TYPES], None)
    pb.setString_forType_(text, AppKit.NSPasteboardTypeString)
    change_count = pb.changeCount()

    press_command(V_KEYCODE)

    if previous is None:
        return

    def restore(_timer):
        # Only restore if nothing else touched the pasteboard since our write;
        # otherwise we would overwrite whatever the user just copied.
        if pb.changeCount() != change_count:
            return
        pb.clearContents()
        pb.setString_forType_(previous, AppKit.NSPasteboardTypeString)

    # Long enough for slow apps to read the pasteboard before we put it back.
    # Restoring too early is the classic bug: the app pastes the OLD clipboard.
    AppHelper.callAfter(
        lambda: AppKit.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
            CLIPBOARD_RESTORE_SECONDS, False, restore
        )
    )


# All slow work happens here: the hotkey handler runs on the main run loop,
# and blocking it would freeze the menu bar and delay key handling.
def split_audio(audio, spans):
    """Separate the dictated message from the spoken instruction.

    Returns (message, instruction), either of which may be empty. The key can
    be pressed and released repeatedly, so both halves are gathered from
    however many pieces the user produced.
    """
    if not spans:
        return audio, None
    message, instruction = [], []
    cursor = 0
    for start, end in spans:
        if start > cursor:
            message.append(audio[cursor:start])
        instruction.append(audio[start:end])
        cursor = end
    if cursor < len(audio):
        message.append(audio[cursor:])
    return (
        np.concatenate(message) if message else audio[:0],
        np.concatenate(instruction) if instruction else None,
    )


STREAM = object()  # job marker: transcribe the next stretch of a long recording


def maybe_stream(session, frames):
    """Queue the next stretch once there is enough unprocessed audio.

    Runs on the audio reader thread for every delivered buffer, so it only
    counts and compares; the worker finds the cut and does the work.
    """
    session.frames += frames
    if session.frames < session.next_check or session.chunk_queued or not session.streaming:
        return
    session.next_check = session.frames + SAMPLE_RATE * STREAM_CHECK_SECONDS
    if (session.frames >= SAMPLE_RATE * STREAM_AFTER_SECONDS
            and session.frames - session.done_frames
            >= SAMPLE_RATE * (STREAM_CHUNK_SECONDS + STREAM_SEARCH_SECONDS)):
        session.chunk_queued = True
        jobs.put((STREAM, session, job_generation))


def find_cut(audio, start):
    """Where the next stretch should end, or None to wait for more audio.

    The middle of the longest pause from STREAM_CHUNK_SECONDS -
    STREAM_SEARCH_SECONDS past `start`: one of sentence length until
    STREAM_PATIENT_SECONDS in, any real pause after that. Waiting costs
    nothing, since the work still happens while the user talks. Past
    STREAM_MAX_SECONDS without one, the quietest 200 ms near the target.
    """
    if (len(audio) < SAMPLE_RATE * STREAM_AFTER_SECONDS
            or len(audio) - start < SAMPLE_RATE * (STREAM_CHUNK_SECONDS + STREAM_SEARCH_SECONDS)):
        return None
    lo = start + SAMPLE_RATE * (STREAM_CHUNK_SECONDS - STREAM_SEARCH_SECONDS)
    hi = min(len(audio), start + SAMPLE_RATE * STREAM_MAX_SECONDS)
    frame = SAMPLE_RATE // 50  # 20 ms
    region = audio[lo:hi][: (hi - lo) // frame * frame].reshape(-1, frame)
    rms = np.sqrt(np.mean(np.square(region), axis=1))
    # Relative to this speaker's loudness here: a pause is 20 dB under it
    quiet = rms < max(0.002, 0.1 * float(np.percentile(rms, 90)))
    best_len = best_mid = 0
    run = 0
    for i, q in enumerate(quiet):
        run = run + 1 if q else 0
        if run > best_len:
            best_len, best_mid = run, i - run // 2
    have = len(audio) - start
    needed = (STREAM_SENTENCE_PAUSE_SECONDS if have < SAMPLE_RATE * STREAM_PATIENT_SECONDS
              else STREAM_MIN_PAUSE_SECONDS)
    if best_len * frame >= SAMPLE_RATE * needed:
        return lo + best_mid * frame + frame // 2
    if have < SAMPLE_RATE * STREAM_MAX_SECONDS:
        return None
    window = SAMPLE_RATE // 5
    target_lo = start + SAMPLE_RATE * (STREAM_CHUNK_SECONDS - STREAM_SEARCH_SECONDS)
    target_hi = start + SAMPLE_RATE * (STREAM_CHUNK_SECONDS + STREAM_SEARCH_SECONDS)
    quietest = min(range(target_lo, target_hi - window, window // 2),
                   key=lambda i: float(np.mean(np.square(audio[i:i + window]))))
    return quietest + window // 2


def stream_chunk(session, generation):
    """Transcribe the next stretch of a recording that is still going."""
    global last_inference
    session.chunk_queued = False
    if not session.streaming or session.cancelled or generation != job_generation:
        return
    if session.spans:
        # An instruction applies to the whole text: the final job does it all
        session.streaming = False
        return
    audio = np.concatenate(list(session.buf))[:, 0]
    start = session.done_frames
    cut = find_cut(audio, start)
    if cut is None:
        return
    t0 = time.monotonic()
    piece = audio[start:cut]
    # Screen words only once they have arrived; take_screen_terms() is the
    # final job's, and would stop a late read from landing
    screen = session.screen_terms or ()
    text = transcribe(piece, screen=screen) if np.abs(piece).max() >= MIN_PEAK else ""
    if looks_hallucinated(text):
        log(f"dropped a streamed stretch: looks like a repetition loop ({len(text.split())} words)")
        text = ""
    cleaned = None
    if text and settings["rewrite"] == "clean":
        cleaned = rewrite(text, "clean") or text
    session.parts.append((text, cleaned))
    session.done_frames = cut
    field = _join_field()
    if field is not None and len(session.parts) > 1:
        prev, cur = list(session.parts[-2]), list(session.parts[-1])
        if prev[field] and cur[field]:
            prev[field], cur[field] = repair_join(prev[field], cur[field])
            session.parts[-2], session.parts[-1] = tuple(prev), tuple(cur)
    last_inference = time.monotonic()
    log(f"[streamed {len(piece) / SAMPLE_RATE:.1f}s in {time.monotonic() - t0:.2f}s]")
    # Never logged: transcripts only ever go to history
    AppHelper.callAfter(show_live_text, session, live_text(session.parts))


def live_text(parts):
    """The last few words streamed so far, as the pill shows them."""
    words = join_parts(parts, "", cleaned=settings["rewrite"] == "clean").split()
    return ("… " if len(words) > LIVE_WORDS else "") + " ".join(words[-LIVE_WORDS:])


def show_live_text(session, text):
    """Caption the pill with the words so far, on the main thread.

    Posted from the worker after a stretch, so it can land after release,
    Escape, an instruction or the next recording; only the recording it was
    transcribed for, still being dictated, may show it.
    """
    if (not text or state != "recording" or recording is not session
            or session.cancelled or session.spans):
        return
    overlay.setLiveText_(text)


JOIN_WORDS = 12  # words either side of a join that the repair looks at
JOIN_PROMPT = (
    "Two pieces of one dictation were transcribed separately and joined at "
    "\" | \". Fix only the punctuation and capitalization where they meet, so "
    "it reads as one continuous speaker: remove a full stop that splits a "
    "sentence, and lowercase a word that was capitalized only because a piece "
    "started there. Do not add, remove, reorder or change any word. Reply "
    "with the text only, without the \" | \".\n\nText:\n{text}"
)


def _bare_words(text):
    return [w for w in re.sub(r"[^\w'\s-]", " ", text.lower()).split() if w]


def repair_join(before, after):
    """`before` and `after` with the punctuation where they meet made continuous.

    Stretches are transcribed separately, so each one's end can get a full
    stop and the next a capital even mid-sentence. Only the words at the join
    go to the model, and its answer is used only if every word is unchanged.
    """
    if not before or not after or rewriter is None:
        return before, after
    a, b = before.split(), after.split()
    head, tail = a[-JOIN_WORDS:], b[:JOIN_WORDS]
    model, tokenizer = rewriter
    try:
        prompt = tokenizer.apply_chat_template(
            [{"role": "user", "content": JOIN_PROMPT.format(
                text=" ".join(head) + " | " + " ".join(tail))}],
            add_generation_prompt=True,
            enable_thinking=False,
        )
        out = mlx_lm.generate(model, tokenizer, prompt=prompt,
                              max_tokens=2 * len(tokenizer.encode(" ".join(head + tail))) + 16).strip()
    except Exception as e:  # noqa: BLE001
        log(f"join repair failed: {e!r} — kept as transcribed")
        return before, after
    fixed = out.replace(" | ", " ").split()
    if len(fixed) != len(head) + len(tail) or _bare_words(" ".join(fixed)) != _bare_words(" ".join(head + tail)):
        return before, after
    # Only the join itself is taken from the answer: the last word's
    # punctuation and the next word's capital. The model also lowercased
    # everything else it saw, "I" and names included, which turned most of a
    # 110 s dictation lowercase.
    last, first = fixed[len(head) - 1], fixed[len(head)]
    joined = not re.search(r"[.?!]['\"]?$", last) and re.search(r"[.?!]['\"]?$", a[-1])
    if joined and first[:1].islower() and not re.fullmatch(r"I(['’].*)?", re.sub(r"[^\w'’]", "", b[0])):
        first = b[0][:1].lower() + b[0][1:]
    else:
        first = b[0]
    if not joined:
        last = a[-1]
    return " ".join(a[:-1] + [last]), " ".join([first] + b[1:])


def _join_field():
    """Which version of each stretch is pasted: cleaned in clean mode, raw
    when rewriting is off, and none for modes that rewrite the whole text."""
    return {"clean": 1, "off": 0}.get(settings["rewrite"])


def join_parts(parts, tail, cleaned):
    """The streamed stretches and the final one, in order."""
    pieces = [(c or t) if cleaned else t for t, c in parts] + [tail]
    return " ".join(p for p in pieces if p)


def run_job(audio, generation, spans, released, t0, session=None):
    """Transcribe, optionally rewrite, and paste one recording.

    Split out of worker() so the cancel path can be tested against the real
    code rather than a copy of it. `continue` in the loop becomes `return`.
    """
    global last_inference
    # Taken now, not awaited: a window that has not answered yet is skipped
    screen = session.take_screen_terms() if session is not None else ()
    instruction = None
    # Streamed stretches only stand when nothing was said as an instruction;
    # otherwise the whole recording goes through the instruction path below
    parts = session.parts if session is not None and session.parts and not spans else []
    if parts:
        log(f"streamed {len(parts)} stretches while recording; "
            f"{(len(audio) - session.done_frames) / SAMPLE_RATE:.1f}s left at release")
        audio = audio[session.done_frames:]
    message_audio, instruction_audio = split_audio(audio, spans)
    if instruction_audio is not None:
        if len(instruction_audio) < SAMPLE_RATE * MIN_SECONDS:
            # Too brief to be an instruction, but the user still marked it as
            # one, so it must not be transcribed into their message. Keeping
            # the full audio here spoke the instruction back at them.
            audio = message_audio
            log("instruction too short to use — pasting the dictation as-is")
        else:
            # Two transcriptions, one recording: the stream stayed open across
            # every toggle, so no speech is lost at the boundaries.
            audio = message_audio
            instruction = transcribe(instruction_audio).strip()
            if not instruction:
                log("instruction was empty — pasting the dictation as-is")
    # Shift pressed a moment after the hotkey leaves a sliver of message
    # audio before the instruction; there is nothing in it to transcribe
    if (instruction or parts) and len(audio) < SAMPLE_RATE * MIN_SECONDS:
        text = ""
    else:
        text = transcribe(audio, screen=screen)
    if generation != job_generation:
        # The models did run, so this still counts against idle warmup
        last_inference = time.monotonic()
        log("cancelled during transcription — nothing pasted")
        return
    if looks_hallucinated(text):
        log(f"dropped: transcription looks like a repetition loop ({len(text.split())} words)")
        if not parts:
            AppHelper.callAfter(overlay.hide)
            return
        text = ""  # only the last stretch; the streamed ones were checked as they came
    if instruction and not text.strip():
        # Only an instruction was spoken, so it is about text already written
        edit_selection(instruction, generation, released, t0)
        return
    mode = settings["rewrite"]
    if text and instruction:
        # A spoken instruction overrides the configured mode: the user just
        # said what they want, which is more specific than a saved setting.
        AppHelper.callAfter(overlay.setPhase_, "rewriting")
        text = rewrite_with_instruction(text, instruction) or text
        if generation != job_generation:
            last_inference = time.monotonic()
            log("cancelled during rewriting — nothing pasted")
            return
    elif parts:
        # Each streamed stretch was cleaned as it came; only the last is left
        if mode == "clean" and text:
            AppHelper.callAfter(overlay.setPhase_, "rewriting")
            text = rewrite(text, "clean") or text
        field = _join_field()
        if field is not None and text:
            last = list(parts[-1])
            if last[field]:
                last[field], text = repair_join(last[field], text)
                parts = [*parts[:-1], tuple(last)]
        if mode == "clean":
            text = join_parts(parts, text, cleaned=True)
        else:
            text = join_parts(parts, text, cleaned=False)
            if text and mode != "off":
                # Other modes shape the whole text, so they run once at the end
                AppHelper.callAfter(overlay.setPhase_, "rewriting")
                text = rewrite(text, mode) or text
        if generation != job_generation:
            last_inference = time.monotonic()
            log("cancelled during rewriting — nothing pasted")
            return
    elif text and mode != "off":
        AppHelper.callAfter(overlay.setPhase_, "rewriting")
        text = rewrite(text, mode) or text
        if generation != job_generation:
            last_inference = time.monotonic()
            log("cancelled during rewriting — nothing pasted")
            return
    if text:
        deliver(text)
    else:
        AppHelper.callAfter(overlay.hideStale_)
    last_inference = time.monotonic()
    log(f"[{job_timing(released, t0)}] {text or '(empty transcription, nothing pasted)'}")


def deliver(text):
    """Paste the result, or leave it on the clipboard and say why not."""
    reason = paste_blocked_reason()
    if reason is None:
        paste(text)
        append_history(text)
        AppHelper.callAfter(overlay.finishStale_)
        return
    # Leave the transcript on the clipboard (no restore) so one manual
    # Cmd+V recovers the dictation, and say so on the pill — a silent
    # no-op here reads as a dead app.
    set_clipboard(text)
    append_history(text)
    log(f"paste blocked: {reason} — transcript is on the clipboard")
    AppHelper.callAfter(overlay.showProblem_, blocked_pill_text(reason))
    if "Accessibility" in reason:
        AppHelper.callAfter(accessibility_lost)


def edit_selection(instruction, generation, released, t0):
    """Rewrite the text selected in the front app the way the instruction says.

    The rewrite is pasted while the selection is still active, so it
    replaces the selection.
    """
    global last_inference
    selected = read_selection()
    if not selected:
        log(f'nothing selected to apply the instruction to: "{instruction}"')
        AppHelper.callAfter(overlay.showProblem_, "Select text to edit")
        return
    AppHelper.callAfter(overlay.setPhase_, "rewriting")
    text = rewrite_with_instruction(selected, instruction)
    last_inference = time.monotonic()
    if generation != job_generation:
        log("cancelled during rewriting — selection left as it was")
        return
    if not text:
        # rewrite_with_instruction already logged why
        AppHelper.callAfter(overlay.showProblem_, "Couldn't rewrite — unchanged")
        return
    if selection_read_only():
        set_clipboard(text)
        append_history(text)
        log("selection is read-only — the edit is on the clipboard")
        AppHelper.callAfter(overlay.showProblem_, "Can't edit here — copied, ⌘V")
        return
    deliver(text)
    log(f'[{job_timing(released, t0)}] edited {len(selected)} selected characters: "{instruction}"')


def job_timing(released, t0):
    """How long the user actually waited, and where it went.

    The headline number is release-to-paste, because that is the wait they
    experience. The old one started when the worker picked the job up, so
    microphone shutdown and queue time were invisible: the audit advanced a
    test clock four seconds inside stop() and the job still logged 0.00s.

    The queue share is only broken out when it is large enough to matter;
    on an idle app it is a millisecond and printing it every time is noise.
    """
    now = time.monotonic()
    if released is None:
        return f"{now - t0:.2f}s"
    waited = now - released
    queued = t0 - released
    if queued >= 0.25:
        return f"{waited:.2f}s, {queued:.2f}s of it waiting"
    return f"{waited:.2f}s"


def worker():
    global last_inference, job_outstanding, warmup_queued
    while True:
        job = jobs.get()
        t0 = time.monotonic()
        if job is WARMUP:
            warmup_queued = False
            try:
                transcribe(np.zeros(SAMPLE_RATE // 2, dtype=np.float32), use_dictionary=False,
                           use_cloud=False)
                if rewriter is not None and settings["rewrite"] != "off":
                    model, tokenizer = rewriter
                    mlx_lm.generate(model, tokenizer, prompt="hi", max_tokens=1)
                log(f"[warmup {time.monotonic() - t0:.2f}s] models paged back in")
            except Exception as e:  # noqa: BLE001
                log(f"warmup failed (harmless): {e!r}")
            last_inference = time.monotonic()
            continue
        if job[0] is STREAM:
            _, session, generation = job
            try:
                stream_chunk(session, generation)
            except Exception as e:  # noqa: BLE001
                # The final job then transcribes whatever wasn't streamed
                session.streaming = False
                log(f"streaming failed: {e!r} — finishing the recording at release")
            continue
        # The sole worker must outlive any single bad job, or dictation dies
        # silently while the UI still shows ready
        try:
            audio, generation, spans, released, session = job
            run_job(audio, generation, spans, released, t0, session)
        except Exception as e:  # noqa: BLE001
            AppHelper.callAfter(overlay.hide)
            log(f"transcription failed: {e!r} — dictation continues")
        finally:
            # In a finally: a job that raised is still finished with, and
            # leaving this set would arm Escape against nothing forever
            job_outstanding = False


def download_percent(done, total):
    # 99 until the call returns: the blob directory can also hold leftovers
    # from other revisions, so bytes on disk can pass the total early
    return min(99, int(done * 100 / total)) if total else 0


def format_download(done, total):
    return (f"Downloading speech model… {download_percent(done, total)}% "
            f"({done / 1e9:.1f} of {total / 1e9:.1f} GB)")


# snapshot_download's network-bytes bar (hub 1.x). Its bytes-written bar only
# moves when a whole file finishes, and the cache folder can't be watched
# either: with hf-xet the large files appear only once complete, so both sat
# at 0% for most of a two-minute download.
DOWNLOAD_BAR_NAME = "huggingface_hub.snapshot_download.transfer"


def download_model():
    """The model snapshot, publishing download progress for the menu bar.

    Returns (path, downloaded): downloaded is False on a cache hit.
    """
    global download_progress
    from huggingface_hub.utils import tqdm as hf_tqdm

    written = [0]

    class ToMenu(hf_tqdm):
        """huggingface_hub's own bar class, so its thread pool keeps working,
        also feeding the bytes it reports into the menu bar."""

        def __init__(self, *args, **kwargs):
            self.to_menu = kwargs.get("name") == DOWNLOAD_BAR_NAME
            super().__init__(*args, **kwargs)

        def update(self, n=1):
            # Before super(): a bar with no terminal is disabled, and a
            # disabled tqdm ignores updates
            if self.to_menu and n:
                global download_progress
                written[0] += int(n)
                download_progress = (written[0], MODEL_DOWNLOAD_BYTES)
            return super().update(n)

    try:
        path = huggingface_hub.snapshot_download(
            MODEL_REPO, revision=MODEL_REVISION, tqdm_class=ToMenu
        )
    finally:
        download_progress = None
    return path, written[0] > 0


def backend():
    global state, input_device, input_name, last_inference
    # Without this boundary a failed download/device/model init leaves the
    # menu bar stuck on "…" forever with no explanation
    global asr
    try:
        input_device, input_name = pick_input_device()
        log(f"mic: {input_name}")
        # Started while the models load, so not even the first dictation
        # waits for the capture process
        audio_ops.put(prepare_standby)
        log(f"loading {MODEL_REPO}@{MODEL_REVISION[:8]} (first run downloads {MODEL_SIZE_LABEL})...")
        t0 = time.monotonic()
        path, downloaded = download_model()
        asr = load_model(path)
        # Warmup on silence: pays model load + Metal kernel compilation now
        # instead of on the first real dictation
        transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32), use_dictionary=False,
                   use_cloud=False)
        last_inference = time.monotonic()
        log(f"model ready in {time.monotonic() - t0:.1f}s — hold {hotkey_label()} to dictate")
        threading.Thread(target=update_loop, name="Kaho update check", daemon=True).start()
        state = "ready"
        if downloaded and not needs_accessibility:
            # After minutes of a progress counter, say plainly that it's done
            AppHelper.callAfter(overlay.announce_, "Ready to dictate")
        threading.Thread(target=worker, daemon=True).start()
        if settings["rewrite"] != "off":
            ensure_rewriter()
    except Exception as e:  # noqa: BLE001
        state = "error"
        log(f"startup failed: {e!r}")
        AppHelper.callAfter(startup_failed_alert, e)


def startup_failed_alert(error):
    choice = run_alert(
        "Kaho failed to start",
        f"{error}\n\nIf this was the first run, check your internet connection "
        "(the model downloads once from Hugging Face) and relaunch. Details are "
        "in the log.",
        ["Open Log", "Quit"],
    )
    if choice == 0:
        subprocess.run(["open", LOG_PATH], check=False)
    else:
        AppKit.NSApp.terminate_(None)


def run_alert(title, text, buttons):
    AppKit.NSApp.activateIgnoringOtherApps_(True)
    alert = AppKit.NSAlert.alloc().init()
    alert.setMessageText_(title)
    alert.setInformativeText_(text)
    for b in buttons:
        alert.addButtonWithTitle_(b)
    # Join all Spaces and float over fullscreen apps — otherwise the alert
    # opens on another desktop and the user never sees it
    alert.window().setCollectionBehavior_(
        AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
        | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
    )
    return alert.runModal() - AppKit.NSAlertFirstButtonReturn


def accessibility_state(trusted, opened_at, now):
    """granted, waiting, or stale — stale once Privacy Settings has been open
    for a while without the grant taking, the signature of an entry left by
    an older or moved copy that macOS shows switched on but ignores."""
    if trusted:
        return "granted"
    if opened_at is not None and now - opened_at >= STALE_GRANT_SECONDS:
        return "stale"
    return "waiting"


def blocked_pill_text(reason):
    """The pill's few words for why a paste didn't land. The transcript is on
    the clipboard either way, hence the ⌘V."""
    if "Accessibility" in reason:
        return "Needs Accessibility · ⌘V"
    if "secure input" in reason:
        return "Secure input on · ⌘V"
    return PHASE_LABELS["blocked"]


def watch_accessibility():
    """Ask for Accessibility, and restart into it the moment it's granted.

    Replaces a modal alert that told the user to quit and reopen: it blocked
    the model download until dismissed, and users reopened without quitting,
    which started a second copy. The system prompt only appears once per
    app, so the window explains it every time.
    """
    global needs_accessibility
    if needs_accessibility or Quartz.CGPreflightPostEventAccess():
        return
    needs_accessibility = True
    Quartz.CGRequestPostEventAccess()
    log("missing permission: Accessibility — waiting for it, checking every second")
    permission_win.show()
    permission_win.startWatching()


def show_yourself():
    """What another launch, or a click on the Dock icon, brings up."""
    if needs_accessibility:
        permission_win.show()
    else:
        history_win.show()


PERMISSION_TEXT = {
    "waiting": (
        "Allow Kaho to type for you",
        (
            "Kaho pastes your words into other apps, which macOS only allows "
            "with the Accessibility permission.\n\nClick Open Privacy Settings "
            "and switch Kaho on. Kaho notices straight away and restarts "
            "itself; there's nothing else to do."
        ),
    ),
    "stale": (
        "Kaho still can't paste",
        (
            "macOS hasn't given Kaho access yet. If Kaho already shows as "
            "switched on, that entry belongs to an older or moved copy of "
            "Kaho.\n\nSelect Kaho in the list and click −, then click + and "
            "choose Kaho in your Applications folder."
        ),
    ),
}


class PermissionWindow(AppKit.NSObject):
    """Explains the Accessibility permission, and watches for it.

    A window rather than an alert: runModal() starves every NSTimer in the
    process, including the one that notices the grant.
    """

    def show(self):
        if not getattr(self, "window", None):
            self.buildWindow()
        self.applyMode()
        AppKit.NSApp.activateIgnoringOtherApps_(True)
        self.window.makeKeyAndOrderFront_(None)

    def buildWindow(self):
        mask = AppKit.NSWindowStyleMaskTitled | AppKit.NSWindowStyleMaskClosable
        window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            ((0, 0), (460, 230)), mask, AppKit.NSBackingStoreBuffered, False
        )
        window.setTitle_("Kaho")
        window.setReleasedWhenClosed_(False)
        window.setLevel_(AppKit.NSFloatingWindowLevel)
        window.center()
        content = window.contentView()
        self.heading = make_label("", 24, 186, 15, bold=True)
        self.body = AppKit.NSTextField.wrappingLabelWithString_("")
        self.body.setFrame_(((24, 62), (412, 116)))
        self.body.setFont_(AppKit.NSFont.systemFontOfSize_(13))
        self.primary = AppKit.NSButton.buttonWithTitle_target_action_(
            "Open Privacy Settings", self, "openSettings:"
        )
        self.primary.setFrame_(((266, 16), (176, 32)))
        self.primary.setKeyEquivalent_("\r")
        self.secondary = AppKit.NSButton.buttonWithTitle_target_action_(
            "Show Kaho in Finder", self, "revealApp:"
        )
        self.secondary.setFrame_(((106, 16), (160, 32)))
        self.restartButton = AppKit.NSButton.buttonWithTitle_target_action_(
            "Restart Kaho", self, "restartKaho:"
        )
        self.restartButton.setFrame_(((14, 16), (96, 32)))
        for view in (self.heading, self.body, self.primary, self.secondary, self.restartButton):
            content.addSubview_(view)
        self.window = window

    def applyMode(self):
        mode = getattr(self, "mode", "waiting")
        heading, body = PERMISSION_TEXT[mode]
        self.heading.setStringValue_(heading)
        self.body.setStringValue_(body)
        # Recovery buttons only once the simple path has had its chance
        self.secondary.setHidden_(mode != "stale")
        self.restartButton.setHidden_(mode != "stale")

    def startWatching(self):
        if getattr(self, "timer", None):
            return
        self.opened_at = None
        self.mode = "waiting"
        self.timer = AppKit.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            1.0, self, "tick:", None, True
        )

    def tick_(self, _timer):
        st = accessibility_state(
            Quartz.CGPreflightPostEventAccess(), getattr(self, "opened_at", None), time.monotonic()
        )
        if st == "granted":
            self.timer.invalidate()
            self.timer = None
            log("Accessibility granted")
            # The hotkey monitor was installed while untrusted and does not
            # start firing on its own; a fresh process picks the grant up
            relaunch(reason="so the new Accessibility permission takes effect")
        elif st == "stale" and getattr(self, "mode", "waiting") != "stale":
            self.mode = "stale"
            log(f"Accessibility still missing {STALE_GRANT_SECONDS}s after opening "
                "Privacy Settings — showing the remove-and-re-add steps")
            self.show()
            if status_item:
                status_item.rebuildMenu()

    def openSettings_(self, _sender):
        open_privacy_settings()

    def revealApp_(self, _sender):
        AppKit.NSWorkspace.sharedWorkspace().activateFileViewerSelectingURLs_(
            [AppKit.NSURL.fileURLWithPath_(bundle_path())]
        )

    def restartKaho_(self, _sender):
        relaunch(reason="to pick up the Accessibility permission")


def open_privacy_settings():
    if permission_win and getattr(permission_win, "opened_at", None) is None:
        permission_win.opened_at = time.monotonic()
    AppKit.NSWorkspace.sharedWorkspace().openURL_(AppKit.NSURL.URLWithString_(SETTINGS_URL))


def accessibility_lost():
    """A paste was refused for want of Accessibility: say so and fix it,
    whether it was never granted or revoked while Kaho was running."""
    watch_accessibility()
    if needs_accessibility:
        permission_win.show()


def status_item_onscreen():
    """True only if every status-bar window we own is actually on screen.

    A hidden status item reports more than one layer-25 window: one phantom
    that claims to be onscreen and the real one that does not. Returning on
    the first match therefore reported "visible" for an icon buried in the
    notch, and the Dock fallback never ran — leaving no way into the app.
    """
    pid = os.getpid()
    wins = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionAll, Quartz.kCGNullWindowID)
    found = [
        w for w in (wins or [])
        if w.get("kCGWindowOwnerPID") == pid and w.get("kCGWindowLayer") == 25
    ]
    if not found:
        return None
    return all(w.get("kCGWindowIsOnscreen", False) for w in found)


OVERLAY_SIZE = (196, 36)
BAR_COUNT = 22
# A dictation long enough to stream shows its last few words beside the
# level meter, on a pill widened to fit them
LIVE_WORDS = 8
LIVE_TEXT_WIDTH = 520
# Labels for the phases that run after the key is released. Without these the
# pill vanished on release and multi-second transcribe+rewrite work looked
# like nothing was happening.
PHASE_LABELS = {
    "transcribing": "Transcribing…",
    "rewriting": "Rewriting…",
    "done": "Pasted",
    "blocked": "Not pasted — ⌘V",
    "wedged": "Mic stuck — Restart Kaho",
    "instructing": "Instruction…",
    "ready": "Ready to dictate",
}

# Secure input (password fields, Terminal's "Secure Keyboard Entry", sudo
# prompts) silently swallows synthetic keystrokes: transcription succeeds,
# the clipboard fills, and nothing appears — which reads as "Kaho is
# broken". Carbon exposes the state so we can say so instead.
_carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
_carbon.IsSecureEventInputEnabled.restype = ctypes.c_bool


class LevelView(AppKit.NSView):
    def drawRect_(self, _rect):
        bounds = self.bounds()
        mid = bounds.size.height / 2
        ticks = getattr(self, "ticks", 0)
        phase = getattr(self, "phase", "recording")
        if phase == "recording":
            # Record dot, gently pulsing
            pulse = 0.55 + 0.45 * abs(np.sin(ticks * 0.18))
            AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(
                1.0, 0.27, 0.23, pulse
            ).setFill()
            AppKit.NSBezierPath.bezierPathWithOvalInRect_(((14, mid - 4), (8, 8))).fill()
            # Waveform: flat dotted line at rest, bars rise only on speech
            levels = getattr(self, "levels", [])
            AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.9).setFill()
            for i in range(BAR_COUNT):
                lvl = levels[i] if i < len(levels) else 0.0
                h = 2.5 + lvl * 20
                bar = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                    ((30 + i * 4.6, mid - h / 2), (3, h)), 1.5, 1.5
                )
                bar.fill()
            draw_live_text(self, bounds)
            draw_elapsed(self, bounds)
            return
        draw_phase(phase, ticks, bounds, getattr(self, "message", None))


# Module-level, not LevelView methods: PyObjC maps every method on an NSObject
# subclass to an ObjC selector, and these arities have no valid selector name
def draw_elapsed(view, bounds):
    started = getattr(view, "started", None)
    if started is None:
        return
    secs = int(time.monotonic() - started)
    # Amber past the soft limit: a nudge to wrap up, not a hard stop —
    # accuracy holds, but very long holds are usually accidental
    color = (
        AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.72, 0.30, 0.95)
        if secs >= LONG_RECORDING_SECONDS
        else AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.65)
    )
    label = f"{secs // 60}:{secs % 60:02d}"
    attrs = {
        AppKit.NSFontAttributeName: AppKit.NSFont.monospacedDigitSystemFontOfSize_weight_(
            11, AppKit.NSFontWeightMedium
        ),
        AppKit.NSForegroundColorAttributeName: color,
    }
    text = AppKit.NSAttributedString.alloc().initWithString_attributes_(label, attrs)
    size = text.size()
    text.drawAtPoint_(
        (bounds.size.width - size.width - 12, (bounds.size.height - size.height) / 2)
    )


def draw_live_text(view, bounds):
    """The words so far, between the level meter and the elapsed time.

    Leading words are dropped until the rest fits, so the newest stay in view.
    """
    words = (getattr(view, "live_text", None) or "").split()
    if not words:
        return
    attrs = {
        AppKit.NSFontAttributeName: AppKit.NSFont.systemFontOfSize_(12),
        AppKit.NSForegroundColorAttributeName: AppKit.NSColor.colorWithCalibratedWhite_alpha_(
            1.0, 0.92
        ),
    }
    left = 30 + BAR_COUNT * 4.6 + 10
    room = bounds.size.width - left - 52  # the elapsed time's corner
    while True:
        text = AppKit.NSAttributedString.alloc().initWithString_attributes_(" ".join(words), attrs)
        size = text.size()
        if size.width <= room or len(words) <= 2:
            break
        words = ["…"] + words[2:] if words[0] == "…" else ["…"] + words[1:]
    text.drawAtPoint_((left, (bounds.size.height - size.height) / 2))


def draw_phase(phase, ticks, bounds, message=None):
    # Three dots cycling left-to-right: cheap to draw, reads as "working"
    # without a spinner's implication of a known duration
    r, g, b = ((1.0, 0.72, 0.30) if phase in ("blocked", "wedged", "instructing")
               else (0.40, 0.85, 0.52) if phase == "ready"
               else (0.48, 0.64, 0.97))
    for i in range(3):
        alpha = 0.9 if phase in ("done", "blocked", "wedged", "ready") else 0.25 + 0.65 * (
            0.5 + 0.5 * np.sin(ticks * 0.28 - i * 0.9)
        )
        AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, alpha).setFill()
        AppKit.NSBezierPath.bezierPathWithOvalInRect_(
            ((14 + i * 11, bounds.size.height / 2 - 3), (6, 6))
        ).fill()
    attrs = {
        AppKit.NSFontAttributeName: AppKit.NSFont.systemFontOfSize_(12),
        AppKit.NSForegroundColorAttributeName: AppKit.NSColor.colorWithCalibratedWhite_alpha_(
            1.0, 0.92
        ),
    }
    text = AppKit.NSAttributedString.alloc().initWithString_attributes_(
        message or PHASE_LABELS.get(phase, ""), attrs
    )
    size = text.size()
    text.drawAtPoint_((52, (bounds.size.height - size.height) / 2))


class Overlay(AppKit.NSObject):
    """Floating bottom-center pill with a live mic level animation."""

    def build(self):
        size = OVERLAY_SIZE
        panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            ((0, 0), size),
            AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel,
            AppKit.NSBackingStoreBuffered,
            False,
        )
        panel.setOpaque_(False)
        # The default window shadow is drawn for the square panel frame, not
        # the rounded pill inside it — on a light background it reads as a
        # faint rectangular border around the pill
        panel.setHasShadow_(False)
        panel.setBackgroundColor_(AppKit.NSColor.clearColor())
        panel.setLevel_(AppKit.NSScreenSaverWindowLevel)
        panel.setIgnoresMouseEvents_(True)
        panel.setCollectionBehavior_(
            AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
            | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
        )
        # Frosted-glass HUD background instead of a flat fill
        effect = AppKit.NSVisualEffectView.alloc().initWithFrame_(((0, 0), size))
        effect.setMaterial_(AppKit.NSVisualEffectMaterialHUDWindow)
        effect.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
        effect.setState_(AppKit.NSVisualEffectStateActive)
        effect.setWantsLayer_(True)
        effect.layer().setCornerRadius_(size[1] / 2)
        effect.layer().setMasksToBounds_(True)
        panel.setContentView_(effect)
        view = LevelView.alloc().initWithFrame_(((0, 0), size))
        # Follows the panel when live text widens it
        view.setAutoresizingMask_(AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable)
        effect.addSubview_(view)
        self.panel, self.view, self.timer = panel, view, None
        self.watchdog = None
        self.done_timer = None

    def show(self):
        # A new recording always wins: cancel anything still pending from the
        # last one, or a late hide/watchdog would tear down this recording's
        # display mid-dictation
        self.cancelWatchdog()
        if self.done_timer:
            self.done_timer.invalidate()
            self.done_timer = None
        # Before place(), which sets the pill back to its usual width
        self.view.live_text = None
        self.place()
        self.view.levels = []
        self.view.phase = "recording"
        self.view.started = time.monotonic()
        self.rms_history = collections.deque(maxlen=30)
        self.displayed = 0.0
        self.panel.orderFrontRegardless()
        self.startTimer()

    def place(self):
        """Bottom-centre of the screen being typed on. Also before an
        announcement: on a first launch nothing has positioned the pill yet.

        mainScreen() alone put it on whichever display macOS considered main
        for Kaho, which is not where the user is typing when Kaho is in the
        background. That's the text field's screen, else the pointer's.
        """
        screens = list(AppKit.NSScreen.screens())
        frames = [((f := sc.frame()).origin.x, f.origin.y, f.size.width, f.size.height)
                  for sc in screens]
        rect = focused_rect() if frames else None
        index = screen_for_rect(rect, frames) if rect else None
        if index is None and frames:
            mouse = AppKit.NSEvent.mouseLocation()
            index = screen_containing((mouse.x, mouse.y), frames)
        screen = (screens[index] if index is not None else AppKit.NSScreen.mainScreen()).frame()
        w, h = OVERLAY_SIZE
        x = screen.origin.x + (screen.size.width - w) / 2
        self.panel.setFrame_display_(((x, screen.origin.y + 110), (w, h)), True)

    def startTimer(self):
        if self.timer:
            self.timer.invalidate()
        self.timer = AppKit.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.07, self, "tick:", None, True
        )

    def setPhase_(self, phase):
        """Switch the pill to a post-release phase, reviving it if hidden.

        Called from the worker thread via AppHelper.callAfter, so it must
        tolerate arriving after hide() — a fast dictation can finish before
        the phase change is delivered.
        """
        if phase not in ("blocked", "ready"):
            # Cleared here rather than in hide(): a message that outlived its
            # phase would caption the next recording
            self.view.message = None
        # Words so far belong to the level meter: release, an instruction and
        # every later phase take them down
        self.clearLiveText()
        self.view.phase = phase
        self.view.setNeedsDisplay_(True)
        if not self.panel.isVisible():
            self.panel.orderFrontRegardless()
        if not self.timer:
            self.startTimer()

    def setLiveText_(self, text):
        """Caption a long recording with its last few words.

        Only the caption changes: the level meter keeps drawing from its own
        timer, so a slow stretch never holds it up.
        """
        self.view.live_text = text
        self.setWidth_(LIVE_TEXT_WIDTH)
        self.view.setNeedsDisplay_(True)

    def clearLiveText(self):
        if getattr(self.view, "live_text", None):
            self.view.live_text = None
            self.setWidth_(OVERLAY_SIZE[0])

    def setWidth_(self, width):
        """Widen or narrow the pill about its centre; the views follow."""
        frame = self.panel.frame()
        if frame.size.width == width:
            return
        x = frame.origin.x + (frame.size.width - width) / 2
        self.panel.setFrame_display_(((x, frame.origin.y), (width, OVERLAY_SIZE[1])), True)

    def armWatchdog(self):
        """Hide the pill if the pipeline never reports back.

        A CoreAudio deadlock blocks the audio thread inside PortAudio's
        stop/close, so _finish_recording never runs and nothing else would
        ever take the pill down. A stuck overlay floating over every app is
        worse than losing the progress display.
        """
        self.cancelWatchdog()
        self.watchdog = AppKit.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            PIPELINE_TIMEOUT_SECONDS, self, "watchdogFired:", None, False
        )

    def cancelWatchdog(self):
        wd = getattr(self, "watchdog", None)
        if wd:
            wd.invalidate()
        self.watchdog = None

    def watchdogFired_(self, _timer):
        """Say the pipeline is stuck rather than quietly erasing the evidence.

        Hiding the pill made an unfinished job invisible AND stopped Escape
        from reaching it, because is_working() reads panel visibility. The
        user was left with no indication and no way to cancel. When the
        audio thread is the cause, name that, since Restart Kaho is the only
        cure for a thread blocked inside CoreAudio.
        """
        self.watchdog = None
        if not self.panel.isVisible():
            return
        if audio_wedged():
            log("pipeline stuck on the audio device — restart needed")
            self.showProblem_("Mic stuck — Restart Kaho")
        else:
            log("pipeline timed out — nothing was pasted")
            self.showProblem_("Took too long — nothing pasted")

    def showProblem_(self, message):
        """Say on the pill why a recording produced nothing.

        Lingers like blocked() rather than flashing: a dropped recording used
        to leave no trace on screen at all, which reads as the app being
        broken rather than the mic being turned down.
        """
        self.view.message = message
        self.setPhase_("blocked")
        self.panel.orderFrontRegardless()
        if self.done_timer:
            self.done_timer.invalidate()
        self.done_timer = AppKit.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            3.5, self, "hideTimer:", None, False
        )

    def announce_(self, message):
        """Show a one-off status, such as "Ready to dictate" after the first
        download. Same lifetime as showProblem_, in green rather than amber."""
        if state == "recording":
            return
        self.place()
        self.view.message = message
        self.setPhase_("ready")
        self.panel.orderFrontRegardless()
        if self.done_timer:
            self.done_timer.invalidate()
        self.done_timer = AppKit.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            3.5, self, "hideTimer:", None, False
        )

    def finishStale_(self, _arg=None):
        """Finish, unless a newer recording already owns the pill.

        Completion callbacks are posted from the worker, so a slow job can
        land after the user has started dictating again. Taking the pill
        down then hides the live recording's level meter and leaves them
        with no indication that anything is being captured.
        """
        if state == "recording":
            return
        self.finish()

    def hideStale_(self, _arg=None):
        if state == "recording":
            return
        self.hide()

    def is_working(self):
        """True while a dictation is in flight and could still be cancelled.

        Reads the job flag, not the panel: the watchdog hides the pill, and
        tying this to visibility meant Escape silently stopped working on a
        job that was still running.
        """
        return job_outstanding

    def show_wedged(self):
        """Report a stuck audio device, and stay up until it is dealt with.

        Unlike every other phase this one does not time out: the device stays
        broken until the app is relaunched, so a pill that faded away would
        just let the next dictation fail silently too.
        """
        self.cancelWatchdog()
        if self.done_timer:
            self.done_timer.invalidate()
            self.done_timer = None
        self.panel.orderFrontRegardless()
        self.setPhase_("wedged")

    def finish(self):
        """Flash 'Pasted' briefly, then hide — a silent disappearance makes a
        failed dictation and a successful one look identical."""
        self.setPhase_("done")
        # Retained: an unreferenced NSTimer can be collected before it fires,
        # which left the pill stuck on "Pasted" forever — and a stuck pill
        # also swallowed the next recording's animation.
        if self.done_timer:
            self.done_timer.invalidate()
        self.done_timer = AppKit.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            0.45, self, "hideTimer:", None, False
        )

    def hideTimer_(self, _timer):
        self.done_timer = None
        self.hide()

    def hide(self):
        self.clearLiveText()
        self.cancelWatchdog()
        if self.done_timer:
            self.done_timer.invalidate()
            self.done_timer = None
        if self.timer:
            self.timer.invalidate()
            self.timer = None
        self.panel.orderOut_(None)

    def tick_(self, _timer):
        if getattr(self.view, "phase", "recording") != "recording":
            self.view.ticks = getattr(self.view, "ticks", 0) + 1
            self.view.setNeedsDisplay_(True)
            return
        rms = 0.0
        buf = record_buf
        if buf:
            chunk = buf[-1]
            rms = float(np.sqrt((chunk**2).mean()))
        self.rms_history.append(rms)
        # Noise gate with an absolute margin: the floor is the quietest recent
        # level, and nothing moves until rms clears floor*2 + 0.004. Ambient
        # room noise therefore draws a flat dotted line; only speech animates.
        # (Pure min/max normalization amplified silence-level jitter.)
        floor = sorted(self.rms_history)[max(0, len(self.rms_history) // 5)]
        gate = floor * 2.0 + 0.004
        if rms <= gate:
            target = 0.0
        else:
            ceiling = max(max(self.rms_history), gate + 0.03)
            target = min(1.0, (rms - gate) / (ceiling - gate))
        # Fast attack, slow decay reads as speech rather than jitter
        if target > self.displayed:
            self.displayed = 0.5 * self.displayed + 0.5 * target
        else:
            self.displayed = 0.75 * self.displayed + 0.25 * target
        if self.displayed < 0.04:
            self.displayed = 0.0
        self.view.ticks = getattr(self.view, "ticks", 0) + 1
        self.view.levels = (getattr(self.view, "levels", []) + [self.displayed])[-BAR_COUNT:]
        self.view.setNeedsDisplay_(True)


def build_cloud_section(self, content, base):
    """Settings' Cloud AI rows. A function, not a method: PyObjC turns a
    method's name into a selector, and one with arguments but no colons
    fails at class creation.

    Your own key: which provider transcribes, which rewrites, and
    which of their models — Auto unless the user picks one."""
    divider = AppKit.NSBox.alloc().initWithFrame_(((24, base + CLOUD_HEIGHT - 4), (412, 1)))
    divider.setBoxType_(AppKit.NSBoxSeparator)
    content.addSubview_(divider)
    content.addSubview_(make_label("Cloud AI (your own key)", 24, base + 164, 13, bold=True))
    self.key_button = AppKit.NSButton.alloc().initWithFrame_(((306, base + 158), (130, 26)))
    self.key_button.setTitle_("Change API Key…")
    self.key_button.setBezelStyle_(AppKit.NSBezelStyleRounded)
    self.key_button.setTarget_(self)
    self.key_button.setAction_("changeKey:")
    content.addSubview_(self.key_button)
    self.cloud_popups = {}
    for kind, title, y, backends in (("stt", "Transcribe with", base + 140, STT_BACKENDS),
                                     ("rewrite", "Rewrite with", base + 88, REWRITE_BACKENDS)):
        content.addSubview_(make_label(title, 24, y, 11, dim=True))
        provider = AppKit.NSPopUpButton.alloc().initWithFrame_pullsDown_(
            ((24, y - 28), (200, 26)), False)
        for name, label in backends.items():
            provider.addItemWithTitle_(label)
            provider.lastItem().setRepresentedObject_(name)
        provider.setTarget_(self)
        provider.setAction_("cloudProviderChanged:")
        provider.setTag_(0 if kind == "stt" else 1)
        content.addSubview_(provider)
        model = AppKit.NSPopUpButton.alloc().initWithFrame_pullsDown_(
            ((232, y - 28), (204, 26)), False)
        model.setTarget_(self)
        model.setAction_("cloudModelChanged:")
        model.setTag_(0 if kind == "stt" else 1)
        content.addSubview_(model)
        self.cloud_popups[kind] = (provider, model)
    self.cloud_status = make_label("", 24, base + 10, 11, dim=True)
    self.cloud_status.setFrame_(((24, base + 8), (412, 44)))
    self.cloud_status.cell().setWraps_(True)
    content.addSubview_(self.cloud_status)


class SettingsWindow(AppKit.NSObject):
    """Real window for hotkey and rewrite mode.

    The menu bar item carries the same settings, but it is unreachable when
    macOS hides the status item behind the notch on a crowded menu bar — which
    is the normal case on this machine. A window can always be opened by
    relaunching the app.
    """

    def show(self):
        if not getattr(self, "window", None):
            self.buildWindow()
        self.syncControls()
        AppKit.NSApp.activateIgnoringOtherApps_(True)
        self.window.makeKeyAndOrderFront_(None)
        # So the model pickers list what the key can use today
        threading.Thread(target=refresh_stale_models, daemon=True).start()

    def buildWindow(self):
        mask = (
            AppKit.NSWindowStyleMaskTitled
            | AppKit.NSWindowStyleMaskClosable
            | AppKit.NSWindowStyleMaskMiniaturizable
        )
        window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            ((0, 0), (460, 522 + CLOUD_HEIGHT + ABOUT_HEIGHT)), mask,
            AppKit.NSBackingStoreBuffered, False
        )
        window.setTitle_("Kaho Settings")
        window.setReleasedWhenClosed_(False)
        window.center()
        content = window.contentView()

        content.addSubview_(make_label("Hotkey", 24, 474, 13, bold=True))
        self.hotkey_popup = AppKit.NSPopUpButton.alloc().initWithFrame_pullsDown_(
            ((24, 442), (412, 26)), False
        )
        for name, (_, _, label) in HOTKEYS.items():
            self.hotkey_popup.addItemWithTitle_(label)
            self.hotkey_popup.lastItem().setRepresentedObject_(name)
        self.hotkey_popup.setTarget_(self)
        self.hotkey_popup.setAction_("hotkeyChanged:")
        content.addSubview_(self.hotkey_popup)
        content.addSubview_(
            make_label("Right-side keys only: the left ones are for typing.",
                       24, 420, 11, dim=True)
        )

        content.addSubview_(make_label("Trigger", 24, 386, 13, bold=True))
        self.trigger_popup = AppKit.NSPopUpButton.alloc().initWithFrame_pullsDown_(
            ((24, 354), (412, 26)), False
        )
        for mode, label in TRIGGERS.items():
            self.trigger_popup.addItemWithTitle_(label)
            self.trigger_popup.lastItem().setRepresentedObject_(mode)
        self.trigger_popup.setTarget_(self)
        self.trigger_popup.setAction_("triggerChanged:")
        content.addSubview_(self.trigger_popup)

        content.addSubview_(make_label("Language", 24, 332, 13, bold=True))
        self.language_popup = AppKit.NSPopUpButton.alloc().initWithFrame_pullsDown_(
            ((24, 300), (412, 26)), False
        )
        for code, label in LANGUAGES.items():
            self.language_popup.addItemWithTitle_(label)
            self.language_popup.lastItem().setRepresentedObject_(code)
        self.language_popup.setTarget_(self)
        self.language_popup.setAction_("languageChanged:")
        content.addSubview_(self.language_popup)
        content.addSubview_(
            make_label(
                "Pick yours if detection gets it wrong on short dictations.",
                24, 282, 11, dim=True,
            )
        )

        content.addSubview_(make_label("Rewrite", 24, 254, 13, bold=True))
        self.rewrite_popup = AppKit.NSPopUpButton.alloc().initWithFrame_pullsDown_(
            ((24, 222), (412, 26)), False
        )
        for mode, label in REWRITE_MODES.items():
            self.rewrite_popup.addItemWithTitle_(label)
            self.rewrite_popup.lastItem().setRepresentedObject_(mode)
        self.rewrite_popup.setTarget_(self)
        self.rewrite_popup.setAction_("rewriteChanged:")
        content.addSubview_(self.rewrite_popup)

        self.hint = make_label("", 24, 178, 11, dim=True)
        self.hint.setFrame_(((24, 170), (412, 44)))
        # Hints run two lines for the longer modes
        self.hint.cell().setWraps_(True)
        content.addSubview_(self.hint)

        self.status = make_label("", 24, 126, 11, dim=True)
        self.status.setFrame_(((24, 118), (412, 34)))
        self.status.cell().setWraps_(True)
        content.addSubview_(self.status)

        self.dict_button = AppKit.NSButton.alloc().initWithFrame_(((24, 78), (200, 26)))
        self.dict_button.setTitle_("Edit Dictionary…")
        self.dict_button.setBezelStyle_(AppKit.NSBezelStyleRounded)
        self.dict_button.setTarget_(self)
        self.dict_button.setAction_("openDictionary:")
        content.addSubview_(self.dict_button)
        content.addSubview_(
            make_label(
                "Names and jargon to spell your way.", 232, 82, 11, dim=True
            )
        )

        self.screen_box = AppKit.NSButton.alloc().initWithFrame_(((24, 46), (412, 22)))
        self.screen_box.setButtonType_(AppKit.NSButtonTypeSwitch)
        self.screen_box.setTitle_("Also spell names from the window you're dictating into")
        self.screen_box.setTarget_(self)
        self.screen_box.setAction_("screenWordsChanged:")
        content.addSubview_(self.screen_box)

        self.notice = make_label("", 24, 16, 11, dim=True)
        self.notice.setFrame_(((24, 8), (412, 30)))
        self.notice.cell().setWraps_(True)
        content.addSubview_(self.notice)

        # Everything above is laid out from the bottom edge; lift it to make
        # room for Cloud AI and About underneath rather than renumbering
        # every control
        for view in content.subviews():
            (x, y), size = view.frame()
            view.setFrame_(((x, y + CLOUD_HEIGHT + ABOUT_HEIGHT), size))
        build_cloud_section(self, content, ABOUT_HEIGHT)
        divider = AppKit.NSBox.alloc().initWithFrame_(((24, ABOUT_HEIGHT - 4), (412, 1)))
        divider.setBoxType_(AppKit.NSBoxSeparator)
        content.addSubview_(divider)
        content.addSubview_(make_label("About Kaho", 24, 70, 13, bold=True))
        self.version_label = make_label("", 24, 50, 11, dim=True)
        self.version_label.setFrame_(((24, 50), (196, 18)))
        content.addSubview_(self.version_label)
        buttons = []
        for title, action, x, width in (("Release Notes", "openReleaseNotes:", 226, 114),
                                        ("Website", "openWebsite:", 346, 90)):
            button = AppKit.NSButton.alloc().initWithFrame_(((x, 56), (width, 26)))
            button.setTitle_(title)
            button.setBezelStyle_(AppKit.NSBezelStyleRounded)
            button.setTarget_(self)
            button.setAction_(action)
            content.addSubview_(button)
            buttons.append(button)
        self.notes_button = buttons[0]
        self.updates_box = AppKit.NSButton.alloc().initWithFrame_(((24, 16), (412, 22)))
        self.updates_box.setButtonType_(AppKit.NSButtonTypeSwitch)
        self.updates_box.setTitle_("Check for new versions (asks GitHub once a day)")
        self.updates_box.setTarget_(self)
        self.updates_box.setAction_("checkUpdatesChanged:")
        content.addSubview_(self.updates_box)
        self.window = window

    def syncCloud(self):
        lines = []
        for kind, (provider_popup, model_popup) in self.cloud_popups.items():
            provider = settings["stt_backend" if kind == "stt" else "rewrite_backend"]
            chosen = settings["stt_model" if kind == "stt" else "api_model"]
            for i in range(provider_popup.numberOfItems()):
                if provider_popup.itemAtIndex_(i).representedObject() == provider:
                    provider_popup.selectItemAtIndex_(i)
            model_popup.removeAllItems()
            if provider == "local":
                model_popup.addItemWithTitle_("Built in")
                model_popup.setEnabled_(False)
                continue
            model_popup.setEnabled_(True)
            ranked = settings["cloud_models"].get(f"{kind}:{provider}", {}).get("ids", [])
            best = ranked[0] if ranked else None
            model_popup.addItemWithTitle_(f"Auto ({best})" if best else "Auto — best available")
            model_popup.lastItem().setRepresentedObject_(cloud.AUTO)
            for mid in ranked if chosen in ranked or chosen == cloud.AUTO else [chosen, *ranked]:
                model_popup.addItemWithTitle_(mid)
                model_popup.lastItem().setRepresentedObject_(mid)
            model_popup.selectItemAtIndex_(next(
                (i for i in range(model_popup.numberOfItems())
                 if model_popup.itemAtIndex_(i).representedObject() == chosen), 0))
            using = best if chosen == cloud.AUTO else chosen
            what = "Audio" if kind == "stt" else "Text"
            job = "transcribed" if kind == "stt" else "rewritten"
            label = cloud.PROVIDERS[provider]["label"]
            if not get_api_key(provider):
                lines.append(f"{label}: no key yet — using this Mac until one is added.")
            else:
                lines.append(f"{what} is {job} by {label}" + (f" ({using})." if using else "."))
        in_use = {settings["stt_backend"], settings["rewrite_backend"]} - {"local"}
        self.key_button.setEnabled_(bool(in_use))
        self.cloud_status.setStringValue_(
            " ".join(lines) if lines
            else "Pick a provider to use your own key. Without one, everything runs on this Mac.")

    def changeKey_(self, _sender):
        for provider in dict.fromkeys((settings["stt_backend"], settings["rewrite_backend"])):
            if provider != "local":
                kind = "stt" if settings["stt_backend"] == provider else "rewrite"
                prompt_for_api_key(provider, kind)
        refresh_settings_ui()

    def cloudProviderChanged_(self, sender):
        name = sender.selectedItem().representedObject()
        (apply_stt_backend if sender.tag() == 0 else apply_rewrite_backend)(name)

    def cloudModelChanged_(self, sender):
        apply_model("stt" if sender.tag() == 0 else "rewrite",
                    sender.selectedItem().representedObject())

    def syncControls(self):
        self.syncCloud()
        for i in range(self.hotkey_popup.numberOfItems()):
            if self.hotkey_popup.itemAtIndex_(i).representedObject() == settings["hotkey"]:
                self.hotkey_popup.selectItemAtIndex_(i)
        for i in range(self.trigger_popup.numberOfItems()):
            if self.trigger_popup.itemAtIndex_(i).representedObject() == settings["trigger"]:
                self.trigger_popup.selectItemAtIndex_(i)
        for i in range(self.language_popup.numberOfItems()):
            if self.language_popup.itemAtIndex_(i).representedObject() == settings["language"]:
                self.language_popup.selectItemAtIndex_(i)
        for i in range(self.rewrite_popup.numberOfItems()):
            if self.rewrite_popup.itemAtIndex_(i).representedObject() == settings["rewrite"]:
                self.rewrite_popup.selectItemAtIndex_(i)
        self.screen_box.setState_(
            AppKit.NSControlStateValueOn if settings["screen_words"] else AppKit.NSControlStateValueOff
        )
        self.updates_box.setState_(
            AppKit.NSControlStateValueOn if settings["check_updates"] else AppKit.NSControlStateValueOff
        )
        if latest_release:
            self.version_label.setStringValue_(f"Version {APP_VERSION} · {latest_release[0]} is out")
            self.notes_button.setTitle_(f"Get {latest_release[0]}")
        else:
            self.version_label.setStringValue_(f"Version {APP_VERSION}")
            self.notes_button.setTitle_("Release Notes")
        self.refreshHint()

    def refreshHint(self):
        if status_item_onscreen() is False:
            self.notice.setStringValue_(
                "Your menu bar is full, so macOS hides Kaho's icon behind the "
                "notch — reach Kaho from the Dock instead. Everything runs on "
                "this Mac."
            )
        else:
            self.notice.setStringValue_(privacy_summary())
        mode = settings["rewrite"]
        self.hint.setStringValue_(REWRITE_HINTS.get(mode, ""))
        if mode == "off":
            self.status.setStringValue_("")
        elif rewriter is not None:
            self.status.setStringValue_(f"Rewrite model loaded ({REWRITE_SIZE_LABEL}).")
        else:
            self.status.setStringValue_(
                f"Loading the rewrite model ({REWRITE_SIZE_LABEL} on first use). "
                "Dictations paste unrewritten until it is ready."
            )

    def openDictionary_(self, _sender):
        open_dictionary()

    def openReleaseNotes_(self, _sender):
        # "Get x.y.z" once a newer release is known: install it in place
        if latest_release:
            offer_update()
        else:
            open_url(RELEASE_NOTES_URL)

    def checkUpdatesChanged_(self, sender):
        apply_check_updates(sender.state() == AppKit.NSControlStateValueOn)

    def openWebsite_(self, _sender):
        open_url(WEBSITE_URL)

    def hotkeyChanged_(self, sender):
        apply_hotkey(sender.selectedItem().representedObject())

    def triggerChanged_(self, sender):
        apply_trigger(sender.selectedItem().representedObject())

    def languageChanged_(self, sender):
        apply_language(sender.selectedItem().representedObject())

    def rewriteChanged_(self, sender):
        apply_rewrite(sender.selectedItem().representedObject())

    def screenWordsChanged_(self, sender):
        apply_screen_words(sender.state() == AppKit.NSControlStateValueOn)


# Room at the bottom of Settings for the About section
ABOUT_HEIGHT = 102
# And above it, for Cloud AI
CLOUD_HEIGHT = 196


def privacy_summary():
    """One line on what leaves the Mac, for the foot of Settings."""
    stt, rw = settings["stt_backend"], settings["rewrite_backend"]
    if stt == "local" and rw == "local":
        return "Everything runs on this Mac. Audio never leaves the device."
    parts = []
    if stt != "local":
        parts.append(f"Audio goes to {cloud.PROVIDERS[stt]['label']} to be transcribed.")
    else:
        parts.append("Audio never leaves this Mac.")
    if rw != "local":
        parts.append(f"Text goes to {cloud.PROVIDERS[rw]['label']} to be rewritten.")
    return " ".join(parts)


def open_url(url):
    AppKit.NSWorkspace.sharedWorkspace().openURL_(AppKit.NSURL.URLWithString_(url))


def make_label(text, x, y, size, bold=False, dim=False):
    field = AppKit.NSTextField.alloc().initWithFrame_(((x, y), (412, 18)))
    field.setStringValue_(text)
    field.setBezeled_(False)
    field.setDrawsBackground_(False)
    field.setEditable_(False)
    field.setSelectable_(False)
    font = (
        AppKit.NSFont.boldSystemFontOfSize_(size)
        if bold
        else AppKit.NSFont.systemFontOfSize_(size)
    )
    field.setFont_(font)
    if dim:
        field.setTextColor_(AppKit.NSColor.secondaryLabelColor())
    return field


class HistoryWindow(AppKit.NSObject):
    """Scrollable read-only window with every transcription ever made."""

    def show(self):
        if not getattr(self, "window", None):
            self.buildWindow()
        self.text_view.setString_(self.renderText())
        AppKit.NSApp.activateIgnoringOtherApps_(True)
        self.window.makeKeyAndOrderFront_(None)

    def buildWindow(self):
        mask = (
            AppKit.NSWindowStyleMaskTitled
            | AppKit.NSWindowStyleMaskClosable
            | AppKit.NSWindowStyleMaskResizable
            | AppKit.NSWindowStyleMaskMiniaturizable
        )
        window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            ((0, 0), (480, 560)), mask, AppKit.NSBackingStoreBuffered, False
        )
        window.setTitle_("Kaho History")
        window.setReleasedWhenClosed_(False)
        window.center()
        scroll = AppKit.NSScrollView.alloc().initWithFrame_(window.contentView().bounds())
        scroll.setHasVerticalScroller_(True)
        scroll.setAutoresizingMask_(AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable)
        tv = AppKit.NSTextView.alloc().initWithFrame_(scroll.bounds())
        tv.setEditable_(False)
        # Explicit: read-only must not mean unselectable, or there is no way
        # to get a transcript out of this window
        tv.setSelectable_(True)
        tv.setFont_(AppKit.NSFont.systemFontOfSize_(13))
        tv.setTextContainerInset_((14, 14))
        tv.setAutoresizingMask_(AppKit.NSViewWidthSizable)
        tv.setVerticallyResizable_(True)
        tv.textContainer().setWidthTracksTextView_(True)
        scroll.setDocumentView_(tv)
        window.setContentView_(scroll)
        self.window, self.text_view = window, tv

    def renderText(self):
        entries = read_history_file()
        if not entries:
            return f"No transcriptions yet.\n\nHold {hotkey_label()}, speak, release."
        blocks = []
        for epoch, text in reversed(entries):
            stamp = time.strftime("%b %d, %H:%M", time.localtime(epoch))
            blocks.append(f"{stamp}\n{text}")
        return "\n\n".join(blocks)


# Module-level, not a StatusItem method: PyObjC maps method names to ObjC
# selectors, and a 4-argument method without matching underscores is rejected
# at class creation with BadPrototypeError
def show_dock_icon():
    """Promote the accessory app to a regular one, giving it a Dock icon and
    an app menu — the only reachable UI when the status item is hidden."""
    AppKit.NSApp.setActivationPolicy_(AppKit.NSApplicationActivationPolicyRegular)
    apply_app_icon()
    install_app_menu()


def set_process_name():
    """Make the app menu say "Kaho", not "Python".

    macOS titles the app menu from the running executable's bundle — here
    Homebrew's Python.app — so it must be overridden in that bundle's info
    dictionary before the menu is built.
    """
    try:
        bundle = AppKit.NSBundle.mainBundle()
        info = bundle.localizedInfoDictionary() or bundle.infoDictionary()
        info["CFBundleName"] = "Kaho"
    except Exception as e:  # noqa: BLE001
        log(f"could not set the app menu name: {e!r}")


def apply_app_icon():
    """Set the Dock icon explicitly.

    The process runs out of Homebrew's Python.app, so macOS shows the Python
    rocket rather than Kaho's icon — the .icns in our bundle is never
    consulted for a process whose executable lives elsewhere.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    # Installed: Resources/Kaho.icns beside this file. From the repo
    # (run.sh): assets/Kaho.icns.
    for icns in (
        os.path.join(here, "Kaho.icns"),
        os.path.join(here, "assets", "Kaho.icns"),
    ):
        image = AppKit.NSImage.alloc().initWithContentsOfFile_(icns)
        if image:
            AppKit.NSApp.setApplicationIconImage_(image)
            return
    log("could not load the Dock icon — falling back to the Python icon")


def install_app_menu():
    """Minimal app menu: macOS renders an empty bar for a promoted accessory
    app otherwise, and ⌘Q would not work."""
    set_process_name()
    main_menu = AppKit.NSMenu.alloc().init()
    app_item = AppKit.NSMenuItem.alloc().init()
    main_menu.addItem_(app_item)
    # The submenu's own title is what macOS renders in bold as the app menu
    app_menu = AppKit.NSMenu.alloc().initWithTitle_("Kaho")
    for title, action, key in MENU_ACTIONS:
        if action in APP_MENU_OMITS:
            continue
        if action == "quit:":
            app_menu.addItem_(AppKit.NSMenuItem.separatorItem())
            # NSApp's own selector, so ⌘Q works with no target of ours
            action = "terminate:"
        item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, key)
        if action != "terminate:":
            item.setTarget_(status_item)
        app_menu.addItem_(item)
    app_item.setSubmenu_(app_menu)

    # macOS routes ⌘C/⌘V/⌘X/⌘A through the menu bar, so without an Edit menu
    # they do nothing anywhere in the app — copying out of History needed a
    # right-click, and the dictionary editor could not be pasted into.
    # Targets stay nil on purpose: AppKit then sends each action down the
    # responder chain to whatever view has focus.
    edit_item = AppKit.NSMenuItem.alloc().init()
    main_menu.addItem_(edit_item)
    edit_menu = AppKit.NSMenu.alloc().initWithTitle_("Edit")
    for title, action, key in (
        ("Undo", "undo:", "z"),
        ("Redo", "redo:", "Z"),
        (None, None, None),
        ("Cut", "cut:", "x"),
        ("Copy", "copy:", "c"),
        ("Paste", "paste:", "v"),
        ("Select All", "selectAll:", "a"),
    ):
        if title is None:
            edit_menu.addItem_(AppKit.NSMenuItem.separatorItem())
            continue
        edit_menu.addItem_(
            AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, key)
        )
    edit_item.setSubmenu_(edit_menu)

    AppKit.NSApp.setMainMenu_(main_menu)


# One table for both menus. The status item shows all of it; the app menu drops
# Open Log and quits through NSApp's own terminate: so ⌘Q works without a
# target. Two hand-maintained copies drifted twice, which is why
# tools/check_docs_sync.py reads this list.
MENU_ACTIONS = (
    ("Settings…", "showSettings:", ","),
    ("Edit Dictionary…", "editDictionary:", ""),
    ("History…", "showHistory:", "h"),
    ("Open Log", "openLog:", ""),
    ("Report a Bug…", "reportBug:", ""),
    ("Update Kaho…", "updateKaho:", ""),
    ("Restart Kaho", "restart:", ""),
    ("Quit Kaho", "quit:", "q"),
)
APP_MENU_OMITS = ("openLog:",)


def open_dictionary():
    ensure_dictionary_file()
    subprocess.run(["open", "-t", DICTIONARY_PATH], check=False)


def refresh_settings_ui():
    """Both surfaces show the same settings, so a change on either refreshes
    the other — the menu's checkmarks and the window's popups."""
    rebuild_status_menu()
    if settings_win and getattr(settings_win, "window", None):
        settings_win.syncControls()


def apply_hotkey(name):
    global locked
    # End anything in flight first, exactly as apply_trigger does: after the
    # switch, releasing the old key no longer matches, so the recording
    # would run until the user noticed and pressed the new key twice.
    if state == "recording":
        locked = False
        stop_recording()
    settings["hotkey"] = name
    save_settings()
    log(f"hotkey: {hotkey_label()}")
    refresh_settings_ui()


def apply_trigger(mode):
    global locked
    settings["trigger"] = mode
    save_settings()
    # A mode switch mid-recording would strand the lock in the other mode's
    # meaning, so end any recording in flight first
    if state == "recording":
        locked = False
        stop_recording()
    log(f"trigger: {TRIGGERS[mode]}")
    refresh_settings_ui()


def apply_check_updates(on):
    settings["check_updates"] = bool(on)
    save_settings()
    log(f"update check: {'on' if on else 'off'}")
    if on:
        threading.Thread(target=check_for_update, daemon=True).start()
    else:
        set_latest_release(None)
    refresh_settings_ui()


_https_context = None


def https_context():
    """Certificates for Kaho's own HTTPS requests.

    Releases bundle python.org's Python, which has no CA certificates of its
    own and does not read the macOS keychain, so every urllib HTTPS request in
    the packaged app failed verification. That silently sent a cloud rewrite
    back to the on-device model. certifi's bundle ships inside the app already
    (huggingface_hub depends on it). A source install's Python works without it.
    """
    global _https_context
    if _https_context is None:
        try:
            import certifi
            _https_context = ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            _https_context = ssl.create_default_context()
    return _https_context


def parse_version(text):
    """(2, 4, 1) from "v2.4.1" or "2.4.1", or None for anything else."""
    parts = text.removeprefix("v").split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def newer_release(release, current):
    """(version, page URL) when GitHub's latest release is newer than ours."""
    if not isinstance(release, dict) or release.get("draft") or release.get("prerelease"):
        return None
    tag, url = release.get("tag_name"), release.get("html_url")
    if not isinstance(tag, str) or not isinstance(url, str) or not url.startswith("https://"):
        return None
    latest, ours = parse_version(tag), parse_version(current)
    if latest is None or ours is None or latest <= ours:
        return None
    return tag.removeprefix("v"), url


latest_release = None  # (version, URL) of a newer release, once one is known


def set_latest_release(found):
    global latest_release
    if found == latest_release:
        return
    latest_release = found
    if found:
        log(f"Kaho {found[0]} is available: {found[1]}")
    AppHelper.callAfter(refresh_settings_ui)


def fetch_latest_release():
    request = urllib.request.Request(
        LATEST_RELEASE_API,
        headers={"Accept": "application/vnd.github+json", "User-Agent": f"Kaho/{APP_VERSION}"},
    )
    with urllib.request.urlopen(request, timeout=10, context=https_context()) as response:
        return json.load(response)


def check_for_update():
    if not settings["check_updates"]:
        return
    try:
        release = fetch_latest_release()
    except (OSError, ValueError) as e:
        # Offline is normal for an app that works offline; try again tomorrow
        log(f"update check skipped: {e}")
        return
    set_latest_release(newer_release(release, APP_VERSION))


def update_asset(release, version):
    """(download URL, sha256) of the release's zip, or None.

    The zip, not the DMG: it unpacks with ditto and needs no mounting. The
    digest is GitHub's own, so a download that was cut short or altered on
    the way is caught before anything is installed.
    """
    for asset in release.get("assets") or []:
        if not isinstance(asset, dict) or asset.get("name") != f"Kaho-{version}.zip":
            continue
        url, digest = asset.get("browser_download_url"), asset.get("digest") or ""
        if (isinstance(url, str) and url.startswith("https://github.com/")
                and isinstance(digest, str) and digest.startswith("sha256:")):
            return url, digest.removeprefix("sha256:")
    return None


def download_update(url, sha256, dest, progress=None):
    """Download to `dest` and check its sha256. Raises OSError on any failure."""
    digest = hashlib.sha256()
    request = urllib.request.Request(url, headers={"User-Agent": f"Kaho/{APP_VERSION}"})
    with urllib.request.urlopen(request, timeout=30, context=https_context()) as response, \
            open(dest, "wb") as f:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        while chunk := response.read(1 << 20):
            f.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            if progress and total:
                progress(done * 100 // total)
    if digest.hexdigest() != sha256:
        raise OSError("the download doesn't match GitHub's checksum")


def verify_update(app, version):
    """Refuse anything not signed by Kaho's team, notarized, and the version
    that was offered. Raises OSError naming what failed."""
    def run(*cmd):
        return subprocess.run(cmd, capture_output=True, text=True, check=False)
    if run("codesign", "--verify", "--deep", "--strict", app).returncode != 0:
        raise OSError("the new app's signature doesn't verify")
    if f"TeamIdentifier={UPDATE_TEAM_ID}" not in run("codesign", "-dv", "--verbose=2", app).stderr:
        raise OSError("the new app isn't signed by Kaho's developer")
    if run("spctl", "--assess", "--type", "execute", app).returncode != 0:
        raise OSError("macOS doesn't accept the new app as notarized")
    found = run("defaults", "read", f"{app}/Contents/Info", "CFBundleShortVersionString").stdout.strip()
    if found != version:
        raise OSError(f"the download is version {found or 'unknown'}, not {version}")


def replace_app(current, new):
    """Put `new` where `current` is. The old copy is renamed aside first and
    only trashed once the new one is in place, so a failure leaves a working
    Kaho behind."""
    staged = f"{current}.new"
    aside = os.path.join(os.path.dirname(current), ".Kaho-previous.app")
    for leftover in (staged, aside):
        if os.path.exists(leftover):
            subprocess.run(["rm", "-rf", leftover], check=False)
    if subprocess.run(["ditto", new, staged], capture_output=True, check=False).returncode != 0:
        raise OSError(f"couldn't copy the new version next to {current}")
    os.rename(current, aside)
    try:
        os.rename(staged, current)
    except OSError:
        os.rename(aside, current)
        raise
    try:
        trash(aside)
    except OSError:
        subprocess.run(["rm", "-rf", aside], check=False)


def install_update(release, version):
    """Download, check and install `version`, then restart into it. Runs on
    a background thread; reports progress on the pill."""
    current = bundle_path()
    try:
        asset = update_asset(release, version)
        if asset is None:
            raise OSError("the release has no zip to install from")
        if not os.access(os.path.dirname(current), os.W_OK):
            raise OSError(f"Kaho can't write to {os.path.dirname(current)}")
        subprocess.run(["rm", "-rf", UPDATE_DIR], check=False)
        os.makedirs(UPDATE_DIR, exist_ok=True)
        archive = os.path.join(UPDATE_DIR, f"Kaho-{version}.zip")
        last = [-1]

        def progress(pct):
            if pct // 10 != last[0]:
                last[0] = pct // 10
                AppHelper.callAfter(overlay.announce_, f"Downloading Kaho {version}… {pct}%")
        AppHelper.callAfter(overlay.announce_, f"Downloading Kaho {version}…")
        download_update(*asset, archive, progress)
        AppHelper.callAfter(overlay.announce_, f"Checking Kaho {version}…")
        unpacked = os.path.join(UPDATE_DIR, "unpacked")
        if subprocess.run(["ditto", "-x", "-k", archive, unpacked],
                          capture_output=True, check=False).returncode != 0:
            raise OSError("couldn't unpack the download")
        new = os.path.join(unpacked, "Kaho.app")
        verify_update(new, version)
        # Never swap the app out from under a dictation
        for _ in range(120):
            if state != "recording" and not job_outstanding:
                break
            time.sleep(0.5)
        replace_app(current, new)
        subprocess.run(["rm", "-rf", UPDATE_DIR], check=False)
    except OSError as e:
        log(f"update to {version} failed: {e}")
        AppHelper.callAfter(update_failed, version, str(e))
        return
    log(f"installed Kaho {version}")
    AppHelper.callAfter(relaunch, current, f"to finish updating to {version}")


def update_failed(version, reason):
    overlay.hide()
    if run_alert(f"Couldn't update to Kaho {version}",
                 f"{reason[:1].upper()}{reason[1:]}. Your current version is untouched.\n\n"
                 "You can download it from the release page instead.",
                 ["Open Release Page", "Close"]) == 0:
        open_url(f"https://github.com/utsavanand/kaho/releases/tag/v{version}")


def offer_update():
    """Update Kaho…: check now, then offer to install in place."""
    if not getattr(sys, "frozen", False):
        # A source install updates with git; replacing its bundle would
        # throw away the checkout's own build
        run_alert("Update Kaho", "This copy runs from source. Update it with git pull "
                  "and ./install.sh.", ["OK"])
        return
    try:
        release = fetch_latest_release()
    except (OSError, ValueError) as e:
        log(f"update check failed: {e}")
        run_alert("Couldn't check for updates",
                  "GitHub didn't answer. Check your connection and try again.", ["OK"])
        return
    found = newer_release(release, APP_VERSION)
    set_latest_release(found)
    if not found:
        run_alert("Kaho is up to date", f"You have Kaho {APP_VERSION}, the latest version.", ["OK"])
        return
    version, page = found
    notes = (release.get("body") or "").strip()
    notes = notes if len(notes) <= 600 else notes[:600].rsplit("\n", 1)[0] + "\n…"
    choice = run_alert(f"Kaho {version} is available",
                       f"You have {APP_VERSION}.\n\n{notes}".rstrip(),
                       ["Update and Restart", "Later", "Release Notes"])
    if choice == 0:
        threading.Thread(target=install_update, args=(release, version),
                         name="Kaho update", daemon=True).start()
    elif choice == 2:
        open_url(page)


def bug_diagnostics():
    """What's useful for a bug, and nothing the user said: no transcripts,
    no dictionary, no keys."""
    return (
        f"Kaho {APP_VERSION} · macOS {platform.mac_ver()[0]} · "
        f"Python {platform.python_version()}\n"
        f"mic: {input_name} · state: {state}\n"
        f"hotkey: {hotkey_label()} · trigger: {settings['trigger']} · "
        f"rewrite: {settings['rewrite']} · language: {settings['language']}\n"
        f"transcribe with: {settings['stt_backend']} ({settings['stt_model']}) · "
        f"rewrite with: {settings['rewrite_backend']} ({settings['api_model']})\n"
        f"speech model: {MODEL_REPO}@{MODEL_REVISION[:8]}\n"
        f"rewrite model: {REWRITE_REPO}@{REWRITE_REVISION[:8]} "
        f"(loaded: {rewriter is not None})"
    )


def log_tail(lines=REPORT_LOG_LINES):
    try:
        with open(LOG_PATH, errors="replace") as f:
            return "".join(collections.deque(f, maxlen=lines))
    except OSError:
        return ""


def send_bug_report(description, email, attach_log):
    """Post the report. Returns (True, issue number) or (False, reason)."""
    payload = json.dumps({
        "version": APP_VERSION, "description": description, "email": email,
        "diagnostics": bug_diagnostics(), "log": log_tail() if attach_log else "",
    }).encode()
    reason = "Kaho couldn't reach the report service"
    for url in REPORT_URLS:
        request = urllib.request.Request(
            url, data=payload, method="POST",
            headers={"content-type": "application/json", "User-Agent": f"Kaho/{APP_VERSION}"})
        try:
            with urllib.request.urlopen(request, timeout=15, context=https_context()) as r:
                return True, json.load(r).get("id")
        except urllib.error.HTTPError as e:
            # The service answered: the next address would say the same
            try:
                reason = json.load(e).get("error") or reason
            except (ValueError, AttributeError):
                reason = f"The report service answered HTTP {e.code}"
            return False, reason
        except (OSError, ValueError) as e:
            log(f"bug report to {urllib.parse.urlsplit(url).netloc} failed: {type(e).__name__}")
    return False, reason


def report_bug():
    """Report a Bug…: a short form, sent straight to the developer."""
    description, email, attach, problem = "", "", False, ""
    while True:
        alert = AppKit.NSAlert.alloc().init()
        alert.setMessageText_("Report a Bug")
        alert.setInformativeText_(
            (f"{problem}\n\n" if problem else "")
            + "Goes straight to Kaho's developer, with your Kaho version and "
            "settings. Your dictations are only included if you attach the log."
        )
        view = AppKit.NSView.alloc().initWithFrame_(((0, 0), (380, 196)))
        prompt = make_label("What happened, and what did you expect?", 0, 176, 12)
        prompt.setFrame_(((0, 176), (380, 18)))
        view.addSubview_(prompt)
        scroll = AppKit.NSScrollView.alloc().initWithFrame_(((0, 62), (380, 108)))
        scroll.setHasVerticalScroller_(True)
        scroll.setBorderType_(AppKit.NSBezelBorder)
        text = AppKit.NSTextView.alloc().initWithFrame_(((0, 0), (376, 108)))
        text.setRichText_(False)
        text.setFont_(AppKit.NSFont.systemFontOfSize_(13))
        text.setString_(description)
        scroll.setDocumentView_(text)
        view.addSubview_(scroll)
        email_field = AppKit.NSTextField.alloc().initWithFrame_(((0, 30), (380, 24)))
        email_field.setPlaceholderString_("Your email, if you'd like a reply (optional)")
        email_field.setStringValue_(email)
        view.addSubview_(email_field)
        log_box = AppKit.NSButton.alloc().initWithFrame_(((0, 0), (380, 22)))
        log_box.setButtonType_(AppKit.NSButtonTypeSwitch)
        log_box.setTitle_("Attach the recent log (includes your last few dictations)")
        log_box.setState_(AppKit.NSControlStateValueOn if attach else AppKit.NSControlStateValueOff)
        view.addSubview_(log_box)
        alert.setAccessoryView_(view)
        alert.addButtonWithTitle_("Send")
        alert.addButtonWithTitle_("Cancel")
        alert.window().setCollectionBehavior_(
            AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
            | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
        )
        alert.window().setInitialFirstResponder_(text)
        AppKit.NSApp.activateIgnoringOtherApps_(True)
        if alert.runModal() != AppKit.NSAlertFirstButtonReturn:
            return
        description = text.string().strip()
        email = email_field.stringValue().strip()
        attach = log_box.state() == AppKit.NSControlStateValueOn
        if len(description) < 3:
            problem = "Say what went wrong first."
            continue
        ok, result = send_bug_report(description, email, attach)
        if ok:
            log(f"bug report sent (#{result})")
            run_alert("Thanks — your report was sent",
                      "It went straight to Kaho's developer."
                      + (" You'll hear back by email." if email else ""), ["OK"])
            return
        log(f"bug report not sent: {result}")
        choice = run_alert("Couldn't send the report", f"{result}.",
                           ["Try Again", "Send by Email Instead", "Cancel"])
        if choice == 1:
            email_bug_report(description, attach)
            return
        if choice != 0:
            return
        problem = ""


def email_bug_report(description, attach_log):
    """The old way, kept as the fallback: a Mail draft with the log attached."""
    body = (f"{description}\n\n--- diagnostics ---\n{bug_diagnostics()}\n")
    service = AppKit.NSSharingService.sharingServiceNamed_(
        AppKit.NSSharingServiceNameComposeEmail
    )
    if service:
        service.setRecipients_([BUG_REPORT_EMAIL])
        service.setSubject_(f"Kaho bug report ({APP_VERSION})")
        items = [body]
        if attach_log and os.path.exists(LOG_PATH):
            items.append(AppKit.NSURL.fileURLWithPath_(LOG_PATH))
        service.performWithItems_(items)
        return
    # No Mail.app account: a mailto: draft in the default mail handler, which
    # can't carry an attachment
    url = (
        f"mailto:{BUG_REPORT_EMAIL}"
        f"?subject={urllib.parse.quote(f'Kaho bug report ({APP_VERSION})')}"
        f"&body={urllib.parse.quote(body)}"
    )
    AppKit.NSWorkspace.sharedWorkspace().openURL_(AppKit.NSURL.URLWithString_(url))


def update_loop():
    while True:
        check_for_update()
        # Same daily beat: Auto picks up a model the provider shipped since
        try:
            refresh_stale_models()
        except Exception as e:  # noqa: BLE001
            log(f"model list refresh failed: {e!r}")
        time.sleep(UPDATE_INTERVAL_SECONDS)


def apply_screen_words(on):
    settings["screen_words"] = bool(on)
    save_settings()
    log(f"words on screen: {'on' if on else 'off'}")
    refresh_settings_ui()


def apply_rewrite_backend(name):
    """Switch the rewrite model, asking for a key the first time."""
    _apply_backend("rewrite", name)


def apply_stt_backend(name):
    """Switch transcription, asking for a key the first time."""
    _apply_backend("stt", name)


def _apply_backend(kind, name):
    field, model_field = (("stt_backend", "stt_model") if kind == "stt"
                          else ("rewrite_backend", "api_model"))
    if settings[field] != name:
        # Another provider's model ids mean nothing to this one
        settings[model_field] = cloud.AUTO
    settings[field] = name
    save_settings()
    labels = STT_BACKENDS if kind == "stt" else REWRITE_BACKENDS
    log(f"{'transcription' if kind == 'stt' else 'rewrite model'}: {labels[name]}")
    if name != "local":
        if not get_api_key(name) or (name == "custom" and not settings["api_url"]):
            prompt_for_api_key(name, kind)
        else:
            threading.Thread(target=refresh_stale_models, daemon=True).start()
    refresh_settings_ui()


def apply_model(kind, model):
    settings["stt_model" if kind == "stt" else "api_model"] = model
    save_settings()
    log(f"{'transcription' if kind == 'stt' else 'rewrite'} model: {model}")
    refresh_settings_ui()


def privacy_note(provider):
    """What leaves the Mac with this provider, for the key prompt."""
    sends = []
    if settings["stt_backend"] == provider:
        sends.append("your audio, to be transcribed")
    if settings["rewrite_backend"] == provider:
        sends.append("your dictated text, to be rewritten")
    what = " and ".join(sends) or "your dictations"
    return f"Kaho sends {what} to {cloud.PROVIDERS[provider]['label']}."


def prompt_for_api_key(backend, kind="rewrite"):
    """Ask for the key in a secure field, check it, then keep it.

    NSSecureTextField rather than a text file: the whole reason the key lives
    in the Keychain is that a plaintext copy in Application Support is a
    credential anything can read. The key is tried against the provider
    before it is saved, so a typo shows up here, not as every dictation
    quietly falling back to the on-device model.
    """
    label = cloud.PROVIDERS[backend]["label"]
    problem = ""
    while True:
        alert = AppKit.NSAlert.alloc().init()
        alert.setMessageText_(f"{label} API key")
        alert.setInformativeText_(
            (f"{problem}\n\n" if problem else "")
            + "Stored in your Keychain, never in Kaho's settings file. "
            + privacy_note(backend)
            + " If it can't be reached, Kaho uses the on-device model.\n\n"
            "Leave empty to keep everything on this Mac."
        )
        accessory = AppKit.NSView.alloc().initWithFrame_(((0, 0), (300, 56 if backend == "custom" else 24)))
        field = AppKit.NSSecureTextField.alloc().initWithFrame_(((0, 0), (300, 24)))
        field.setPlaceholderString_("API key")
        accessory.addSubview_(field)
        url_field = None
        if backend == "custom":
            url_field = AppKit.NSTextField.alloc().initWithFrame_(((0, 32), (300, 24)))
            url_field.setPlaceholderString_("Base URL, e.g. https://api.groq.com/openai/v1")
            url_field.setStringValue_(cloud.base_url("custom", settings["api_url"]))
            accessory.addSubview_(url_field)
        alert.setAccessoryView_(accessory)
        alert.addButtonWithTitle_("Verify and Save")
        alert.addButtonWithTitle_("Cancel")
        if cloud.PROVIDERS[backend]["keys"]:
            alert.addButtonWithTitle_("Get a Key…")
        # Same as ask(): without this the alert can open on another Space and
        # the user never sees it. Safe to run modally here because this is
        # reached from a settings click while idle — runModal starves
        # NSTimers, which is why nothing on the recording path may show one.
        alert.window().setCollectionBehavior_(
            AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
            | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
        )
        alert.window().setInitialFirstResponder_(field)
        AppKit.NSApp.activateIgnoringOtherApps_(True)
        response = alert.runModal()
        if response == AppKit.NSAlertThirdButtonReturn:
            open_url(cloud.PROVIDERS[backend]["keys"])
            continue
        if response != AppKit.NSAlertFirstButtonReturn:
            break
        key = field.stringValue().strip()
        if url_field is not None:
            settings["api_url"] = url_field.stringValue().strip()
        if not key:
            break
        try:
            ids = cloud.verify_key(backend, key, settings["api_url"], https_context())
        except cloud.CloudError as e:
            # The reason only: never the key, never the response body
            problem = f"That key didn't work ({e}). Check it and try again."
            log(f"{backend}: key check failed ({e})")
            continue
        set_api_key(backend, key)
        log(f"{backend}: API key verified and saved to the Keychain")
        refresh_models(backend, key, ids)
        return True
    # No key: a cloud backend without one silently falls back on every
    # dictation, which reads as the setting not working
    for field_name in ("rewrite_backend", "stt_backend"):
        if settings[field_name] == backend and not get_api_key(backend):
            settings[field_name] = "local"
    save_settings()
    log("no key given — staying on the on-device model")
    return False


def apply_language(code):
    settings["language"] = code
    settings["language_chosen"] = True
    save_settings()
    log(f"language: {LANGUAGES[code]}")
    refresh_settings_ui()


def apply_rewrite(mode):
    settings["rewrite"] = mode
    save_settings()
    if mode != "off":
        ensure_rewriter()
    refresh_settings_ui()


def rebuild_status_menu():
    """Refresh the menu's checkmarks after a settings window change."""
    if status_item:
        status_item.rebuildMenu()


def build_submenu(target, title, entries, selected, action):
    parent = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, None, "")
    sub = AppKit.NSMenu.alloc().init()
    for label, value in entries:
        entry = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(label, action, "")
        entry.setTarget_(target)
        entry.setRepresentedObject_(value)
        entry.setState_(
            AppKit.NSControlStateValueOn if value == selected else AppKit.NSControlStateValueOff
        )
        sub.addItem_(entry)
    parent.setSubmenu_(sub)
    return parent


def status_title():
    """Menu bar glyph. A missing permission outranks everything but a live
    recording, and a first-run download shows its progress instead of "…"."""
    if needs_accessibility and state != "recording":
        return "⚠️"
    if state == "loading" and download_progress:
        return f"↓{download_percent(*download_progress)}%"
    return TITLES[state]


def status_line():
    """The menu's first line while Kaho can't dictate yet; None once it can."""
    if state == "loading":
        if download_progress:
            return format_download(*download_progress)
        return "Loading the speech model…"
    if state == "error":
        return "Kaho couldn't start — see Open Log"
    return None


def permission_menu_title():
    if permission_win and getattr(permission_win, "mode", "waiting") == "stale":
        return "Kaho still can't paste — see how to fix it…"
    return "Allow Accessibility to start dictating…"


class StatusItem(AppKit.NSObject):
    def refresh_(self, _timer):
        button = self.item.button()
        title = status_title()
        if button.title() != title:
            button.setTitle_(title)
        key = (history_version, status_line(), needs_accessibility)
        if self.menu_key != key:
            self.menu_key = key
            self.rebuildMenu()
        self.ticks += 1
        # `is not True` rather than `is False`: status_item_onscreen() returns
        # None when CGWindowListCopyWindowInfo tells us nothing, which happens
        # without Screen Recording permission. Treating unknown as "visible"
        # left users with a hidden status item AND no Dock icon — no way into
        # the app at all. An unnecessary Dock icon is the harmless failure.
        if self.ticks == 10 and status_item_onscreen() is not True:
            log("menu bar icon is hidden behind the notch — showing a Dock icon instead")
            # A hidden status item leaves no way in, so fall back to a Dock
            # icon: that gives a clickable target and a real app menu. An
            # accessory app has neither by default.
            #
            # Deliberately NOT an alert. runModal() spins a nested run loop
            # that starves every NSTimer in the process, so an unnoticed alert
            # froze the recording overlay mid-dictation — and it fired on
            # every launch, since a full menu bar is a permanent condition.
            show_dock_icon()

    def rebuildMenu(self):
        menu = AppKit.NSMenu.alloc().init()
        # What's in the way of dictating comes first, where it can't be missed
        if needs_accessibility:
            fix = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                permission_menu_title(), "allowAccessibility:", ""
            )
            fix.setTarget_(self)
            menu.addItem_(fix)
            menu.addItem_(AppKit.NSMenuItem.separatorItem())
        if latest_release:
            update = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                f"Kaho {latest_release[0]} is available…", "openUpdate:", ""
            )
            update.setTarget_(self)
            menu.addItem_(update)
            menu.addItem_(AppKit.NSMenuItem.separatorItem())
        line = status_line()
        if line:
            note = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(line, None, "")
            note.setEnabled_(False)
            menu.addItem_(note)
            menu.addItem_(AppKit.NSMenuItem.separatorItem())
        if history:
            for stamp, text in history:
                label = text if len(text) <= 60 else text[:57] + "…"
                entry = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    f"{stamp}  {label}", "copyTranscript:", ""
                )
                entry.setTarget_(self)
                entry.setRepresentedObject_(text)
                entry.setToolTip_("Click to copy")
                menu.addItem_(entry)
        else:
            placeholder = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                "No transcriptions yet", None, ""
            )
            placeholder.setEnabled_(False)
            menu.addItem_(placeholder)
        menu.addItem_(AppKit.NSMenuItem.separatorItem())
        menu.addItem_(
            build_submenu(
                self,
                "Hotkey",
                [(label, name) for name, (_, _, label) in HOTKEYS.items()],
                settings["hotkey"],
                "setHotkey:",
            )
        )
        menu.addItem_(
            build_submenu(
                self, "Transcribe with",
                [(l, b) for b, l in STT_BACKENDS.items()],
                settings["stt_backend"], "setSttBackend:",
            )
        )
        menu.addItem_(
            build_submenu(
                self, "Rewrite model",
                [(l, b) for b, l in REWRITE_BACKENDS.items()],
                settings["rewrite_backend"], "setRewriteBackend:",
            )
        )
        menu.addItem_(
            build_submenu(
                self, "Trigger", [(l, m) for m, l in TRIGGERS.items()],
                settings["trigger"], "setTrigger:",
            )
        )
        menu.addItem_(
            build_submenu(
                self, "Language", [(l, c) for c, l in LANGUAGES.items()],
                settings["language"], "setLanguage:",
            )
        )
        menu.addItem_(
            build_submenu(
                self, "Rewrite", [(l, m) for m, l in REWRITE_MODES.items()],
                settings["rewrite"], "setRewrite:",
            )
        )
        screen = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            "Use Words on Screen", "toggleScreenWords:", ""
        )
        screen.setTarget_(self)
        screen.setState_(
            AppKit.NSControlStateValueOn if settings["screen_words"] else AppKit.NSControlStateValueOff
        )
        screen.setToolTip_("Spell names in the window you're dictating into. Read in memory, never kept.")
        menu.addItem_(screen)
        for title, action, key in MENU_ACTIONS:
            entry = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, key)
            entry.setTarget_(self)
            menu.addItem_(entry)
        self.item.setMenu_(menu)

    def setHotkey_(self, sender):
        apply_hotkey(sender.representedObject())

    def setRewriteBackend_(self, sender):
        apply_rewrite_backend(sender.representedObject())

    def setSttBackend_(self, sender):
        apply_stt_backend(sender.representedObject())

    def setTrigger_(self, sender):
        apply_trigger(sender.representedObject())

    def setLanguage_(self, sender):
        apply_language(sender.representedObject())

    def setRewrite_(self, sender):
        apply_rewrite(sender.representedObject())

    def toggleScreenWords_(self, _sender):
        apply_screen_words(not settings["screen_words"])

    def copyTranscript_(self, sender):
        set_clipboard(sender.representedObject())

    def showSettings_(self, _sender):
        settings_win.show()

    def showHistory_(self, _sender):
        history_win.show()

    def openLog_(self, _sender):
        subprocess.run(["open", LOG_PATH], check=False)

    def editDictionary_(self, _sender):
        open_dictionary()

    def reportBug_(self, _sender):
        report_bug()

    def updateKaho_(self, _sender):
        offer_update()

    def openUpdate_(self, _sender):
        offer_update()

    def allowAccessibility_(self, _sender):
        open_privacy_settings()
        permission_win.show()

    def restart_(self, _sender):
        relaunch(reason="from the menu")

    def quit_(self, _sender):
        AppKit.NSApp.terminate_(None)


class AppDelegate(AppKit.NSObject):
    # Launching Kaho again while it runs (Launchpad, Finder, `open`) lands
    # here — show the history window, since the menu bar icon can be hidden
    # behind the notch on a crowded menu bar
    def applicationShouldHandleReopen_hasVisibleWindows_(self, _app, _has_windows):
        show_yourself()
        return False

    # Another launch found this copy holding the instance lock and quit
    def otherLaunch_(self, _note):
        log("another launch asked this copy to show itself")
        show_yourself()


def install_status_item():
    delegate = StatusItem.alloc().init()
    item = AppKit.NSStatusBar.systemStatusBar().statusItemWithLength_(
        AppKit.NSVariableStatusItemLength
    )
    item.button().setTitle_(TITLES[state])
    delegate.item = item
    delegate.menu_key = None  # forces the first rebuildMenu from refresh_
    delegate.ticks = 0
    timer = AppKit.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        0.3, delegate, "refresh:", None, True
    )
    log(f"status item installed (visible: {not item.button().isHidden()})")
    return delegate, item, timer


def migrate_sotto_support_dir():
    """Carry settings, history and the dictionary across the 2.0 rename.

    The app was named Sotto through 1.7.x. install.sh does the same before it
    builds the venv; this covers the DMG, where the app is the first thing to
    run under the new name. Declines when the new directory already exists —
    the user's current data always wins over an old leftover.
    """
    old_support = os.path.expanduser("~/Library/Application Support/Sotto")
    if not os.path.isdir(old_support) or os.path.exists(SUPPORT_DIR):
        return False
    try:
        os.rename(old_support, SUPPORT_DIR)
    except OSError as e:
        log(f"could not migrate old Sotto data: {e}")
        return False
    # A source-install venv in there refers to the old path throughout
    subprocess.run(["rm", "-rf", os.path.join(SUPPORT_DIR, "venv")], check=False)
    log("migrated settings and history from the Sotto era")
    return True


def main():
    global overlay, history_win, settings_win, status_item, permission_win, instance_lock
    migrate_sotto_support_dir()
    os.makedirs(SUPPORT_DIR, exist_ok=True)
    instance_lock = acquire_instance_lock(
        INSTANCE_LOCK_PATH, wait=LOCK_HANDOVER_SECONDS if relaunch_pending() else 0
    )
    if instance_lock is None:
        AppKit.NSDistributedNotificationCenter.defaultCenter().postNotificationName_object_userInfo_deliverImmediately_(
            SHOW_NOTIFICATION, None, None, True
        )
        log("Kaho is already running — asked it to show itself, and quitting this copy")
        return
    try:
        os.remove(RELAUNCH_MARKER_PATH)
    except OSError:
        pass
    log(f"Kaho {APP_VERSION} pid={os.getpid()} — isolated microphone capture enabled")
    ensure_dictionary_file()
    # Migrate transcript files created by older versions to private mode;
    # _private_opener only covers newly created files
    for path in (LOG_PATH, HISTORY_PATH):
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    # Before sharedApplication(): AppKit reads the bundle name once while
    # building its menus, so a later override can arrive too late
    set_process_name()
    app = AppKit.NSApplication.sharedApplication()
    # Accessory: menu-bar only. Without this the process inherits Python.app's
    # bundle identity and takes over the app menu as "Python".
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    delegate = AppDelegate.alloc().init()
    app.setDelegate_(delegate)
    AppKit.NSDistributedNotificationCenter.defaultCenter().addObserver_selector_name_object_(
        delegate, "otherLaunch:", SHOW_NOTIFICATION, None
    )
    # Before any permission is asked for: a grant made for a copy running
    # from the download doesn't follow it into Applications
    if check_install_location():
        return
    load_settings()
    load_history()
    refs = install_status_item()  # tuple keeps the AppKit objects alive
    status_item = refs[0]
    overlay = Overlay.alloc().init()
    overlay.build()
    history_win = HistoryWindow.alloc().init()
    settings_win = SettingsWindow.alloc().init()
    permission_win = PermissionWindow.alloc().init()
    threading.Thread(target=audio_control, daemon=True).start()
    install_hotkey_monitors()
    # The download starts before the permission prompt, not after it: the
    # old modal alert held the 2.3 GB download until it was dismissed
    threading.Thread(target=backend, daemon=True).start()
    watch_accessibility()
    AppHelper.runEventLoop()


if __name__ == "__main__":
    # A frozen bundle re-executes its own binary to create worker processes.
    # Without this the child re-runs main() instead, so the app launched twice
    # — two menu bar items, two model loads. Harmless when not frozen.
    multiprocessing.freeze_support()
    main()
