from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from shorteditor.core.config import AudioConfig, DownloadConfig, LanguageDetectionConfig
from shorteditor.parser.twitch import TwitchClip
from shorteditor.pipeline.download import CommandResult, CommandRunner, run_command

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LanguageGuess:
    language: str
    probability: float


class LanguageDetector(Protocol):
    config: LanguageDetectionConfig

    async def detect(self, clip: TwitchClip) -> LanguageGuess | None: ...


class AudioLanguageDetector:
    """Detect speech language from a short middle segment of the clip.

    `yt-dlp` resolves the direct media URL without downloading the whole clip;
    `ffmpeg` pulls only a WAV segment from the middle, then faster-whisper's
    tiny model classifies it. Any failure is non-fatal: the clip keeps the
    already-applied title/keyword decision.
    """

    def __init__(
        self,
        config: LanguageDetectionConfig,
        download_config: DownloadConfig,
        audio_config: AudioConfig,
        *,
        workdir: str | Path = "data/language_checks",
        runner: CommandRunner = run_command,
    ) -> None:
        self.config = config
        self.download_config = download_config
        self.audio_config = audio_config
        self.workdir = Path(workdir)
        self._runner = runner
        self._model: Any = None

    async def detect(self, clip: TwitchClip) -> LanguageGuess | None:
        if not self.config.enabled:
            return None
        try:
            media_url = await self._media_url(clip.url)
        except Exception as exc:  # noqa: BLE001 - detection must never block moderation
            logger.warning(
                "language_media_url_error",
                extra={
                    "event": "language_media_url_error",
                    "clip_id": clip.id,
                    "error": str(exc),
                },
            )
            return None
        if media_url is None:
            return None

        seconds = self.config.segment_seconds
        duration = clip.duration if clip.duration > 0 else float(seconds)
        start = max(0.0, (duration - seconds) / 2)
        target = self.workdir / f"{clip.id}.wav"
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            result = await self._runner(
                [
                    self.audio_config.ffmpeg_binary,
                    "-y",
                    "-v",
                    "error",
                    "-ss",
                    f"{start:.2f}",
                    "-i",
                    media_url,
                    "-t",
                    str(seconds),
                    "-vn",
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    "-f",
                    "wav",
                    str(target),
                ],
                self.config.timeout_seconds,
            )
            if result.returncode != 0:
                detail = result.stderr.strip() or result.stdout.strip() or "no output"
                logger.warning(
                    "language_segment_extract_failed",
                    extra={
                        "event": "language_segment_extract_failed",
                        "clip_id": clip.id,
                        "error": detail[:300],
                    },
                )
                return None
            from shorteditor.pipeline.transcribe import load_wav_samples

            samples = load_wav_samples(target)
        except Exception as exc:  # noqa: BLE001 - detection must never block moderation
            logger.warning(
                "language_segment_failed",
                extra={
                    "event": "language_segment_failed",
                    "clip_id": clip.id,
                    "error": str(exc),
                },
            )
            return None
        finally:
            target.unlink(missing_ok=True)

        try:
            guess = await asyncio.to_thread(self._classify, samples)
        except Exception as exc:  # noqa: BLE001 - missing model/runtime is non-fatal
            logger.warning(
                "language_detection_failed",
                extra={
                    "event": "language_detection_failed",
                    "clip_id": clip.id,
                    "error": str(exc),
                },
            )
            return None
        return guess

    async def _media_url(self, url: str) -> str | None:
        result: CommandResult = await self._runner(
            [
                self.download_config.yt_dlp_binary,
                "-g",
                "--no-playlist",
                "-f",
                "bestaudio/best",
                url,
            ],
            self.config.timeout_seconds,
        )
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "no output"
            logger.warning(
                "language_media_url_failed",
                extra={"event": "language_media_url_failed", "error": detail[:300]},
            )
            return None
        return next(
            (
                line.strip()
                for line in result.stdout.splitlines()
                if line.strip().startswith(("http://", "https://"))
            ),
            None,
        )

    def _classify(self, samples: Any) -> LanguageGuess:
        if self._model is None:
            from faster_whisper import WhisperModel

            self._model = WhisperModel(
                self.config.model,
                device="cpu",
                compute_type="int8",
            )
        detection = self._model.detect_language(samples)
        return LanguageGuess(str(detection[0]), float(detection[1]))
