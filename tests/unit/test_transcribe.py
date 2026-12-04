from __future__ import annotations

import json
import wave
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import pytest

from shorteditor.core.config import TranscribeConfig
from shorteditor.core.statuses import ClipStatus
from shorteditor.pipeline.audio import AudioError
from shorteditor.pipeline.transcribe import (
    SegmentQuality,
    Transcriber,
    TranscribeStep,
    Transcription,
    TranscriptionError,
    Word,
    apply_glossary,
    build_provider,
    fallback_reasons,
    leading_energy_db,
    load_wav_samples,
    starts_late,
    wav_duration,
    words_from_json,
    words_to_json,
)
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository


def make_wav(path: Path, seconds: float = 1.0, rate: int = 16_000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(rate)
        stream.writeframes(b"\x00\x00" * int(rate * seconds))
    return path


def make_tone_wav(path: Path, seconds: float = 6.0, rate: int = 16_000) -> Path:
    """WAV with a loud 440 Hz tone: the beginning is audibly not silent."""
    import numpy as np

    path.parent.mkdir(parents=True, exist_ok=True)
    t = np.arange(int(rate * seconds), dtype=np.float32) / rate
    samples = (0.5 * np.sin(2 * np.pi * 440 * t) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(rate)
        stream.writeframes(samples.tobytes())
    return path


def late_words(start: float = 3.0, count: int = 6, duration: float = 0.4) -> tuple[Word, ...]:
    """Good quality transcript that begins long after the audio started."""
    return tuple(
        Word(start=start + index * duration, end=start + (index + 1) * duration, text=f"слово{index}")
        for index in range(count)
    )


def config(**overrides: object) -> TranscribeConfig:
    values: dict[str, object] = {
        "model": "medium",
        "fallback_model": "large-v3",
        "language": "ru",
        "initial_prompt": "Dota 2, пики",
        "glossary": {"контра": "CS"},
    }
    values.update(overrides)
    return TranscribeConfig(**values)  # type: ignore[arg-type]


def good_words(count: int = 6, duration: float = 0.9) -> tuple[Word, ...]:
    step = duration / count
    return tuple(
        Word(start=index * step, end=(index + 1) * step, text=f"слово{index}")
        for index in range(count)
    )


class StubProvider:
    def __init__(self, *results: Transcription) -> None:
        self.results = list(results)
        self.calls: list[dict[str, object]] = []

    async def transcribe(self, audio: Path, **kwargs: object) -> Transcription:
        self.calls.append({"audio": audio, **kwargs})
        if not self.results:
            raise AssertionError("provider called more times than scripted")
        return self.results.pop(0)


@pytest.mark.asyncio
async def test_transcribe_returns_words_and_passes_configuration(tmp_path: Path) -> None:
    audio = make_wav(tmp_path / "audio.wav")
    provider = StubProvider(Transcription(words=good_words()))
    transcriber = Transcriber(config(), provider=provider)

    words = await transcriber.transcribe(audio)

    assert [word.text for word in words] == [f"слово{index}" for index in range(6)]
    assert provider.calls[0]["model"] == "medium"
    assert provider.calls[0]["language"] == "ru"
    assert provider.calls[0]["initial_prompt"] == "Dota 2, пики"
    assert provider.calls[0]["word_timestamps"] is True


@pytest.mark.asyncio
async def test_good_transcript_is_not_retried(tmp_path: Path) -> None:
    audio = make_wav(tmp_path / "audio.wav")
    provider = StubProvider(Transcription(words=good_words()))
    transcriber = Transcriber(config(), provider=provider)

    await transcriber.transcribe(audio)

    assert [call["model"] for call in provider.calls] == ["medium"]


@pytest.mark.asyncio
async def test_fallback_runs_once_and_returns_better_words(tmp_path: Path) -> None:
    audio = make_wav(tmp_path / "audio.wav")
    provider = StubProvider(
        Transcription(words=(Word(0.0, 0.1, "да"),)),
        Transcription(words=good_words()),
    )
    transcriber = Transcriber(config(), provider=provider)

    words = await transcriber.transcribe(audio)

    assert len(words) == 6
    assert [call["model"] for call in provider.calls] == ["medium", "large-v3"]


@pytest.mark.asyncio
async def test_fallback_is_not_repeated_after_second_failure(tmp_path: Path) -> None:
    audio = make_wav(tmp_path / "audio.wav")
    bad = Transcription(words=(Word(0.0, 0.1, "да"),))
    provider = StubProvider(bad, bad)
    transcriber = Transcriber(config(), provider=provider)

    with pytest.raises(TranscriptionError, match="after fallback"):
        await transcriber.transcribe(audio)

    assert [call["model"] for call in provider.calls] == ["medium", "large-v3"]


@pytest.mark.asyncio
async def test_same_fallback_model_fails_without_second_call(tmp_path: Path) -> None:
    audio = make_wav(tmp_path / "audio.wav")
    provider = StubProvider(Transcription(words=()))
    transcriber = Transcriber(config(fallback_model="medium"), provider=provider)

    with pytest.raises(TranscriptionError, match="same"):
        await transcriber.transcribe(audio)

    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    ("transcription", "audio_duration", "expected"),
    [
        (Transcription(words=()), 1.0, ["too_few_words", "too_little_speech"]),
        (Transcription(words=good_words()), 1.0, []),
        (
            Transcription(
                words=good_words(),
                segments=(
                    SegmentQuality(0, 1, avg_logprob=-2.0),
                    SegmentQuality(0, 1, avg_logprob=-2.0),
                    SegmentQuality(0, 1, avg_logprob=0.0),
                ),
            ),
            1.0,
            ["low_avg_logprob"],
        ),
        (
            Transcription(
                words=good_words(),
                segments=(
                    SegmentQuality(0, 1, no_speech_prob=0.9),
                    SegmentQuality(0, 1, no_speech_prob=0.9),
                    SegmentQuality(0, 1, no_speech_prob=0.1),
                ),
            ),
            1.0,
            ["high_no_speech_prob"],
        ),
        (Transcription(words=good_words(duration=0.1)), 1.0, ["too_little_speech"]),
    ],
)
def test_fallback_reasons_follow_spec_thresholds(
    transcription: Transcription,
    audio_duration: float,
    expected: list[str],
) -> None:
    assert fallback_reasons(transcription, audio_duration) == expected


def test_glossary_replaces_text_without_moving_timestamps() -> None:
    words = [Word(1.0, 1.5, "Контра"), Word(2.0, 2.5, "и контра-игрок")]

    replaced = apply_glossary(words, {"контра": "CS"})

    assert [(word.start, word.end) for word in replaced] == [(1.0, 1.5), (2.0, 2.5)]
    assert replaced[0].text == "CS"
    assert replaced[1].text == "и CS-игрок"


def test_words_json_roundtrip_and_validation() -> None:
    words = [Word(0.0, 0.5, "привет"), Word(0.5, 1.0, "мир")]

    assert words_from_json(words_to_json(words)) == words
    with pytest.raises(TranscriptionError):
        words_from_json("not json")
    with pytest.raises(TranscriptionError):
        words_from_json(json.dumps({"words": []}))
    with pytest.raises(TranscriptionError):
        words_from_json(json.dumps([{"start": 0}]))


def test_wav_duration_reads_header_and_rejects_garbage(tmp_path: Path) -> None:
    audio = make_wav(tmp_path / "audio.wav", seconds=1.5)
    assert wav_duration(audio) == pytest.approx(1.5)

    broken = tmp_path / "broken.wav"
    broken.write_bytes(b"not a wav")
    with pytest.raises(TranscriptionError):
        wav_duration(broken)


def test_build_provider_rejects_unknown_backend() -> None:
    with pytest.raises(ValueError, match="unsupported"):
        build_provider(config(provider="groq"))


def test_load_wav_samples_returns_16khz_mono_float32(tmp_path: Path) -> None:
    audio = tmp_path / "audio.wav"
    with wave.open(str(audio), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16_000)
        stream.writeframes(b"\x00\x40" * 16_000)  # constant 0.5 amplitude

    samples = load_wav_samples(audio)

    assert samples.shape == (16_000,)
    assert samples.dtype.name == "float32"
    assert samples[0] == pytest.approx(0.5, abs=1e-4)


def test_load_wav_samples_rejects_wrong_format(tmp_path: Path) -> None:
    with pytest.raises(TranscriptionError, match="needs 16000"):
        load_wav_samples(make_wav(tmp_path / "8k.wav", rate=8_000))

    stereo = tmp_path / "stereo.wav"
    with wave.open(str(stereo), "wb") as stream:
        stream.setnchannels(2)
        stream.setsampwidth(2)
        stream.setframerate(16_000)
        stream.writeframes(b"\x00\x00" * 320)
    with pytest.raises(TranscriptionError, match="expected 1ch/16bit"):
        load_wav_samples(stereo)

    empty = tmp_path / "empty.wav"
    with wave.open(str(empty), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16_000)
    with pytest.raises(TranscriptionError, match="no samples"):
        load_wav_samples(empty)


def test_faster_whisper_provider_maps_segments_and_words(tmp_path: Path) -> None:
    from shorteditor.pipeline.transcribe import FasterWhisperProvider

    class FakeModel:
        def transcribe(self, audio: object, **kwargs: object) -> tuple[list[object], object]:
            assert getattr(audio, "dtype", None) is not None, "whisper expects samples"
            assert getattr(audio, "shape", (0,))[0] == 16_000
            assert kwargs["language"] == "ru"
            assert kwargs["word_timestamps"] is True
            segment = SimpleNamespace(
                start=0.0,
                end=1.0,
                avg_logprob=-0.2,
                no_speech_prob=0.1,
                words=[
                    SimpleNamespace(start=0.0, end=0.4, word=" Привет"),
                    SimpleNamespace(start=0.4, end=0.9, word=" мир "),
                ],
            )
            return [segment], object()

    provider = FasterWhisperProvider(config())
    provider._models["medium"] = FakeModel()  # type: ignore[attr-defined]
    audio = make_wav(tmp_path / "audio.wav")

    import asyncio

    transcription = asyncio.run(
        provider.transcribe(
            audio,
            model="medium",
            language="ru",
            initial_prompt="",
            word_timestamps=True,
        )
    )

    assert [(word.text, word.start, word.end) for word in transcription.words] == [
        ("Привет", 0.0, 0.4),
        ("мир", 0.4, 0.9),
    ]
    assert transcription.segments[0].avg_logprob == -0.2
    assert transcription.segments[0].no_speech_prob == 0.1


class FakeExtractor:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls: list[tuple[Path, Path]] = []
        self.error = error

    async def extract(self, source: Path, destination: Path) -> Path:
        self.calls.append((source, destination))
        if self.error is not None:
            raise self.error
        return make_wav(destination)


async def prepare_clip(tmp_path: Path, status: ClipStatus = ClipStatus.TRANSCRIBING) -> ClipRepository:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("clip-1")
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
    ):
        if status is ClipStatus.NEW:
            break
        await repository.transition("clip-1", target)
        if target is status:
            break
    return repository


