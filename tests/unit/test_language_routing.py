from __future__ import annotations

import wave
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from shorteditor.core.config import AppConfig, LanguageDetectionConfig, ParserConfig
from shorteditor.core.statuses import ClipStatus
from shorteditor.parser.filters import FilterResult, build_settings, evaluate_clip
from shorteditor.parser.language import LanguageGuess
from shorteditor.parser.poller import ClipPoller, language_breakdown
from shorteditor.parser.twitch import TwitchClip
from shorteditor.pipeline.transcribe import (
    SegmentQuality,
    Transcriber,
    TranscribeStep,
    Transcription,
    Word,
)
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository


def make_clip(clip_id: str, *, language: str = "ru") -> TwitchClip:
    return TwitchClip(
        id=clip_id,
        url=f"https://clips.twitch.tv/{clip_id}",
        embed_url=f"https://clips.twitch.tv/embed?clip={clip_id}",
        title=f"Clip {clip_id}",
        broadcaster_id="streamer",
        broadcaster_name="streamer",
        creator_name="clipper",
        game_id="gta-vi",
        view_count=500,
        created_at=datetime.now(UTC),
        duration=30,
        thumbnail_url="https://example.invalid/thumb.jpg",
        language=language,
        game_name="Grand Theft Auto VI",
        broadcaster_login="streamer",
        creator_login="clipper",
    )


def make_wav(path: Path, seconds: float = 1.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        stream.writeframes(b"\x00\x00" * int(16000 * seconds))
    return path


class FixedDetector:
    def __init__(self, language: str, probability: float) -> None:
        self.config = LanguageDetectionConfig()
        self.guess = LanguageGuess(language, probability)

    async def detect(self, clip: TwitchClip) -> LanguageGuess | None:
        return self.guess


class RecordingProvider:
    def __init__(self, detected: tuple[str, float] | None = None) -> None:
        self.calls: dict[str, object] = {}
        self.detected = detected

    async def transcribe(self, audio: Path, **kwargs: object) -> Transcription:
        self.calls = dict(kwargs)
        return Transcription(
            words=(
                Word(0.0, 0.2, "hello"),
                Word(0.2, 0.4, "world"),
                Word(0.4, 0.6, "and"),
                Word(0.6, 0.8, "friends"),
                Word(0.8, 1.0, "here"),
            ),
            segments=(SegmentQuality(0.0, 1.0),),
        )

    async def detect_language(self, audio: Path) -> tuple[str, float] | None:
        return self.detected


def test_language_threshold_is_035() -> None:
    assert LanguageDetectionConfig().min_probability == 0.35
    assert AppConfig().parser.lookback_hours == 168


def test_dubbing_config_defaults_and_validation() -> None:
    dubbing = AppConfig().dubbing

    assert dubbing.enabled is True
    assert dubbing.source_languages == ["en"]
    assert dubbing.target_language == "ru"
    assert dubbing.tts.provider == "yandex"
    assert dubbing.tts.fallback_provider == "edge"
    assert dubbing.translation.provider == "ct2"
    assert dubbing.voice.gender_detection == "auto"
    assert dubbing.audio.duck_mode == "sidechain"
    assert dubbing.audio.duck_db == -16

    with pytest.raises(ValidationError):
        AppConfig.model_validate({"dubbing": {"source_languages": []}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"dubbing": {"target_language": "en"}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"dubbing": {"tts": {"min_atempo": 1.2}}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"dubbing": {"tts": {"provider": "unknown"}}})


def test_twitch_language_label_does_not_reject_when_audio_detection_is_on() -> None:
    config = ParserConfig(languages=["ru", "en"], categories=[])

    audio_settings = build_settings(config)
    skipped = evaluate_clip(make_clip("a", language="de"), audio_settings, now=datetime.now(UTC))
    assert "language" not in skipped

    config = config.model_copy(
        update={"language_detection": LanguageDetectionConfig(enabled=False)}
    )
    metadata_settings = build_settings(config)
    rejected = evaluate_clip(
        make_clip("b", language="de"), metadata_settings, now=datetime.now(UTC)
    )
    assert "language" in rejected


@pytest.mark.asyncio
async def test_poller_accepts_en_at_035_and_records_the_detected_language() -> None:
    poller = ClipPoller(
        SimpleNamespace(),  # repository is not used by `_check_language`
        lambda: None,  # type: ignore[arg-type]
        lambda: ParserConfig(languages=["ru", "en"]),
        SimpleNamespace(),  # bot
        (1,),
        language_detector=FixedDetector("en", 0.4),
    )
    settings = build_settings(ParserConfig(languages=["ru", "en"], categories=[]))
    clip = make_clip("en-1", language="ru")  # метка Twitch врёт

    result = await poller._check_language(FilterResult(accepted=(clip,), rejected=()), settings)

    assert result.accepted == (clip,)
    assert result.languages == {"en-1": "en"}
    assert language_breakdown(result) == {"ru": 0, "en": 1, "other": 0}


@pytest.mark.asyncio
async def test_poller_rejects_below_threshold_with_audio_reason() -> None:
    poller = ClipPoller(
        SimpleNamespace(),
        lambda: None,  # type: ignore[arg-type]
        lambda: ParserConfig(languages=["ru", "en"]),
        SimpleNamespace(),
        (1,),
        language_detector=FixedDetector("en", 0.3),
    )
    settings = build_settings(ParserConfig(languages=["ru", "en"], categories=[]))
    clip = make_clip("low-confidence")

    result = await poller._check_language(FilterResult(accepted=(clip,), rejected=()), settings)

    assert result.accepted == ()
    assert result.rejected[0].reasons == ("language_audio:en:0.30",)
    assert language_breakdown(result) == {"ru": 0, "en": 1, "other": 0}


@pytest.mark.asyncio
async def test_detected_language_is_persisted_on_the_clip(tmp_path: Path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)

    await repository.create_clip("clip-en", language="en")

    clip = await repository.get_clip("clip-en")
    assert clip is not None and clip.language == "en"


@pytest.mark.asyncio
async def test_transcriber_uses_per_clip_language(tmp_path: Path) -> None:
    audio = make_wav(tmp_path / "audio.wav")
    provider = RecordingProvider()

    await Transcriber(AppConfig().transcribe, provider=provider).transcribe(
        audio, language="en"
    )

    assert provider.calls["language"] == "en"


@pytest.mark.asyncio
async def test_transcribe_fails_the_clip_when_whisper_disagrees(tmp_path: Path) -> None:
    config = AppConfig()
    base = config.model_copy(
        update={
            "audio": config.audio.model_copy(update={"directory": str(tmp_path / "audio")}),
            "download": config.download.model_copy(
                update={"directory": str(tmp_path / "downloads")}
            ),
        }
    )
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("en-clip", language="en")
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
    ):
        await repository.transition("en-clip", target)
    make_wav(tmp_path / "audio" / "en-clip" / "audio.wav")

    step = TranscribeStep(
        repository,
        SimpleNamespace(),  # extractor is not called: WAV already exists
        Transcriber(base.transcribe, provider=RecordingProvider(("ru", 0.91))),  # type: ignore[arg-type]
        audio_directory=base.audio.directory,
        downloads_directory=base.download.directory,
    )
    await step("en-clip")

    assert await repository.get_status("en-clip") is ClipStatus.FAILED
    assert await repository.load_transcript("en-clip") is None
