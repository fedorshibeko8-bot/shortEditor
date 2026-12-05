from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from shorteditor.core.config import DubbingConfig, TranscribeConfig
from shorteditor.core.statuses import ClipStatus
from shorteditor.pipeline.audio import AudioError, audio_path
from shorteditor.pipeline.download import SOURCE_FILENAME
from shorteditor.storage.repository import ClipRepository

if TYPE_CHECKING:
    import numpy as np

FALLBACK_MIN_WORDS = 5
FALLBACK_MAX_AVG_LOGPROB = -1.0
FALLBACK_MAX_NO_SPEECH = 0.6
FALLBACK_MAX_BAD_SEGMENT_RATIO = 0.3
FALLBACK_MIN_SPEECH_RATIO = 0.3
WHISPER_SAMPLE_RATE = 16000
# Субтитры, начинающиеся позже этого момента при живой речи в начале ролика,
# означают, что ASR потерял первый сегмент (наблюдалось на medium).
LEADING_GAP_SECONDS = 2.0
# Ниже этого уровня (dBFS) начало ролика считаем тишиной, а не потерянной речью.
LEADING_ENERGY_DB = -30.0
# Допуск на краях: слова должны начинаться у начала и доходить до конца ролика.
COVERAGE_EDGE_SECONDS = 1.5


class TranscriptionError(RuntimeError):
    """Speech could not be recognised or its quality is below the SPEC bar."""


@dataclass(frozen=True, slots=True)
class Word:
    start: float
    end: float
    text: str
    # Истина, если перед словом была пауза: переносится через фильтры текста
    # и правку субтитров, чтобы гасить субтитр в тишине.
    pause_before: bool = False


@dataclass(frozen=True, slots=True)
class SegmentQuality:
    start: float
    end: float
    avg_logprob: float | None = None
    no_speech_prob: float | None = None


@dataclass(frozen=True, slots=True)
class Transcription:
    words: tuple[Word, ...]
    segments: tuple[SegmentQuality, ...] = ()


class TranscriptionProvider(Protocol):
    """Replaceable ASR backend; a stub replaces faster-whisper in tests."""

    async def transcribe(
        self,
        audio: Path,
        *,
        model: str,
        language: str,
        initial_prompt: str,
        word_timestamps: bool,
    ) -> Transcription: ...


class AudioExtractor(Protocol):
    async def extract(self, source: Path, destination: Path) -> Path: ...


class FasterWhisperProvider:
    """faster-whisper backend with lazy model loading and a per-process cache."""

    def __init__(self, config: TranscribeConfig) -> None:
        self.config = config
        self._models: dict[str, object] = {}

    def _model(self, name: str) -> object:
        model = self._models.get(name)
        if model is None:
            from faster_whisper import WhisperModel

            model = WhisperModel(
                name,
                device=self.config.device,
                compute_type=self.config.compute_type,
            )
            self._models[name] = model
        return model

    async def transcribe(
        self,
        audio: Path,
        *,
        model: str,
        language: str,
        initial_prompt: str,
        word_timestamps: bool,
    ) -> Transcription:
        return await asyncio.to_thread(
            self._transcribe,
            audio,
            model,
            language,
            initial_prompt,
            word_timestamps,
        )

    def _transcribe(
        self,
        audio: Path,
        model: str,
        language: str,
        initial_prompt: str,
        word_timestamps: bool,
    ) -> Transcription:
        segments, _info = self._model(model).transcribe(  # type: ignore[attr-defined]
            load_wav_samples(audio),
            language=language,
            initial_prompt=initial_prompt or None,
            word_timestamps=word_timestamps,
            # Без этого medium иногда «съедает» первые 8–10 секунд речи:
            # модель опирается на собственный предыдущий (иногда пустой)
            # текст и пропускает начало. Для коротких клипов контекст не нужен.
            condition_on_previous_text=False,
        )
        words: list[Word] = []
        quality: list[SegmentQuality] = []
        for segment in segments:
            quality.append(
                SegmentQuality(
                    start=float(segment.start),
                    end=float(segment.end),
                    avg_logprob=_optional_float(segment.avg_logprob),
                    no_speech_prob=_optional_float(segment.no_speech_prob),
                )
            )
            for word in getattr(segment, "words", None) or ():
                text = str(word.word).strip()
                if text:
                    words.append(Word(float(word.start), float(word.end), text))
        return Transcription(words=tuple(words), segments=tuple(quality))

    async def detect_language(self, audio: Path) -> tuple[str, float] | None:
        """Full-audio Whisper confirmation of the pre-moderation guess (S6-01)."""

        return await asyncio.to_thread(self._detect_language, audio)

    def _detect_language(self, audio: Path) -> tuple[str, float]:
        samples = load_wav_samples(audio)
        language, probability, _ = self._model(self.config.model).detect_language(  # type: ignore[attr-defined]
            samples
        )
        return str(language), float(probability)


