from __future__ import annotations

import asyncio
import math
import struct
import wave
from pathlib import Path

import pytest

from shorteditor.core.config import AppConfig, DubbingConfig
from shorteditor.pipeline.download import CommandResult
from shorteditor.pipeline.translation import TranscriptSegment
from shorteditor.pipeline.tts import (
    EdgeSpeechSynthesizer,
    SynthesizedAudio,
    TtsError,
    TtsService,
    detect_gender,
    retry_delay,
    voice_for,
)

SEGMENTS = [
    TranscriptSegment(0.0, 1.2, "Ну чё, погнали"),
    TranscriptSegment(1.2, 2.6, "Клатч, GG, без прицела"),
]


def config(**overrides: object) -> DubbingConfig:
    return AppConfig().dubbing.model_copy(update=overrides)


async def probe_runner(args: list[str], timeout: float) -> CommandResult:
    return CommandResult(returncode=0, stdout="1.25\n", stderr="")


class StubProvider:
    def __init__(
        self,
        name: str,
        tmp_path: Path,
        *,
        fail: int = 0,
        empty: int = 0,
        slow: float = 0,
    ) -> None:
        self.name = name
        self.tmp_path = tmp_path
        self.fail = fail
        self.empty = empty
        self.slow = slow
        self.calls = 0
        self.last_voice = ""
        self.last_text = ""

    async def synthesize(
        self,
        text: str,
        *,
        voice: str,
        language: str = "ru",
        speed: float = 1.0,
    ) -> SynthesizedAudio:
        self.calls += 1
        self.last_voice = voice
        self.last_text = text
        if self.calls <= self.fail:
            raise RuntimeError(f"{self.name} is down")
        if self.slow:
            await asyncio.sleep(self.slow)
        path = self.tmp_path / f"{self.name}-{self.calls}.wav"
        path.write_bytes(b"RIFF" + bytes(100))
        if self.calls <= self.empty:
            path.unlink(missing_ok=True)
        return SynthesizedAudio(path, 1.25)


