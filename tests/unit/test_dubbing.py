from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from shorteditor.core.config import AppConfig, DubbingConfig
from shorteditor.core.statuses import ClipStatus
from shorteditor.pipeline.download import CommandResult
from shorteditor.pipeline.dubbing import (
    DubbedSegment,
    DubStep,
    assemble_command,
    fit_duration,
    segments_from_words,
    shorten_text,
)
from shorteditor.pipeline.render import FitOutcome, build_render_meta
from shorteditor.pipeline.transcribe import TranscribeStep, Word, words_to_json
from shorteditor.pipeline.translation import TranslatedSegment
from shorteditor.pipeline.tts import SynthesizedAudio
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository


class StubTranslator:
    async def translate(self, segments, **kwargs: object) -> list[TranslatedSegment]:
        return [
            TranslatedSegment(item.start, item.end, f"ПЕРЕВОД:{item.text}", item.text)
            for item in segments
        ]


class StubTts:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.tmp_path.mkdir(parents=True, exist_ok=True)
        self.calls: list[str] = []

    def detect_gender(self, channel_login: str, audio_paths: list[Path]) -> object:
        class Decision:
            gender = "male"
            f0_hz = None
            uncertain = False

        return Decision()

    async def synthesize(
        self,
        text: str,
        *,
        gender: str = "male",
        language: str | None = None,
        speed: float | None = None,
        voice: str | None = None,
    ) -> tuple[SynthesizedAudio, str, str]:
        self.calls.append(text)
        path = self.tmp_path / f"tts-{len(self.calls)}.wav"
        path.write_bytes(b"RIFF" + bytes(100))
        return SynthesizedAudio(path, 1.0), "stub", "filipp"


def config() -> DubbingConfig:
    return AppConfig().dubbing


def test_segments_from_words_keep_pauses_and_order() -> None:
    words = [
        Word(0.0, 0.4, "hey"),
        Word(0.4, 0.9, "guys"),
        Word(2.0, 2.5, "no", pause_before=True),
        Word(2.5, 3.0, "scope"),
    ]

    segments = segments_from_words(words)

    assert [(item.start, item.end) for item in segments] == [(0.0, 0.9), (2.0, 3.0)]
    assert [item.text for item in segments] == ["hey guys", "no scope"]


def test_shorten_text_drops_fillers_and_cuts_on_word_boundary() -> None:
    assert shorten_text("ну как бы всё хорошо", 40) == "всё хорошо"
    assert shorten_text("один два три четыре пять", 12) == "один два…"


def test_assemble_command_delays_each_segment_without_overlap() -> None:
    segments = [
        DubbedSegment(0.0, 1.0, "раз", "one", "a.wav", 1.0, 1.0, "stub", "filipp"),
        DubbedSegment(2.0, 3.0, "два", "two", "b.wav", 1.0, 1.0, "stub", "filipp"),
    ]

    command = assemble_command(segments, 5.0, Path("dub.m4a"))

    assert "adelay=0|0" in " ".join(command)
    assert "adelay=2000|2000" in " ".join(command)
    assert "amix=inputs=2" in " ".join(command)
    assert "atrim=0:1.000" in " ".join(command)
    assert command[-1] == "dub.m4a"


