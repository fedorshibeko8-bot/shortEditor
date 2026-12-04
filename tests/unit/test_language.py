from __future__ import annotations

import wave
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from shorteditor.core.config import AudioConfig, DownloadConfig, LanguageDetectionConfig
from shorteditor.parser.language import AudioLanguageDetector, LanguageGuess
from shorteditor.parser.twitch import TwitchClip
from shorteditor.pipeline.download import CommandResult, DownloadError


def make_clip() -> TwitchClip:
    return TwitchClip(
        id="speech-check",
        url="https://www.twitch.tv/streamer/clip/speech-check",
        embed_url="https://clips.twitch.tv/embed?clip=speech-check",
        title="Клип",
        broadcaster_id="streamer",
        broadcaster_name="streamer",
        creator_name="clipper",
        game_id="gta-vi",
        view_count=1000,
        created_at=datetime.now(UTC),
        duration=40,
        thumbnail_url="https://static-cdn.jtvnw.net/thumb.jpg",
        language="ru",
        game_name="Grand Theft Auto VI",
        broadcaster_login="streamer",
        creator_login="clipper",
    )


class FakeRunner:
    def __init__(self, *, ffmpeg_fails: bool = False) -> None:
        self.calls: list[tuple[list[str], float]] = []
        self.ffmpeg_fails = ffmpeg_fails

    async def __call__(self, args: Sequence[str], timeout: float) -> CommandResult:
        self.calls.append((list(args), timeout))
        if args[1] == "-g":
            return CommandResult(0, "https://media.example/clip.m3u8\n", "")
        if self.ffmpeg_fails:
            return CommandResult(1, "", "ffmpeg failed")
        target = Path(args[-1])
        with wave.open(str(target), "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(16000)
            stream.writeframes(b"\x00\x00" * 1600)
        return CommandResult(0, "", "")


class RaisingRunner:
    async def __call__(self, args: Sequence[str], timeout: float) -> CommandResult:
        raise DownloadError("cannot run yt-dlp: [WinError 2]")


class FakeModel:
    def __init__(self, result: tuple[str, float, list[tuple[str, float]]]) -> None:
        self.result = result
        self.samples: Any = None

    def detect_language(self, samples: Any) -> tuple[str, float, list[tuple[str, float]]]:
        self.samples = samples
        return self.result


@pytest.mark.asyncio
async def test_audio_language_detector_reads_middle_segment(tmp_path: Path) -> None:
    runner = FakeRunner()
    model = FakeModel(("ru", 0.87, [("ru", 0.87)]))
    detector = AudioLanguageDetector(
        LanguageDetectionConfig(),
        DownloadConfig(),
        AudioConfig(ffmpeg_binary="ffmpeg-test"),
        workdir=tmp_path / "checks",
        runner=runner,
    )
    detector._model = model  # type: ignore[assignment]

    guess = await detector.detect(make_clip())

    assert guess == LanguageGuess("ru", 0.87)
    assert model.samples is not None
    assert len(runner.calls) == 2
    assert runner.calls[0][0][:5] == [
        "yt-dlp",
        "-g",
        "--no-playlist",
        "-f",
        "bestaudio/best",
    ]
    ffmpeg_args = runner.calls[1][0]
    assert ffmpeg_args[0] == "ffmpeg-test"
    assert ffmpeg_args[ffmpeg_args.index("-ss") + 1] == "15.00"
    assert ffmpeg_args[ffmpeg_args.index("-i") + 1] == "https://media.example/clip.m3u8"
    assert ffmpeg_args[ffmpeg_args.index("-t") + 1] == "10"
    assert not list((tmp_path / "checks").glob("*.wav"))


@pytest.mark.asyncio
async def test_audio_language_detector_is_non_fatal_on_segment_failure(
    tmp_path: Path,
) -> None:
    detector = AudioLanguageDetector(
        LanguageDetectionConfig(),
        DownloadConfig(),
        AudioConfig(),
        workdir=tmp_path / "checks",
        runner=FakeRunner(ffmpeg_fails=True),
    )

    assert await detector.detect(make_clip()) is None


@pytest.mark.asyncio
async def test_audio_language_detector_survives_media_url_error(tmp_path: Path) -> None:
    detector = AudioLanguageDetector(
        LanguageDetectionConfig(),
        DownloadConfig(),
        AudioConfig(),
        workdir=tmp_path / "checks",
        runner=RaisingRunner(),
    )

    assert await detector.detect(make_clip()) is None


@pytest.mark.asyncio
async def test_audio_language_detector_can_be_disabled(tmp_path: Path) -> None:
    runner = FakeRunner()
    detector = AudioLanguageDetector(
        LanguageDetectionConfig(enabled=False),
        DownloadConfig(),
        AudioConfig(),
        workdir=tmp_path / "checks",
        runner=runner,
    )

    assert await detector.detect(make_clip()) is None
    assert runner.calls == []
