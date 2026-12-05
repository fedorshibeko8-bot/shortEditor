"""Offline demo harness: run the whole pipeline locally without Telegram/Twitch.

Every stub in this package replaces exactly one external dependency and is used
only by `scripts/demo_run.py` — production code paths stay untouched.
"""

from shorteditor.demo.console import ConsoleReviewer
from shorteditor.demo.runner import DemoOptions, run_demo
from shorteditor.demo.scripted_asr import DEFAULT_DEMO_TEXT, ScriptedProvider, build_words
from shorteditor.demo.source import make_sample_clip, sanitize_clip_id, stage_clip

__all__ = [
    "DEFAULT_DEMO_TEXT",
    "ConsoleReviewer",
    "DemoOptions",
    "ScriptedProvider",
    "build_words",
    "make_sample_clip",
    "run_demo",
    "sanitize_clip_id",
    "stage_clip",
]