@pytest.mark.asyncio
async def test_fit_duration_clamps_atempo_to_configured_range(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    async def runner(args: list[str], timeout: float) -> CommandResult:
        calls.append(args)
        # Probe returns 2 s; the 1 s slot would need 2.0, so it must clamp to 1.15.
        return CommandResult(returncode=0, stdout="2.0\n", stderr="")

    source = tmp_path / "source.wav"
    source.write_bytes(b"RIFF" + bytes(100))

    path, rate = await fit_duration(
        source,
        1.0,
        config(),
        tmp_path / "tempo.wav",
        runner=runner,  # type: ignore[arg-type]
    )

    assert rate == 1.15
    assert path.name == "tempo.wav"
    assert any("atempo=1.1500" in " ".join(call) for call in calls)


def test_render_meta_merges_dubbing_block_and_bumps_schema(tmp_path: Path) -> None:
    fit = FitOutcome(tmp_path / "render.mp4", 24, 1, 1000, False)
    payload = build_render_meta(
        clip_id="clip-1",
        clip_url="https://example.test/clip",
        version=1,
        file="render.mp4",
        fps="30",
        duration_sec=3.0,
        subtitles_mode="lines",
        hook_text=None,
        fit=fit,
        config=AppConfig().render,
        dubbing={"provider": "yandex", "voice": "filipp"},
    )

    assert payload["schema_version"] == 2
    assert payload["dubbing"] == {"provider": "yandex", "voice": "filipp"}
    assert payload["render"]["file"] == "render.mp4"


@pytest.mark.asyncio
async def test_dubstep_builds_track_and_moves_to_rendering(tmp_path: Path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    clip_id = "en-clip"
    await repository.create_clip(clip_id, language="en", channel_login="streamer")
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
        ClipStatus.DUBBING,
    ):
        await repository.transition(clip_id, target)
    await repository.save_transcript(
        clip_id,
        words_to_json([Word(0.0, 1.0, "nice"), Word(2.0, 3.0, "clutch")]),
    )
    source = tmp_path / "downloads" / clip_id / "source.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")

    async def runner(args: list[str], timeout: float) -> CommandResult:
        if args[0] == "ffmpeg":
            output = Path(args[-1])
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b"RIFF" + bytes(100))
            return CommandResult(returncode=0, stdout="", stderr="")
        duration = "4.0" if args[-1].endswith("source.mp4") else "1.0"
        return CommandResult(returncode=0, stdout=f"{duration}\n", stderr="")

    tts = StubTts(tmp_path / "tts")
    step = DubStep(
        repository,
        StubTranslator(),
        lambda _: tts,  # type: ignore[arg-type,return-value]
        config(),
        cache_root=tmp_path / "cache",
        downloads_directory=tmp_path / "downloads",
        audio_directory=tmp_path / "audio",
        runner=runner,  # type: ignore[arg-type]
    )

    await step(clip_id)

    clip = await repository.get_clip(clip_id)
    assert clip is not None and clip.status is ClipStatus.RENDERING
    cache = tmp_path / "cache" / clip_id
    assert (cache / "dub.m4a").is_file()
    payload = json.loads((cache / "dubbing.json").read_text(encoding="utf-8"))
    assert [item["start"] for item in payload["segments"]] == [0.0, 2.0]
    assert [item["text"] for item in payload["segments"]] == [
        "ПЕРЕВОД:nice",
        "ПЕРЕВОД:clutch",
    ]
    assert tts.calls == ["ПЕРЕВОД:nice", "ПЕРЕВОД:clutch"]
    dub = await repository.get_dub(clip_id)
    assert dub is not None and dub.version == 1 and dub.status == "done"


class StubTranscriber:
    async def transcribe(self, audio: Path, *, language: str | None = None) -> list[Word]:
        return [Word(0.0, 0.5, "привет" if language == "ru" else "hello")]

    async def detect_language(self, audio: Path) -> tuple[str, float] | None:
        return ("ru", 0.9)


async def prepare_transcribing_clip(
    repository: ClipRepository, clip_id: str, language: str, tmp_path: Path
) -> None:
    await repository.create_clip(clip_id, language=language)
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
    ):
        await repository.transition(clip_id, target)
    audio = tmp_path / "audio" / clip_id / "audio.wav"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"RIFF" + bytes(100))


@pytest.mark.asyncio
async def test_ru_clip_skips_dubbing_and_goes_to_rendering(tmp_path: Path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await prepare_transcribing_clip(repository, "ru-clip", "ru", tmp_path)

    step = TranscribeStep(
        repository,
        SimpleNamespace(),
        StubTranscriber(),
        audio_directory=tmp_path / "audio",
        downloads_directory=tmp_path / "downloads",
        dubbing=config(),
    )

    await step("ru-clip")

    assert await repository.get_status("ru-clip") is ClipStatus.RENDERING


@pytest.mark.asyncio
async def test_en_clip_goes_to_dubbing(tmp_path: Path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await prepare_transcribing_clip(repository, "en-clip", "en", tmp_path)

    class EnglishTranscriber(StubTranscriber):
        async def detect_language(self, audio: Path) -> tuple[str, float] | None:
            return ("en", 0.9)

    step = TranscribeStep(
        repository,
        SimpleNamespace(),
        EnglishTranscriber(),
        audio_directory=tmp_path / "audio",
        downloads_directory=tmp_path / "downloads",
        dubbing=config(),
    )

    await step("en-clip")

    assert await repository.get_status("en-clip") is ClipStatus.DUBBING


@pytest.mark.asyncio
async def test_revision_of_en_clip_queues_dubbing_not_rendering(tmp_path: Path) -> None:
    from shorteditor.bot.review import request_revision

    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("en-clip", language="en")
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
        ClipStatus.DUBBING,
        ClipStatus.RENDERING,
        ClipStatus.SENT_FOR_REVIEW,
    ):
        await repository.transition("en-clip", target)

    outcome = await request_revision(
        repository,
        "en-clip",
        dubbing=config(),
    )

    assert outcome.value == "applied"
    assert await repository.get_status("en-clip") is ClipStatus.DUBBING