@pytest.mark.asyncio
async def test_step_extracts_audio_stores_transcript_and_moves_to_rendering(
    tmp_path: Path,
) -> None:
    repository = await prepare_clip(tmp_path)
    downloads = tmp_path / "downloads"
    source = downloads / "clip-1" / "source.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"fake video")
    extractor = FakeExtractor()
    provider = StubProvider(Transcription(words=good_words()))
    step = TranscribeStep(
        repository,
        extractor,
        Transcriber(config(), provider=provider),
        audio_directory=tmp_path / "audio",
        downloads_directory=downloads,
    )

    await step("clip-1")

    assert await repository.get_status("clip-1") == ClipStatus.RENDERING
    assert len(extractor.calls) == 1
    assert extractor.calls[0][0] == source
    stored = await repository.load_transcript("clip-1")
    assert stored is not None
    assert [word.text for word in words_from_json(stored)] == [
        f"слово{index}" for index in range(6)
    ]


@pytest.mark.asyncio
async def test_step_reuses_stored_transcript_without_asr(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path)
    await repository.save_transcript("clip-1", words_to_json(list(good_words())))
    provider = StubProvider()
    extractor = FakeExtractor()
    step = TranscribeStep(
        repository,
        extractor,
        Transcriber(config(), provider=provider),
        audio_directory=tmp_path / "audio",
        downloads_directory=tmp_path / "downloads",
    )

    await step("clip-1")

    assert provider.calls == []
    assert extractor.calls == []
    assert await repository.get_status("clip-1") == ClipStatus.RENDERING


