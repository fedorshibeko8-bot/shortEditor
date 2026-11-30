from __future__ import annotations

import logging
import struct
import time
from pathlib import Path

from shorteditor.core.config import AudioConfig
from shorteditor.pipeline.download import CommandRunner, run_command

AUDIO_FILENAME = "audio.wav"
SAMPLE_RATE = 16_000
CHANNELS = 1
SAMPLE_WIDTH = 2


class AudioError(RuntimeError):
    """Audio could not be extracted or the resulting WAV is not valid."""


def audio_path(directory: str | Path, clip_id: str) -> Path:
    """Deterministic location of the extracted track for a clip."""
    return Path(directory) / clip_id / AUDIO_FILENAME


class FfmpegAudioExtractor:
    """`source.mp4` -> 16 kHz mono PCM WAV, behind a replaceable interface."""

    def __init__(
        self,
        config: AudioConfig,
        *,
        runner: CommandRunner = run_command,
    ) -> None:
        self.config = config
        self._runner = runner
        self._logger = logging.getLogger(__name__)

    def build_command(self, source: Path, destination: Path) -> list[str]:
        return [
            self.config.ffmpeg_binary,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-i",
            str(source),
            "-vn",
            "-ac",
            str(CHANNELS),
            "-ar",
            str(SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            str(destination),
        ]

    async def extract(self, source: Path, destination: Path) -> Path:
        """Extract the audio track; a broken result is removed and reported."""
        started = time.monotonic()
        if not source.is_file() or source.stat().st_size == 0:
            raise AudioError(f"source video is missing or empty: {source}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            result = await self._runner(
                self.build_command(source, destination),
                self.config.timeout_seconds,
            )
            if result.returncode != 0:
                detail = result.stderr.strip() or result.stdout.strip() or "no output"
                raise AudioError(
                    f"ffmpeg exited with code {result.returncode}: {detail[:500]}"
                )
            self._validate(destination)
        except Exception:
            destination.unlink(missing_ok=True)
            self._logger.error(
                "audio_extract_failed",
                extra={
                    "event": "audio_extract_failed",
                    "stage": "transcribing",
                    "path": str(destination),
                    "duration_ms": round((time.monotonic() - started) * 1000),
                },
            )
            raise
        self._logger.info(
            "audio_extract_succeeded",
            extra={
                "event": "audio_extract_succeeded",
                "stage": "transcribing",
                "path": str(destination),
                "size_bytes": destination.stat().st_size,
                "duration_ms": round((time.monotonic() - started) * 1000),
            },
        )
        return destination

    def _validate(self, destination: Path) -> None:
        if not destination.is_file() or destination.stat().st_size <= 44:
            raise AudioError(f"ffmpeg produced no audio at {destination}")
        header = destination.read_bytes()[:44]
        if header[:4] != b"RIFF" or header[8:12] != b"WAVE":
            raise AudioError(f"{destination.name} is not a RIFF/WAVE file")
        channels, sample_rate = struct.unpack("<HI", header[22:28])
        if channels != CHANNELS or sample_rate != SAMPLE_RATE:
            raise AudioError(
                f"{destination.name} is {channels}ch/{sample_rate}Hz, "
                f"expected {CHANNELS}ch/{SAMPLE_RATE}Hz"
            )
