"""S6-07: closed-loop EN→RU clip with real ffmpeg, real mix, real render.

Only the translator and the TTS provider are stubs — they need models, network
and keys that CI does not have. Everything else (`DubStep`, `DubMixer`,
`FfmpegRenderer`, `RenderValidator`, subtitles, `meta.json`, DB) is production
code, so the test proves the wiring, not the voice quality.
"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from shorteditor.core.config import AppConfig
from shorteditor.core.statuses import ClipStatus
from shorteditor.demo.source import make_sample_clip
from shorteditor.pipeline.download import SOURCE_FILENAME, run_command
from shorteditor.pipeline.dubbing import DUBBING_META_FILENAME, DubStep
from shorteditor.pipeline.render import ASS_FILENAME, META_FILENAME, FfmpegRenderer, RenderStep
from shorteditor.pipeline.transcribe import Word, words_to_json
from shorteditor.pipeline.translation import TranscriptSegment, TranslatedSegment
from shorteditor.pipeline.tts import SynthesizedAudio
from shorteditor.pipeline.validation import RenderValidator
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg and ffprobe are required",
)

EN_WORDS = [
    Word(0.2, 0.5, "this", pause_before=True),
    Word(0.5, 0.8, "game"),
    Word(0.8, 1.2, "is"),
    Word(1.2, 1.6, "insane"),
    Word(2.0, 2.3, "look", pause_before=True),
    Word(2.3, 2.6, "at"),
    Word(2.6, 2.9, "that"),
    Word(2.9, 3.4, "play"),
    Word(4.0, 4.3, "what", pause_before=True),
    Word(4.3, 4.6, "a"),
    Word(4.6, 5.0, "clutch"),
]

RU_WORDS = [
    Word(0.2, 0.6, "эта", pause_before=True),
    Word(0.6, 1.0, "игра"),
    Word(1.0, 1.5, "безумная"),
    Word(2.0, 2.4, "смотри", pause_before=True),
    Word(2.4, 2.9, "на"),
    Word(2.9, 3.4, "этот"),
    Word(3.4, 3.9, "ход"),
]


class StubTranslator:
    """Deterministic EN→RU stand-in for the CT2 model."""

    async def translate(
        self,
        segments: list[TranscriptSegment],
        **_: object,
    ) -> list[TranslatedSegment]:
        return [
            TranslatedSegment(
                item.start,
                item.end,
                f"перевод фразы {index}",
                item.text,
            )
            for index, item in enumerate(segments, start=1)
        ]


class FfmpegTts:
    """Real WAV files via ffmpeg so mixing and rendering see actual audio."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.calls = 0

    def detect_gender(self, channel_login: str, audio_paths: list[Path]) -> object:
        return SimpleNamespace(gender="male", f0_hz=112.0, uncertain=False)

    async def synthesize(
        self,
        text: str,
        *,
        gender: str = "male",
        language: str | None = None,
        speed: float | None = None,
        voice: str | None = None,
    ) -> tuple[SynthesizedAudio, str, str]:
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
        assert result.returncode == 0, result.stderr[-300:]
        return SynthesizedAudio(path, duration), "stub-tts", "filipp"


class CardSink:
    def __init__(self) -> None:
        self.calls: list[dict[str, object] | None] = []

    async def send_for_review(
        self,
        clip_id: str,
        video: Path,
        *,
        version: int,
        dubbing: dict[str, object] | None = None,
    ) -> None:
        self.calls.append(dubbing)


def configured(tmp_path: Path) -> AppConfig:
    base = AppConfig()
    return base.model_copy(
        update={
            "download": base.download.model_copy(update={"directory": str(tmp_path / "downloads")}),
            "audio": base.audio.model_copy(update={"directory": str(tmp_path / "audio")}),
            "render": base.render.model_copy(update={"directory": str(tmp_path / "rendered")}),
        }
    )