@pytest.mark.asyncio
async def test_step_reuses_existing_audio_file(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path)
    audio = make_wav(tmp_path / "audio" / "clip-1" / "audio.wav")
    provider = StubProvider(Transcription(words=good_words()))
    extractor = FakeExtractor()
    step = TranscribeStep(
        repository,
        extractor,
        Transcriber(config(), provider=provider),
        audio_directory=tmp_path / "audio",
        downloads_directory=tmp_path / "downloads",
    )

    await step("clip-1")

    assert extractor.calls == []
    assert provider.calls[0]["audio"] == audio


@pytest.mark.asyncio
async def test_step_rejects_wrong_status_and_missing_source(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path, status=ClipStatus.APPROVED)
    step = TranscribeStep(
        repository,
        FakeExtractor(),
        Transcriber(config(), provider=StubProvider()),
        audio_directory=tmp_path / "audio",
        downloads_directory=tmp_path / "downloads",
    )

    with pytest.raises(TranscriptionError, match="expected transcribing"):
        await step("clip-1")

    await repository.transition("clip-1", ClipStatus.DOWNLOADING)
    await repository.transition("clip-1", ClipStatus.TRANSCRIBING)
    with pytest.raises(AudioError, match="source video is missing"):
        await step("clip-1")


@pytest.mark.asyncio
async def test_transcript_helpers_persist_in_sqlite(tmp_path: Path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("clip-1")

    assert await repository.load_transcript("clip-1") is None
    assert await repository.save_transcript("clip-1", "[]")
    assert await repository.load_transcript("clip-1") == "[]"
    assert not await repository.save_transcript("missing", "[]")

    async with aiosqlite.connect(database_path) as db:
        cursor = await db.execute(
            "SELECT transcript_json FROM clips WHERE clip_id = 'clip-1'"
        )
        assert await cursor.fetchone() == ("[]",)


def test_leading_energy_db_distinguishes_silence_from_speech(tmp_path: Path) -> None:
    silent = make_wav(tmp_path / "silent.wav", seconds=3.0)
    loud = make_tone_wav(tmp_path / "loud.wav", seconds=3.0)

    assert leading_energy_db(silent, 2.0) is not None
    assert leading_energy_db(silent, 2.0) < -30
    assert leading_energy_db(loud, 2.0) > -30
    assert leading_energy_db(loud, 0.0) is None


def test_starts_late_ignores_silent_intro(tmp_path: Path) -> None:
    silent = make_wav(tmp_path / "silent.wav", seconds=6.0)
    loud = make_tone_wav(tmp_path / "loud.wav", seconds=6.0)

    assert starts_late(silent, late_words()) is False
    assert starts_late(loud, late_words()) is True
    assert starts_late(loud, good_words()) is False
    assert starts_late(loud, ()) is False


@pytest.mark.asyncio
async def test_late_start_triggers_second_decoding(tmp_path: Path) -> None:
    audio = make_tone_wav(tmp_path / "audio.wav", seconds=6.0)
    provider = StubProvider(
        Transcription(words=late_words()),
        Transcription(words=good_words(count=6, duration=5.0)),
    )
    transcriber = Transcriber(config(), provider=provider)

    words = await transcriber.transcribe(audio)

    assert [call["model"] for call in provider.calls] == ["medium", "large-v3"]
    assert words[0].start == 0.0


@pytest.mark.asyncio
async def test_late_start_never_fails_the_clip(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("WARNING")
    audio = make_tone_wav(tmp_path / "audio.wav", seconds=6.0)
    provider = StubProvider(Transcription(words=late_words()), Transcription(words=late_words()))
    transcriber = Transcriber(config(), provider=provider)

    words = await transcriber.transcribe(audio)

    assert len(words) == 6
    assert any(record.event == "transcribe_late_start" for record in caplog.records)


@pytest.mark.asyncio
async def test_full_coverage_transcript_survives_no_speech_claim(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Громкий фон заставляет whisper считать речь тишиной — не теряем клип."""
    caplog.set_level("WARNING")
    audio = make_tone_wav(tmp_path / "audio.wav", seconds=6.0)
    full = tuple(Word(index * 0.9, (index + 1) * 0.9, f"слово{index}") for index in range(6))
    high_no_speech = Transcription(
        words=full,
        segments=(
            SegmentQuality(0, 3, no_speech_prob=0.9),
            SegmentQuality(3, 6, no_speech_prob=0.9),
        ),
    )
    provider = StubProvider(Transcription(words=(Word(0.0, 0.1, "да"),)), high_no_speech)
    transcriber = Transcriber(config(), provider=provider)

    words = await transcriber.transcribe(audio)

    assert len(words) == 6
    assert any(record.event == "transcribe_no_speech_ignored" for record in caplog.records)


@pytest.mark.asyncio
async def test_partial_transcript_still_fails_on_no_speech_claim(tmp_path: Path) -> None:
    """Обрезанный транскрипт по-прежнему не проходит: покрытие неполное."""
    audio = make_tone_wav(tmp_path / "audio.wav", seconds=6.0)
    partial = tuple(Word(3.0 + index * 0.4, 3.4 + index * 0.4, f"слово{index}") for index in range(6))
    high_no_speech = Transcription(
        words=partial,
        segments=(
            SegmentQuality(0, 3, no_speech_prob=0.9),
            SegmentQuality(3, 6, no_speech_prob=0.9),
        ),
    )
    provider = StubProvider(Transcription(words=(Word(0.0, 0.1, "да"),)), high_no_speech)
    transcriber = Transcriber(config(), provider=provider)

    with pytest.raises(TranscriptionError, match="high_no_speech_prob"):
        await transcriber.transcribe(audio)