def service(
    tmp_path: Path,
    providers: list[tuple[str, StubProvider]],
    cfg: DubbingConfig | None = None,
    **kwargs: object,
) -> TtsService:
    return TtsService(
        cfg or config(),
        clip_id="clip-1",
        cache_root=tmp_path,
        providers=providers,  # type: ignore[arg-type]
        runner=probe_runner,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_stub_provider_returns_path_and_duration(tmp_path: Path) -> None:
    stub = StubProvider("stub", tmp_path)
    result = await service(tmp_path, [("stub", stub)]).synthesize("Привет")

    assert result[0].duration_sec == 1.25
    assert result[0].path.is_file()
    # An unrecognised provider falls through to the edge voice family.
    assert result[1:] == ("stub", "ru-RU-DmitryNeural")


@pytest.mark.asyncio
async def test_fallback_to_second_provider_on_failure(tmp_path: Path) -> None:
    primary = StubProvider("edge", tmp_path, fail=3)
    fallback = StubProvider("silero", tmp_path)

    audio, provider, voice = await service(
        tmp_path, [("edge", primary), ("silero", fallback)]
    ).synthesize("Привет", gender="female")

    assert provider == "silero"
    assert voice == "ru_albina"
    assert primary.calls == 3
    assert fallback.calls == 1
    assert audio.path.is_file()


def test_default_chain_is_free_providers_only(tmp_path: Path) -> None:
    tts = TtsService(config(), clip_id="clip-1", cache_root=tmp_path)

    # edge-tts (free API) then Silero (local MIT): no keys, no paid services.
    assert [name for name, _ in tts.providers] == ["edge", "silero"]


def test_paid_providers_are_rejected_by_config() -> None:
    from pydantic import ValidationError

    from shorteditor.core.config import DubbingTtsConfig

    for name in ("yandex", "elevenlabs"):
        with pytest.raises(ValidationError):
            DubbingTtsConfig(provider=name)


def test_voices_come_from_config_for_every_provider() -> None:
    # Use the shipped defaults: v5 rejects the old v3/v4 IDs (aidar/baya).
    cfg = AppConfig().dubbing

    assert voice_for(cfg, "edge", "male") == "ru-RU-DmitryNeural"
    assert voice_for(cfg, "edge", "female") == "ru-RU-SvetlanaNeural"
    assert voice_for(cfg, "silero", "male") == "ru_dmitriy"
    assert voice_for(cfg, "silero", "female") == "ru_albina"
    assert voice_for(cfg, "piper", "male") == "ru_RU-dmitri-medium"
    assert voice_for(cfg, "piper", "female") == "ru_RU-irina-medium"


def test_piper_can_be_the_primary_provider_without_loading_a_model(tmp_path: Path) -> None:
    cfg = config(
        tts=AppConfig().dubbing.tts.model_copy(
            update={"provider": "piper", "fallback_provider": "silero"}
        )
    )

    tts = TtsService(cfg, clip_id="clip-1", cache_root=tmp_path)

    assert [name for name, _ in tts.providers] == ["piper", "silero"]


@pytest.mark.asyncio
async def test_empty_file_is_retried(tmp_path: Path) -> None:
    async def no_sleep(_: float) -> None:
        return None

    stub = StubProvider("stub", tmp_path, empty=1)
    tts = service(tmp_path, [("stub", stub)], sleep=no_sleep)

    audio, _, _ = await tts.synthesize("Привет")

    assert stub.calls == 2
    assert audio.path.is_file()


@pytest.mark.asyncio
async def test_timeout_is_a_failed_attempt(tmp_path: Path) -> None:
    async def no_sleep(_: float) -> None:
        return None

    stub = StubProvider("stub", tmp_path, slow=0.5)
    cfg = config(tts=AppConfig().dubbing.tts.model_copy(update={"timeout_seconds": 0.05}))
    tts = service(tmp_path, [("stub", stub)], cfg, sleep=no_sleep)

    with pytest.raises(TtsError, match="all TTS providers failed"):
        await tts.synthesize("Привет")
    assert stub.calls == 3


def test_edge_cache_file_carries_the_mp3_suffix(tmp_path: Path) -> None:
    """`Communicate.save()` writes MP3, so a `.wav` name would lie about content."""
    provider = EdgeSpeechSynthesizer(AppConfig().dubbing.tts, tmp_path)

    path = provider._path("Привет", "ru-RU-DmitryNeural", "ru", 1.0)

    assert provider.suffix == ".mp3"
    assert path.suffix == ".mp3"
    assert path.parent == tmp_path


def test_voices_follow_provider_family_when_silero_is_primary() -> None:
    tts = AppConfig().dubbing.tts.model_copy(
        update={"provider": "silero", "fallback_provider": "edge"}
    )
    cfg = config(tts=tts)

    # Swapping the providers must not send an edge ID to Silero or vice versa.
    assert voice_for(cfg, "silero", "male") == "ru_dmitriy"
    assert voice_for(cfg, "silero", "female") == "ru_albina"
    assert voice_for(cfg, "edge", "male") == "ru-RU-DmitryNeural"
    assert voice_for(cfg, "edge", "female") == "ru-RU-SvetlanaNeural"


def test_retry_delay_backs_off_exponentially_and_is_capped() -> None:
    assert [retry_delay(attempt) for attempt in range(1, 7)] == [0.5, 1.0, 2.0, 4.0, 4.0, 4.0]


@pytest.mark.asyncio
async def test_retries_pause_with_growing_backoff(tmp_path: Path) -> None:
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    stub = StubProvider("stub", tmp_path, fail=99)
    tts = service(tmp_path, [("stub", stub)], config(retries=5), sleep=fake_sleep)

    with pytest.raises(TtsError, match="all TTS providers failed"):
        await tts.synthesize("Привет")

    assert stub.calls == 5
    # No pause after the last attempt: there is nothing left to wait for.
    assert delays == [0.5, 1.0, 2.0, 4.0]


@pytest.mark.asyncio
async def test_segments_are_synthesized_one_by_one_with_timecodes(tmp_path: Path) -> None:
    stub = StubProvider("stub", tmp_path)
    tts = service(tmp_path, [("stub", stub)])

    result = await tts.synthesize_segments(SEGMENTS)

    assert stub.calls == 2
    assert [item.start for item in result] == [0.0, 1.2]
    assert [item.end for item in result] == [1.2, 2.6]
    assert [item.text for item in result] == [item.text for item in SEGMENTS]


def write_sine(path: Path, frequency: float, *, seconds: float = 1.0) -> Path:
    rate = 16_000
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        samples = [
            int(10_000 * math.sin(2 * math.pi * frequency * index / rate))
            for index in range(int(rate * seconds))
        ]
        wav.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return path


def test_gender_from_median_f0_over_several_segments(tmp_path: Path) -> None:
    male = [write_sine(tmp_path / f"male-{index}.wav", 120) for index in range(2)]
    female = [write_sine(tmp_path / f"female-{index}.wav", 220) for index in range(2)]

    assert detect_gender(config(), "", male).gender == "male"
    assert detect_gender(config(), "", female).gender == "female"


def test_gender_override_and_uncertain_f0(tmp_path: Path) -> None:
    cfg = config(
        voice=AppConfig().dubbing.voice.model_copy(
            update={"overrides": {"some_streamer": "female"}}
        )
    )
    assert detect_gender(cfg, "some_streamer", []).source == "override"
    assert detect_gender(cfg, "some_streamer", []).gender == "female"

    # One audio file is the normal case in DubStep: its voiced frames must be
    # enough to choose a voice. The old one-median-per-file code always fell
    # back to male, even for a 220 Hz speaker.
    single = [write_sine(tmp_path / "one.wav", 220)]
    decision = detect_gender(config(), "", single)
    assert decision.gender == "female"
    assert decision.uncertain is False
    assert decision.f0_hz is not None and decision.f0_hz > 200

    borderline = [write_sine(tmp_path / "borderline.wav", 195)]
    assert detect_gender(config(), "", borderline).uncertain is True


def test_explicit_gender_config_skips_detection() -> None:
    cfg = config(voice=AppConfig().dubbing.voice.model_copy(update={"gender_detection": "female"}))

    assert detect_gender(cfg, "any", []).gender == "female"
