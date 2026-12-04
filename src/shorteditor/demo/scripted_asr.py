from __future__ import annotations

from pathlib import Path

from shorteditor.pipeline.transcribe import (
    SegmentQuality,
    Transcription,
    Word,
    wav_duration,
)

# Russian text long enough to pass the quality gates of `Transcriber`
# (>= 5 words, speech duration close to the audio length).
DEFAULT_DEMO_TEXT = (
    "Это тестовый клип для проверки конвейера. "
    "Субтитры, вертикальный кадр и размытый фон собираются без нейросети."
)


def build_words(text: str, duration_sec: float) -> list[Word]:
    """Spread `text` evenly across `duration_sec`, keeping every word timed."""
    tokens = text.split()
    if not tokens:
        raise ValueError("demo transcript text must not be empty")
    if duration_sec <= 0:
        raise ValueError("duration must be positive")
    step = duration_sec / len(tokens)
    return [
        Word(start=index * step, end=(index + 1) * step, text=token)
        for index, token in enumerate(tokens)
    ]


class ScriptedProvider:
    """ASR stub: returns a fixed text timed over the real audio duration.

    It implements the same protocol as `FasterWhisperProvider`, so the demo runs
    the real `Transcriber` (quality gates, glossary, fallback) and the real
    `TranscribeStep` (audio extraction, storage, status transition).
    """

    def __init__(self, text: str = DEFAULT_DEMO_TEXT) -> None:
        self.text = text

    async def transcribe(
        self,
        audio: Path,
        *,
        model: str,
        language: str,
        initial_prompt: str,
        word_timestamps: bool,
    ) -> Transcription:
        duration = wav_duration(audio)
        return Transcription(
            words=tuple(build_words(self.text, duration)),
            segments=(SegmentQuality(start=0.0, end=duration),),
        )
