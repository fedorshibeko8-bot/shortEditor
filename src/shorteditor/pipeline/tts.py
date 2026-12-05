"""Segmented text-to-speech behind a replaceable provider interface (SPEC-DUBBING §6).

Yandex SpeechKit is primary, edge-tts is the free fallback, Silero is an opt-in
offline provider. Every provider returns a real file plus the duration measured
with ffprobe; retries and provider fallback live in :class:`TtsService`, not in
the pipeline step that assembles the dub track.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import statistics
import struct
import time
import wave
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from shorteditor.core.config import DubbingConfig, DubbingTtsConfig
from shorteditor.pipeline.download import CommandResult, CommandRunner, run_command

logger = logging.getLogger(__name__)

YANDEX_TTS_URL = "https://tts.api.cloud.yandex.net/speech/v1/tts:synthesize"
ELEVENLABS_TTS_URL = "https://api.elevenlabs.io/v1/text-to-speech"
F0_MIN_HZ = 80
F0_MAX_HZ = 300
MIN_VOICED_SEGMENTS = 2
F0_SPREAD_HZ = 40


class TtsError(RuntimeError):
    """Synthesis failed on every configured provider."""


@dataclass(frozen=True, slots=True)
class SynthesizedAudio:
    path: Path
    duration_sec: float


@dataclass(frozen=True, slots=True)
class SynthesizedSegment:
    start: float
    end: float
    text: str
    audio: SynthesizedAudio
    provider: str
    voice: str


@dataclass(frozen=True, slots=True)
class GenderDecision:
    gender: str
    f0_hz: float | None
    uncertain: bool
    source: str


class TimedText(Protocol):
    start: float
    end: float
    text: str


class SpeechSynthesizer(Protocol):
    @property
    def name(self) -> str: ...

    async def synthesize(
        self,
        text: str,
        *,
        voice: str,
        language: str = "ru",
        speed: float = 1.0,
    ) -> SynthesizedAudio: ...


async def probe_duration(
    path: Path,
    config: DubbingTtsConfig,
    runner: CommandRunner = run_command,
) -> float:
    """Measure the produced file with ffprobe; a bogus file is an error."""
    result: CommandResult = await runner(
        [
            config.ffprobe_binary,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        config.timeout_seconds,
    )
    if result.returncode != 0:
        raise TtsError(f"ffprobe failed for {path.name}: {result.stderr.strip()[:200]}")
    try:
        duration = float(result.stdout.strip())
    except ValueError as exc:
        raise TtsError(f"ffprobe returned no duration for {path.name}") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise TtsError(f"ffprobe returned an invalid duration for {path.name}: {duration}")
    return duration


class _FileProvider:
    """Common cache path and file validation for all providers."""

    name = "base"
    suffix = ".wav"

    def __init__(
        self,
        config: DubbingTtsConfig,
        cache_dir: str | Path,
        *,
        runner: CommandRunner = run_command,
    ) -> None:
        self.config = config
        self.cache_dir = Path(cache_dir)
        self._runner = runner

    def _path(self, text: str, voice: str, language: str, speed: float) -> Path:
        raw = "\x1e".join((self.name, language, voice, f"{speed:.3f}", text))
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
        return self.cache_dir / f"{digest}{self.suffix}"

    async def _finish(self, path: Path) -> SynthesizedAudio:
        if not path.is_file() or path.stat().st_size <= 44:
            path.unlink(missing_ok=True)
            raise TtsError(f"{self.name} produced an empty audio file")
        duration = await probe_duration(path, self.config, self._runner)
        return SynthesizedAudio(path=path, duration_sec=duration)


class YandexSpeechSynthesizer(_FileProvider):
    """SpeechKit v1 synthesis; the API key is read from the environment only."""

    name = "yandex"

    def __init__(
        self,
        config: DubbingTtsConfig,
        cache_dir: str | Path,
        *,
        env: Mapping[str, str] | None = None,
        runner: CommandRunner = run_command,
    ) -> None:
        super().__init__(config, cache_dir, runner=runner)
        self._env: Mapping[str, str] = os.environ if env is None else env

    @property
    def configured(self) -> bool:
        return bool(self._env.get("YANDEX_TTS_API_KEY"))

    def _request(self, text: str, voice: str, language: str, speed: float) -> bytes:
        key = self._env.get("YANDEX_TTS_API_KEY")
        if not key:
            raise TtsError("YANDEX_TTS_API_KEY is not set")
        body = urlencode(
            {
                "text": text,
                "lang": language,
                "voice": voice,
                "speed": speed,
                "format": "wav",
                "sampleRate": self.config.sample_rate,
            }
        ).encode("utf-8")
        request = Request(
            YANDEX_TTS_URL,
            data=body,
            headers={
                "Authorization": f"Api-Key {key}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        try:
            with urlopen(request, timeout=self.config.timeout_seconds) as response:
                return response.read()
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            raise TtsError(f"Yandex SpeechKit request failed: {exc}") from exc

    async def synthesize(
        self,
        text: str,
        *,
        voice: str,
        language: str = "ru",
        speed: float = 1.0,
    ) -> SynthesizedAudio:
        path = self._path(text, voice, language, speed)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = await asyncio.to_thread(self._request, text, voice, language, speed)
        if not data:
            raise TtsError("Yandex SpeechKit returned no audio")
        path.write_bytes(data)
        return await self._finish(path)


class EdgeSpeechSynthesizer(_FileProvider):
    """edge-tts fallback. The unofficial service needs no credentials."""

    name = "edge"

    async def synthesize(
        self,
        text: str,
        *,
        voice: str,
        language: str = "ru",
        speed: float = 1.0,
    ) -> SynthesizedAudio:
        try:
            import edge_tts
        except ImportError as exc:  # pragma: no cover - depends on optional extras
            raise TtsError("edge-tts fallback needs `pip install .[dubbing]`") from exc
        path = self._path(text, voice, language, speed)
        path.parent.mkdir(parents=True, exist_ok=True)
        rate = f"{(speed - 1.0) * 100:+.0f}%"
        try:
            await asyncio.wait_for(
                edge_tts.Communicate(text, voice, rate=rate).save(str(path)),
                timeout=self.config.timeout_seconds,
            )
        except Exception as exc:
            path.unlink(missing_ok=True)
            raise TtsError(f"edge-tts failed: {exc}") from exc
        return await self._finish(path)


class SileroSpeechSynthesizer(_FileProvider):
    """Offline MIT model `v5_cis_base_nostress`; only constructed when enabled."""

    name = "silero"

    def __init__(
        self,
        config: DubbingTtsConfig,
        cache_dir: str | Path,
        *,
        runner: CommandRunner = run_command,
    ) -> None:
        super().__init__(config, cache_dir, runner=runner)
        self._model: object | None = None

    def _load(self) -> object:
        if self._model is not None:
            return self._model
        try:
            import torch
        except ImportError as exc:  # pragma: no cover - depends on optional extras
            raise TtsError("Silero offline TTS needs torch (`pip install .[dubbing]`)") from exc
        try:
            self._model = torch.hub.load(
                "snakers4/silero-models",
                "silero_tts",
                language="ru",
                model="v5_cis_base_nostress",
            )
        except Exception as exc:
            raise TtsError(f"Silero model could not be loaded: {exc}") from exc
        return self._model

    def _write(self, text: str, voice: str, path: Path) -> None:
        model = self._load()
        try:
            model.save_wav(  # type: ignore[attr-defined]
                text=text,
                speaker=voice,
                sample_rate=self.config.sample_rate,
                audio_path=str(path),
            )
        except Exception as exc:
            raise TtsError(f"Silero synthesis failed: {exc}") from exc

    async def synthesize(
        self,
        text: str,
        *,
        voice: str,
        language: str = "ru",
        speed: float = 1.0,
    ) -> SynthesizedAudio:
        if language != "ru":
            raise TtsError(f"Silero offline model is Russian-only, got {language}")
        if speed != 1.0:
            raise TtsError("Silero offline model does not support speed changes")
        path = self._path(text, voice, language, speed)
        path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(self._write, text, voice, path)
        return await self._finish(path)


class ElevenLabsSpeechSynthesizer(_FileProvider):
    """Optional paid provider; voice IDs come from config, key from `.env`."""

    name = "elevenlabs"
    suffix = ".mp3"

    def __init__(
        self,
        config: DubbingTtsConfig,
        cache_dir: str | Path,
        *,
        env: Mapping[str, str] | None = None,
        runner: CommandRunner = run_command,
    ) -> None:
        super().__init__(config, cache_dir, runner=runner)
        self._env: Mapping[str, str] = os.environ if env is None else env

    def _request(self, text: str, voice: str) -> bytes:
        key = self._env.get("ELEVENLABS_API_KEY")
        if not key:
            raise TtsError("ELEVENLABS_API_KEY is not set")
        request = Request(
            f"{ELEVENLABS_TTS_URL}/{voice}",
            data=json.dumps({"text": text, "model_id": "eleven_multilingual_v2"}).encode("utf-8"),
            headers={"xi-api-key": key, "Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=self.config.timeout_seconds) as response:
                return response.read()
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            raise TtsError(f"ElevenLabs request failed: {exc}") from exc

    async def synthesize(
        self,
        text: str,
        *,
        voice: str,
        language: str = "ru",
        speed: float = 1.0,
    ) -> SynthesizedAudio:
        path = self._path(text, voice, language, speed)
        path.parent.mkdir(parents=True, exist_ok=True)
        mp3 = await asyncio.to_thread(self._request, text, voice)
        if not mp3:
            raise TtsError("ElevenLabs returned no audio")
        path.write_bytes(mp3)
        return await self._finish(path)


def voice_for(config: DubbingConfig, provider: str, gender: str) -> str:
    """Config-driven voice selection; the primary and fallback IDs differ."""
    female = gender == "female"
    if provider == config.tts.provider:
        return config.tts.voice_female if female else config.tts.voice_male
    return config.tts.fallback_voice_female if female else config.tts.fallback_voice_male


def _wav_samples(path: Path) -> tuple[list[int], int]:
    try:
        with wave.open(str(path), "rb") as wav:
            if wav.getnchannels() != 1 or wav.getsampwidth() != 2:
                return [], 0
            rate = wav.getframerate()
            raw = wav.readframes(wav.getnframes())
    except (OSError, EOFError, wave.Error):
        return [], 0
    return list(struct.unpack(f"<{len(raw) // 2}h", raw)), rate


def _frame_f0(frame: Sequence[int], rate: int) -> float | None:
    """Autocorrelation pitch estimate for one short frame of mono PCM."""
    min_lag = max(2, int(rate / F0_MAX_HZ))
    max_lag = min(int(rate / F0_MIN_HZ), len(frame) - 2)
    if max_lag <= min_lag:
        return None
    energy = sum(value * value for value in frame) / len(frame)
    if energy < 25:
        return None
    best_lag = 0
    best_diff = math.inf
    for lag in range(min_lag, max_lag + 1):
        diff = sum(
            (frame[index] - frame[index + lag]) ** 2 for index in range(len(frame) - lag)
        ) / (len(frame) - lag)
        if diff < best_diff:
            best_diff, best_lag = diff, lag
    if best_lag == 0 or best_diff / energy > 0.35:
        return None
    return rate / best_lag


def estimate_f0(path: Path) -> float | None:
    """Median pitch over voiced frames of one WAV file."""
    samples, rate = _wav_samples(path)
    if not samples or rate <= 0:
        return None
    frame_size = max(256, int(rate * 0.04))
    hop = max(128, int(rate * 0.02))
    values = [
        value
        for start in range(0, len(samples) - frame_size, hop)
        if (value := _frame_f0(samples[start : start + frame_size], rate)) is not None
    ]
    return statistics.median(values) if values else None


def detect_gender(
    config: DubbingConfig,
    channel_login: str,
    audio_paths: Sequence[Path],
) -> GenderDecision:
    """Override → median F0 over several segments → male with a warning."""
    override = config.voice.overrides.get(channel_login)
    if override:
        return GenderDecision(override, None, False, "override")
    if config.voice.gender_detection in {"male", "female"}:
        return GenderDecision(config.voice.gender_detection, None, False, "config")

    values = [value for path in audio_paths if (value := estimate_f0(path)) is not None]
    if len(values) < MIN_VOICED_SEGMENTS:
        return GenderDecision("male", None, True, "f0")
    f0 = statistics.median(values)
    spread = statistics.median(abs(value - f0) for value in values)
    uncertain = spread > F0_SPREAD_HZ
    return GenderDecision(
        "male" if f0 < config.voice.f0_threshold_hz else "female",
        f0,
        uncertain,
        "f0",
    )


class TtsService:
    """Provider fallback, retries and segment-wise synthesis."""

    def __init__(
        self,
        config: DubbingConfig,
        *,
        clip_id: str,
        cache_root: str | Path = "data/dubbing",
        providers: Sequence[tuple[str, SpeechSynthesizer]] | None = None,
        env: Mapping[str, str] | None = None,
        runner: CommandRunner = run_command,
        attempts: int | None = None,
        sleep: object = asyncio.sleep,
    ) -> None:
        self.config = config
        self.clip_id = clip_id
        self.cache_dir = Path(cache_root) / clip_id / "tts"
        self.attempts = attempts if attempts is not None else config.retries
        self._sleep = sleep
        self.providers = list(providers) if providers is not None else self._build(env, runner)

    def _build(
        self,
        env: Mapping[str, str] | None,
        runner: CommandRunner,
    ) -> list[tuple[str, SpeechSynthesizer]]:
        names = [self.config.tts.provider]
        if self.config.tts.fallback_provider != self.config.tts.provider:
            names.append(self.config.tts.fallback_provider)
        built: list[tuple[str, SpeechSynthesizer]] = []
        for name in names:
            if name == "yandex":
                provider = YandexSpeechSynthesizer(
                    self.config.tts, self.cache_dir, env=env, runner=runner
                )
                if not provider.configured:
                    logger.warning(
                        "tts_provider_skipped",
                        extra={
                            "event": "tts_provider_skipped",
                            "stage": "dubbing",
                            "clip_id": self.clip_id,
                            "provider": name,
                            "reason": "yandex_key_missing",
                        },
                    )
                    continue
            elif name == "edge":
                provider = EdgeSpeechSynthesizer(self.config.tts, self.cache_dir, runner=runner)
            elif name == "silero":
                provider = SileroSpeechSynthesizer(self.config.tts, self.cache_dir, runner=runner)
            elif name == "elevenlabs":
                provider = ElevenLabsSpeechSynthesizer(
                    self.config.tts, self.cache_dir, env=env, runner=runner
                )
            else:  # pragma: no cover - Pydantic rejects unknown providers
                continue
            built.append((name, provider))
        return built

    async def synthesize(
        self,
        text: str,
        *,
        gender: str = "male",
        language: str | None = None,
        speed: float | None = None,
        voice: str | None = None,
    ) -> tuple[SynthesizedAudio, str, str]:
        """Return audio, the provider that produced it and the voice used."""
        started = time.monotonic()
        language = language or self.config.target_language
        speed = self.config.tts.speed if speed is None else speed
        if not text.strip():
            raise TtsError("cannot synthesize an empty segment")
        if not self.providers:
            raise TtsError("no TTS provider is configured with usable credentials")

        errors: list[str] = []
        for name, provider in self.providers:
            chosen_voice = voice or voice_for(self.config, name, gender)
            for attempt in range(1, self.attempts + 1):
                try:
                    audio = await asyncio.wait_for(
                        provider.synthesize(
                            text, voice=chosen_voice, language=language, speed=speed
                        ),
                        timeout=self.config.tts.timeout_seconds,
                    )
                    if not audio.path.is_file() or audio.path.stat().st_size <= 44:
                        raise TtsError(f"{name} produced an empty file")
                    logger.info(
                        "tts_synthesized",
                        extra={
                            "event": "tts_synthesized",
                            "stage": "dubbing",
                            "clip_id": self.clip_id,
                            "provider": name,
                            "voice": chosen_voice,
                            "chars": len(text),
                            "duration_sec": round(audio.duration_sec, 3),
                            "attempt": attempt,
                            "duration_ms": round((time.monotonic() - started) * 1000),
                        },
                    )
                    return audio, name, chosen_voice
                except Exception as exc:  # noqa: BLE001 - all providers/failures are retried
                    errors.append(f"{name}#{attempt}: {exc}")
                    logger.warning(
                        "tts_attempt_failed",
                        extra={
                            "event": "tts_attempt_failed",
                            "stage": "dubbing",
                            "clip_id": self.clip_id,
                            "provider": name,
                            "attempt": attempt,
                            "error": str(exc) or exc.__class__.__name__,
                        },
                    )
                    if attempt < self.attempts:
                        await self._sleep(0.1 * attempt)
        logger.error(
            "tts_failed",
            extra={
                "event": "tts_failed",
                "stage": "dubbing",
                "clip_id": self.clip_id,
                "chars": len(text),
                "errors": errors[-5:],
                "duration_ms": round((time.monotonic() - started) * 1000),
            },
        )
        raise TtsError(f"all TTS providers failed: {'; '.join(errors[-5:])}")

    async def synthesize_segments(
        self,
        segments: Sequence[TimedText],
        *,
        gender: str = "male",
    ) -> list[SynthesizedSegment]:
        """One synthesis per segment; S6-04 places the results by Whisper times."""
        result: list[SynthesizedSegment] = []
        for segment in segments:
            audio, provider, voice = await self.synthesize(segment.text, gender=gender)
            result.append(
                SynthesizedSegment(
                    start=segment.start,
                    end=segment.end,
                    text=segment.text,
                    audio=audio,
                    provider=provider,
                    voice=voice,
                )
            )
        return result

    def detect_gender(self, channel_login: str, audio_paths: Sequence[Path]) -> GenderDecision:
        decision = detect_gender(self.config, channel_login, audio_paths)
        if decision.uncertain:
            logger.warning(
                "dubbing_gender_uncertain",
                extra={
                    "event": "dubbing_gender_uncertain",
                    "stage": "dubbing",
                    "clip_id": self.clip_id,
                    "channel": channel_login,
                    "f0_hz": None if decision.f0_hz is None else round(decision.f0_hz, 1),
                    "chosen": decision.gender,
                },
            )
        return decision