def _optional_float(value: object) -> float | None:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def load_wav_samples(audio: Path) -> np.ndarray:
    """Decode the extracted WAV into float32 samples whisper can consume.

    faster-whisper would normally decode the file itself through PyAV, but
    PyAV 19 dropped the `metadata_errors` argument that every faster-whisper
    release up to 1.2.x still passes, so any path input raises TypeError.
    Handing over samples keeps the working audio decode path.
    """
    import numpy as np

    try:
        with wave.open(str(audio), "rb") as stream:
            rate = stream.getframerate()
            channels = stream.getnchannels()
            width = stream.getsampwidth()
            frames = stream.readframes(stream.getnframes())
    except (OSError, EOFError, wave.Error) as exc:
        raise TranscriptionError(f"cannot read WAV {audio}: {exc}") from exc
    if rate != WHISPER_SAMPLE_RATE:
        raise TranscriptionError(
            f"WAV {audio} is {rate} Hz, whisper needs {WHISPER_SAMPLE_RATE} Hz"
        )
    if channels != 1 or width != 2:
        raise TranscriptionError(f"WAV {audio} is {channels}ch/{width * 8}bit, expected 1ch/16bit")
    if not frames:
        raise TranscriptionError(f"WAV {audio} has no samples")
    return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0


def wav_duration(audio: Path) -> float:
    try:
        with wave.open(str(audio), "rb") as stream:
            frames = stream.getnframes()
            rate = stream.getframerate()
    except (OSError, EOFError, wave.Error) as exc:
        raise TranscriptionError(f"cannot read WAV {audio}: {exc}") from exc
    if rate <= 0:
        raise TranscriptionError(f"WAV {audio} has an invalid sample rate")
    return frames / rate


def speech_duration(words: tuple[Word, ...] | list[Word]) -> float:
    return sum(max(0.0, word.end - word.start) for word in words)


def leading_energy_db(audio: Path, until: float) -> float | None:
    """RMS level (dBFS) of the audio before `until`; `None` when unreadable.

    Used to tell a genuinely silent intro from a lost first ASR segment: the
    former is fine, the latter must trigger a second decoding attempt.
    """
    if until <= 0:
        return None
    try:
        with wave.open(str(audio), "rb") as stream:
            rate = stream.getframerate()
            width = stream.getsampwidth()
            raw = stream.readframes(int(until * rate))
    except (OSError, EOFError, wave.Error):
        return None
    if not raw or width != 2:
        return None

    import numpy as np

    data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if data.size == 0:
        return None
    rms = float(np.sqrt(np.mean(np.square(data))))
    return 20.0 * math.log10(rms) if rms > 0 else -120.0


def starts_late(audio: Path, words: tuple[Word, ...] | list[Word]) -> bool:
    """True when speech seems to exist before the first recognised word."""
    if not words:
        return False
    first_start = words[0].start
    if first_start < LEADING_GAP_SECONDS:
        return False
    level = leading_energy_db(audio, first_start)
    return level is not None and level > LEADING_ENERGY_DB


def covers_audio(words: tuple[Word, ...] | list[Word], duration: float) -> bool:
    """True when words span the clip from the start to the very end."""
    if not words or duration <= 0:
        return False
    return (
        words[0].start <= COVERAGE_EDGE_SECONDS
        and words[-1].end >= duration - COVERAGE_EDGE_SECONDS
    )


def fallback_reasons(
    transcription: Transcription,
    audio_duration: float,
) -> list[str]:
    """Reasons to retry with the fallback model, empty when quality is fine."""
    reasons: list[str] = []
    words = transcription.words
    if len(words) < FALLBACK_MIN_WORDS:
        reasons.append("too_few_words")

    segments = transcription.segments
    if segments:
        with_logprob = [s for s in segments if s.avg_logprob is not None]
        if with_logprob:
            bad = sum(1 for s in with_logprob if s.avg_logprob < FALLBACK_MAX_AVG_LOGPROB)
            if bad / len(with_logprob) > FALLBACK_MAX_BAD_SEGMENT_RATIO:
                reasons.append("low_avg_logprob")
        with_no_speech = [s for s in segments if s.no_speech_prob is not None]
        if with_no_speech:
            silent = sum(1 for s in with_no_speech if s.no_speech_prob > FALLBACK_MAX_NO_SPEECH)
            if silent / len(with_no_speech) > FALLBACK_MAX_BAD_SEGMENT_RATIO:
                reasons.append("high_no_speech_prob")

    if audio_duration > 0 and speech_duration(words) < FALLBACK_MIN_SPEECH_RATIO * audio_duration:
        reasons.append("too_little_speech")
    return reasons


