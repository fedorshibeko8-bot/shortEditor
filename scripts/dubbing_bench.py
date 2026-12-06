"""S6-07 benchmark: EN→RU clip end to end, per-stage timing and peak RSS.

The translator and TTS are stubs — real ones need models, network and API keys.
The point is the *pipeline* budget from SPEC §1.2 (≤ 15 min per clip) and the
memory ceiling (+1 GB), measured on the machine that will run the bot.

    .venv312/Scripts/python.exe scripts/dubbing_bench.py --seconds 30
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shorteditor.core.config import AppConfig
from shorteditor.core.statuses import ClipStatus
from shorteditor.demo.source import make_sample_clip
from shorteditor.pipeline.download import SOURCE_FILENAME, run_command
from shorteditor.pipeline.dubbing import DUBBING_META_FILENAME, DubStep
from shorteditor.pipeline.render import (
    ASS_FILENAME,
    META_FILENAME,
    FfmpegRenderer,
    RenderStep,
)
from shorteditor.pipeline.transcribe import Word, words_to_json
from shorteditor.pipeline.translation import TranscriptSegment, TranslatedSegment
from shorteditor.pipeline.tts import SynthesizedAudio
from shorteditor.pipeline.validation import RenderValidator
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository


def peak_rss_mb() -> float | None:
    """Peak resident set of this process, or None when unavailable."""
    try:
        import psutil  # type: ignore[import-not-found]

        return psutil.Process().memory_info().rss / (1024 * 1024)
    except ImportError:
        pass
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = Counters()
            counters.cb = ctypes.sizeof(Counters)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(Counters),
                wintypes.DWORD,
            ]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            if psapi.GetProcessMemoryInfo(
                kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
            ):
                return counters.PeakWorkingSetSize / (1024 * 1024)
        except Exception:  # noqa: BLE001 - metrics must never break the run
            return None
    try:
        import resource

        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # Linux reports kilobytes, macOS bytes.
        return value / 1024 if sys.platform != "darwin" else value / (1024 * 1024)
    except Exception:  # noqa: BLE001 - Windows has no resource module
        return None


class StubTranslator:
    async def translate(
        self, segments: list[TranscriptSegment], **_: object
    ) -> list[TranslatedSegment]:
        return [
            TranslatedSegment(item.start, item.end, f"перевод фразы {index}", item.text)
            for index, item in enumerate(segments, start=1)
        ]


class FfmpegTts:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.calls = 0

    def detect_gender(self, channel_login: str, audio_paths: list[Path]) -> object:
        from types import SimpleNamespace

        return SimpleNamespace(gender="male", f0_hz=112.0, uncertain=False)

    async def synthesize(self, text: str, **_: object) -> tuple[SynthesizedAudio, str, str]:
        self.calls += 1
        duration = max(0.35, 0.06 * len(text))
        path = self.root / f"tts_{self.calls:03d}.wav"
        path.parent.mkdir(parents=True, exist_ok=True)
        result = await run_command(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=190:duration={duration:.3f}",
                "-ar",
                "48000",
                "-ac",
                "1",
                str(path),
            ],
            60,
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr[-300:])
        return SynthesizedAudio(path, duration), "stub-tts", "filipp"


class Sink:
    async def send_for_review(self, clip_id: str, video: Path, *, version: int, dubbing=None) -> None:
        return None


def transcript_for(seconds: float) -> list[Word]:
    """One short sentence every ~3 s, so the clip has real speech structure.

    Only whole phrases are emitted: a trailing half-phrase would leave a
    0.2 s slot for a full sentence and fake a drift warning.
    """
    words: list[Word] = []
    phrase = ["this", "game", "is", "insane", "look", "at", "that", "play"]
    cursor = 0.3
    while True:
        last_start = cursor + (len(phrase) - 1) * 0.22
        if last_start + 0.2 > seconds:
            return words
        for index, token in enumerate(phrase):
            start = cursor + index * 0.22
            words.append(Word(round(start, 2), round(start + 0.2, 2), token, pause_before=index == 0))
        cursor += 3.0


async def run(seconds: float) -> dict[str, object]:
    root = Path(tempfile.mkdtemp(prefix="dubbing-bench-"))
    base = AppConfig()
    config = base.model_copy(
        update={
            "download": base.download.model_copy(update={"directory": str(root / "downloads")}),
            "audio": base.audio.model_copy(update={"directory": str(root / "audio")}),
            "render": base.render.model_copy(update={"directory": str(root / "rendered")}),
        }
    )
    clip_id = "bench-en"
    database_path = root / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip(clip_id, title="Bench", language="en", duration_sec=seconds)
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
        ClipStatus.DUBBING,
    ):
        await repository.transition(clip_id, target)
    await repository.save_transcript(clip_id, words_to_json(transcript_for(seconds)))

    sample = await make_sample_clip(root / "sample.mp4", seconds=seconds)
    staged = Path(config.download.directory) / clip_id / SOURCE_FILENAME
    staged.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(sample, staged)
    audio_dir = Path(config.audio.directory) / clip_id
    audio_dir.mkdir(parents=True, exist_ok=True)
    await run_command(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-i",
            str(staged),
            "-ac",
            "1",
            "-ar",
            "16000",
            str(audio_dir / "audio.wav"),
        ],
        120,
    )

    cache_root = root / "dubbing"
    started = time.monotonic()
    await DubStep(
        repository,
        StubTranslator(),  # type: ignore[arg-type]
        lambda item: FfmpegTts(cache_root / item / "tts"),
        config.dubbing,
        cache_root=cache_root,
        downloads_directory=config.download.directory,
        audio_directory=config.audio.directory,
    )(clip_id)
    dub_seconds = time.monotonic() - started

    started = time.monotonic()
    await RenderStep(
        repository,
        FfmpegRenderer(config.render),
        config.render,
        config.subtitles,
        downloads_directory=config.download.directory,
        review_notifier=Sink(),
        validator=RenderValidator(config.validation, config.render),
        dubbing_cache_root=cache_root,
    )(clip_id)
    render_seconds = time.monotonic() - started

    rendered = await repository.latest_render(clip_id)
    assert rendered is not None and rendered.file_path
    render_dir = Path(rendered.file_path).parent
    ass = (render_dir / ASS_FILENAME).read_text(encoding="utf-8")
    meta = json.loads((render_dir / META_FILENAME).read_text(encoding="utf-8"))
    block = json.loads(
        (cache_root / clip_id / DUBBING_META_FILENAME).read_text(encoding="utf-8")
    )
    status = (await repository.get_status(clip_id)).value
    shutil.rmtree(root, ignore_errors=True)
    return {
        "seconds": seconds,
        "status": status,
        "dub_seconds": round(dub_seconds, 2),
        "render_seconds": round(render_seconds, 2),
        "total_seconds": round(dub_seconds + render_seconds, 2),
        "peak_rss_mb": None if peak_rss_mb() is None else round(peak_rss_mb() or 0, 1),
        "duck_mode": block["duck_mode"],
        "measured_duck_db": block["mix"]["measured_duck_db"],
        "integrated_lufs": block["mix"]["integrated_lufs"],
        "true_peak_db": block["mix"]["true_peak_db"],
        "karaoke": "\\k" in ass,
        "schema_version": meta["schema_version"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=30.0)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args.seconds)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