async def prepare(
    tmp_path: Path,
    *,
    clip_id: str,
    language: str,
    words: list[Word],
    statuses: tuple[ClipStatus, ...],
    seconds: float = 6.0,
) -> tuple[ClipRepository, AppConfig]:
    config = configured(tmp_path)
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip(clip_id, title="E2E", language=language, duration_sec=seconds)
    for target in statuses:
        await repository.transition(clip_id, target)
    await repository.save_transcript(clip_id, words_to_json(words))

    sample = await make_sample_clip(tmp_path / "sample.mp4", seconds=seconds)
    staged = Path(config.download.directory) / clip_id / SOURCE_FILENAME
    staged.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(sample, staged)

    audio_dir = Path(config.audio.directory) / clip_id
    audio_dir.mkdir(parents=True, exist_ok=True)
    extracted = await run_command(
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
    assert extracted.returncode == 0, extracted.stderr[-300:]
    return repository, config


@pytest.mark.asyncio
async def test_english_clip_goes_through_dubbing_to_review(tmp_path: Path) -> None:
    started = time.monotonic()
    repository, config = await prepare(
        tmp_path,
        clip_id="en-clip",
        language="en",
        words=EN_WORDS,
        statuses=(
            ClipStatus.SENT_TO_ADMIN,
            ClipStatus.APPROVED,
            ClipStatus.DOWNLOADING,
            ClipStatus.TRANSCRIBING,
            ClipStatus.DUBBING,
        ),
    )
    cache_root = tmp_path / "dubbing"

    await DubStep(
        repository,
        StubTranslator(),  # type: ignore[arg-type]
        lambda clip_id: FfmpegTts(cache_root / clip_id / "tts"),
        config.dubbing,
        cache_root=cache_root,
        downloads_directory=config.download.directory,
        audio_directory=config.audio.directory,
    )("en-clip")

    assert await repository.get_status("en-clip") is ClipStatus.RENDERING
    workdir = cache_root / "en-clip"
    assert (workdir / "dub.m4a").is_file()
    assert (workdir / "mixed.wav").is_file()
    block = json.loads((workdir / DUBBING_META_FILENAME).read_text(encoding="utf-8"))
    assert block["target_language"] == "ru"
    assert block["duck_mode"] in {"sidechain", "constant"}
    assert all(str(item["text"]).startswith("перевод фразы") for item in block["segments"])
    dub = await repository.get_dub("en-clip")
    assert dub is not None and dub.status == "done" and dub.voice == "filipp"

    sink = CardSink()
    await RenderStep(
        repository,
        FfmpegRenderer(config.render),
        config.render,
        config.subtitles,
        downloads_directory=config.download.directory,
        review_notifier=sink,
        validator=RenderValidator(config.validation, config.render),
        dubbing_cache_root=cache_root,
    )("en-clip")

    assert await repository.get_status("en-clip") is ClipStatus.SENT_FOR_REVIEW
    assert sink.calls and sink.calls[0] is not None
    assert sink.calls[0]["duck_mode"] in {"sidechain", "constant"}

    rendered = await repository.latest_render("en-clip")
    assert rendered is not None and rendered.file_path
    render_dir = Path(rendered.file_path).parent

    ass = (render_dir / ASS_FILENAME).read_text(encoding="utf-8")
    assert "\\k" not in ass  # plain lines, no karaoke over English words
    assert "перевод фразы 1" in ass
    assert "game" not in ass

    meta = json.loads((render_dir / META_FILENAME).read_text(encoding="utf-8"))
    assert meta["schema_version"] == 2
    assert meta["dubbing"]["target_language"] == "ru"
    assert "measured_duck_db" in meta["dubbing"]["mix"]
    assert meta["validation"]["width"] == 1080

    elapsed = time.monotonic() - started
    assert elapsed < 15 * 60  # SPEC §1.2: ≤ 15 min per clip


@pytest.mark.asyncio
async def test_russian_clip_keeps_the_old_path(tmp_path: Path) -> None:
    repository, config = await prepare(
        tmp_path,
        clip_id="ru-clip",
        language="ru",
        words=RU_WORDS,
        statuses=(
            ClipStatus.SENT_TO_ADMIN,
            ClipStatus.APPROVED,
            ClipStatus.DOWNLOADING,
            ClipStatus.TRANSCRIBING,
            ClipStatus.RENDERING,
        ),
    )

    sink = CardSink()
    await RenderStep(
        repository,
        FfmpegRenderer(config.render),
        config.render,
        config.subtitles,
        downloads_directory=config.download.directory,
        review_notifier=sink,
        validator=RenderValidator(config.validation, config.render),
        dubbing_cache_root=tmp_path / "empty-dubbing",
    )("ru-clip")

    assert await repository.get_status("ru-clip") is ClipStatus.SENT_FOR_REVIEW
    assert sink.calls == [None]  # no dubbing block on the card

    rendered = await repository.latest_render("ru-clip")
    assert rendered is not None and rendered.file_path
    render_dir = Path(rendered.file_path).parent
    ass = (render_dir / ASS_FILENAME).read_text(encoding="utf-8")
    assert "\\k" in ass  # karaoke stays for Russian clips
    meta = json.loads((render_dir / META_FILENAME).read_text(encoding="utf-8"))
    assert meta["schema_version"] == 1
    assert "dubbing" not in meta