def apply_glossary(words: list[Word], glossary: dict[str, str]) -> list[Word]:
    """Replace glossary terms in word text without touching timestamps."""
    if not glossary:
        return words
    lookup = {key.casefold(): value for key, value in glossary.items() if key}
    if not lookup:
        return words
    pattern = re.compile(
        "|".join(re.escape(key) for key in sorted(lookup, key=len, reverse=True)),
        re.IGNORECASE,
    )

    def replace(match: re.Match[str]) -> str:
        return lookup.get(match.group(0).casefold(), match.group(0))

    return [Word(word.start, word.end, pattern.sub(replace, word.text)) for word in words]


def words_to_json(words: list[Word]) -> str:
    return json.dumps(
        [{"start": word.start, "end": word.end, "text": word.text} for word in words],
        ensure_ascii=False,
    )


def words_from_json(payload: str) -> list[Word]:
    try:
        raw = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise TranscriptionError(f"stored transcript is not valid JSON: {exc}") from exc
    if not isinstance(raw, list):
        raise TranscriptionError("stored transcript must be a list of words")
    words: list[Word] = []
    for item in raw:
        if not isinstance(item, dict):
            raise TranscriptionError("stored transcript word must be an object")
        try:
            words.append(
                Word(
                    start=float(item["start"]),
                    end=float(item["end"]),
                    text=str(item["text"]),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise TranscriptionError(f"stored transcript word is invalid: {exc}") from exc
    return words


def build_provider(config: TranscribeConfig) -> TranscriptionProvider:
    if config.provider != "faster-whisper":
        raise ValueError(f"unsupported transcribe provider: {config.provider}")
    return FasterWhisperProvider(config)


class Transcriber:
    """`transcribe(audio) -> words[]` with one deterministic fallback attempt."""

    def __init__(
        self,
        config: TranscribeConfig,
        *,
        provider: TranscriptionProvider | None = None,
    ) -> None:
        self.config = config
        self.provider = provider or build_provider(config)
        self._logger = logging.getLogger(__name__)

    async def transcribe(self, audio: Path, *, language: str | None = None) -> list[Word]:
        """`language` overrides the config default for this clip only (S6-01)."""

        started = time.monotonic()
        duration = wav_duration(audio)
        transcription = await self._run(audio, self.config.model, language)
        reasons = fallback_reasons(transcription, duration)
        late_start = starts_late(audio, transcription.words)
        if not reasons and not late_start:
            words = apply_glossary(list(transcription.words), self.config.glossary)
            self._log_success(audio, self.config.model, words, started)
            return words

        fallback_model = self.config.fallback_model
        self._logger.warning(
            "transcribe_fallback",
            extra={
                "event": "transcribe_fallback",
                "stage": "transcribing",
                "path": str(audio),
                "from_model": self.config.model,
                "to_model": fallback_model,
                "reasons": [*reasons, *(["late_start"] if late_start else [])],
            },
        )
        if fallback_model == self.config.model:
            if reasons:
                raise TranscriptionError(
                    f"transcription quality too low and fallback model is the same: "
                    f"{', '.join(reasons)}"
                )
            # Потерянное начало — повод перепроверить, но не повод терять клип.
            words = apply_glossary(list(transcription.words), self.config.glossary)
            self._log_late_start(audio, self.config.model, words)
            self._log_success(audio, self.config.model, words, started)
            return words

        transcription = await self._run(audio, fallback_model, language)
        reasons = fallback_reasons(transcription, duration)
        if reasons:
            # `no_speech_prob` врёт на клипах с громким игровым звуком: whisper
            # помечает живую речь как тишину. Если транскрипт реально покрывает
            # ролик от начала до конца, такую претензию игнорируем, иначе
            # хороший результат выбрасывается и клип уходит в `failed`.
            if set(reasons) == {"high_no_speech_prob"} and covers_audio(
                transcription.words, duration
            ):
                self._logger.warning(
                    "transcribe_no_speech_ignored",
                    extra={
                        "event": "transcribe_no_speech_ignored",
                        "stage": "transcribing",
                        "path": str(audio),
                        "model": fallback_model,
                        "words": len(transcription.words),
                    },
                )
            else:
                raise TranscriptionError(
                    f"transcription quality too low after fallback: {', '.join(reasons)}"
                )
        words = apply_glossary(list(transcription.words), self.config.glossary)
        if starts_late(audio, transcription.words):
            self._log_late_start(audio, fallback_model, words)
        self._log_success(audio, fallback_model, words, started)
        return words

    def _log_late_start(self, audio: Path, model: str, words: list[Word]) -> None:
        """Warn when both models left the beginning of the clip untranscribed."""
        self._logger.warning(
            "transcribe_late_start",
            extra={
                "event": "transcribe_late_start",
                "stage": "transcribing",
                "path": str(audio),
                "model": model,
                "first_word_start": words[0].start if words else None,
            },
        )

    async def _run(self, audio: Path, model: str, language: str | None = None) -> Transcription:
        try:
            return await self.provider.transcribe(
                audio,
                model=model,
                language=language or self.config.language,
                initial_prompt=self.config.initial_prompt,
                word_timestamps=self.config.word_timestamps,
            )
        except TranscriptionError:
            raise
        except Exception as exc:
            raise TranscriptionError(
                f"{model} failed on {audio.name}: {str(exc) or exc.__class__.__name__}"
            ) from exc

    async def detect_language(self, audio: Path) -> tuple[str, float] | None:
        """Optional provider capability; stubs may not implement it."""

        detector = getattr(self.provider, "detect_language", None)
        if detector is None:
            return None
        detected = await detector(audio)
        if not detected:
            return None
        return str(detected[0]), float(detected[1])

    def _log_success(
        self,
        audio: Path,
        model: str,
        words: list[Word],
        started: float,
    ) -> None:
        self._logger.info(
            "transcribe_succeeded",
            extra={
                "event": "transcribe_succeeded",
                "stage": "transcribing",
                "path": str(audio),
                "model": model,
                "words": len(words),
                "duration_ms": round((time.monotonic() - started) * 1000),
            },
        )


class TranscribeStep:
    """Worker step: `transcribing` -> audio + ASR -> stored transcript -> `rendering`."""

    def __init__(
        self,
        repository: ClipRepository,
        extractor: AudioExtractor,
        transcriber: Transcriber,
        *,
        audio_directory: str | Path,
        downloads_directory: str | Path,
        dubbing: DubbingConfig | None = None,
    ) -> None:
        self.repository = repository
        self.extractor = extractor
        self.transcriber = transcriber
        self.audio_directory = Path(audio_directory)
        self.downloads_directory = Path(downloads_directory)
        self.dubbing = dubbing
        self._logger = logging.getLogger(__name__)

    async def __call__(self, clip_id: str) -> None:
        started = time.monotonic()
        clip = await self.repository.get_clip(clip_id)
        if clip is None:
            raise TranscriptionError(f"clip {clip_id} not found")
        if clip.status is not ClipStatus.TRANSCRIBING:
            raise TranscriptionError(
                f"clip {clip_id} is in {clip.status.value}, expected transcribing"
            )

        stored = await self.repository.load_transcript(clip_id)
        if stored is not None:
            words = words_from_json(stored)
            self._log(clip_id, "transcribe_reused", started, words=len(words))
        else:
            audio = await self._ensure_audio(clip_id)
            # Язык клипа уже подтверждён по короткому фрагменту до модерации;
            # жёсткий `"ru"` из конфига больше не навязывается EN-клипам.
            expected = (clip.language or "").casefold().split("-", 1)[0]
            words = await self.transcriber.transcribe(audio, language=expected or None)
            if expected in {"ru", "en"}:
                detected = await self.transcriber.detect_language(audio)
                if detected is not None:
                    actual = detected[0].casefold().split("-", 1)[0]
                    if actual != expected:
                        self._logger.error(
                            "transcribe_language_mismatch",
                            extra={
                                "event": "transcribe_language_mismatch",
                                "stage": "transcribing",
                                "clip_id": clip_id,
                                "expected": expected,
                                "detected": actual,
                                "probability": round(detected[1], 3),
                            },
                        )
                        # Дубляж строится только на подтверждённом языке.
                        await self.repository.transition(clip_id, ClipStatus.FAILED)
                        return
            await self.repository.save_transcript(clip_id, words_to_json(words))
            self._log(clip_id, "transcribe_stored", started, words=len(words))

        needs_dubbing = (
            self.dubbing is not None
            and self.dubbing.enabled
            and expected in self.dubbing.source_languages
            and expected != self.dubbing.target_language
        )
        await self.repository.transition(
            clip_id,
            ClipStatus.DUBBING if needs_dubbing else ClipStatus.RENDERING,
        )

    async def _ensure_audio(self, clip_id: str) -> Path:
        destination = audio_path(self.audio_directory, clip_id)
        if destination.is_file() and destination.stat().st_size > 44:
            return destination
        source = self.downloads_directory / clip_id / SOURCE_FILENAME
        if not source.is_file():
            raise AudioError(f"source video is missing for clip {clip_id}")
        return await self.extractor.extract(source, destination)

    def _log(self, clip_id: str, event: str, started: float, **extra: object) -> None:
        self._logger.info(
            event,
            extra={
                "event": event,
                "clip_id": clip_id,
                "stage": "transcribing",
                "duration_ms": round((time.monotonic() - started) * 1000),
                **extra,
            },
        )
