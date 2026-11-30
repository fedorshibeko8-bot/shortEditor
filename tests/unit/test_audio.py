from __future__ import annotations

import asyncio
import shutil
import struct
from pathlib import Path

import pytest

from shorteditor.core.config import AudioConfig
from shorteditor.pipeline.audio import (
    AUDIO_FILENAME,
    AudioError,
    FfmpegAudioExtractor,
    audio_path,
)
from shorteditor.pipeline.download import CommandResult, DownloadError

SOURCE = Path("data/downloads/clip-1/source.mp4")


def wav_bytes(*, rate: int = 16_000, channels: int = 1, frames: int = 100) -> bytes:
    payload = b"\x00\x00" * frames * channels
    header = b"RIFF" + struct.pack("<I", 36 + len(payload)) + b"WAVE"
    fmt = b"fmt " + struct.pack(
        "<IHHIIHH", 16, 1, channels, rate, rate * channels * 2, channels * 2, 16
    )
    return header + fmt + b"data" + struct.pack("<I", len(payload)) + payload


class FakeRunner:
    def __init__(self, result: CommandResult | None = None, *, payload: bytes | None = None) -> None:
        self.result = result
        self.payload = payload if payload is not None else wav_bytes()
        self.calls: list[tuple[list[str], float]] = []

    async def __call__(self, args: list[str], timeout: float) -> CommandResult:
        self.calls.append((args, timeout))
        destination = Path(args[-1])
        destination.parent.mkdir(parents=True, exist_ok=True)
        if self.result is None or self.result.returncode == 0:
            destination.write_bytes(self.payload)
        return self.result or CommandResult(0, "", "")


def make_extractor(tmp_path: Path, runner: FakeRunner) -> FfmpegAudioExtractor:
    config = AudioConfig(directory=str(tmp_path / "audio"))
    return FfmpegAudioExtractor(config, runner=runner)


def make_source(tmp_path: Path) -> Path:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"\x00" * 1024)
    return source


def test_audio_path_is_deterministic(tmp_path: Path) -> None:
    assert audio_path(tmp_path, "clip-1") == tmp_path / "clip-1" / AUDIO_FILENAME


def test_build_command_requests_16k_mono_pcm(tmp_path: Path) -> None:
    extractor = FfmpegAudioExtractor(AudioConfig())
    destination = tmp_path / "audio.wav"

    command = extractor.build_command(SOURCE, destination)

    assert command[0] == "ffmpeg"
    assert "-vn" in command
    assert command[command.index("-ac") + 1] == "1"
    assert command[command.index("-ar") + 1] == "16000"
    assert command[command.index("-c:a") + 1] == "pcm_s16le"
    assert command[-1] == str(destination)


@pytest.mark.asyncio
async def test_extract_writes_valid_wav_and_passes_timeout(tmp_path: Path) -> None:
    runner = FakeRunner()
    extractor = make_extractor(tmp_path, runner)
    source = make_source(tmp_path)
    destination = tmp_path / "audio" / "clip-1" / "audio.wav"

    result = await extractor.extract(source, destination)

    assert result == destination
    assert destination.read_bytes().startswith(b"RIFF")
    assert runner.calls[0][1] == 120


@pytest.mark.asyncio
async def test_extract_reports_ffmpeg_failure_and_removes_output(tmp_path: Path) -> None:
    runner = FakeRunner(CommandResult(1, "", "Invalid data found when processing input"))
    extractor = make_extractor(tmp_path, runner)
    source = make_source(tmp_path)
    destination = tmp_path / "audio" / "clip-1" / "audio.wav"

    with pytest.raises(AudioError, match="Invalid data found"):
        await extractor.extract(source, destination)

    assert not destination.exists()


@pytest.mark.asyncio
async def test_extract_rejects_missing_source(tmp_path: Path) -> None:
    runner = FakeRunner()
    extractor = make_extractor(tmp_path, runner)

    with pytest.raises(AudioError, match="missing or empty"):
        await extractor.extract(tmp_path / "nope.mp4", tmp_path / "out.wav")

    assert runner.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "match"),
    [
        (b"not a wav file at all" * 4, "RIFF/WAVE"),
        (wav_bytes(rate=44_100), "44100Hz"),
        (wav_bytes(channels=2), "2ch"),
        (b"RIFF\x00\x00\x00\x00WAVE", "produced no audio"),
    ],
)
async def test_extract_rejects_invalid_wav(
    tmp_path: Path,
    payload: bytes,
    match: str,
) -> None:
    runner = FakeRunner(payload=payload)
    extractor = make_extractor(tmp_path, runner)
    source = make_source(tmp_path)
    destination = tmp_path / "audio" / "clip-1" / "audio.wav"

    with pytest.raises(AudioError, match=match):
        await extractor.extract(source, destination)

    assert not destination.exists()


@pytest.mark.asyncio
async def test_extract_cleans_up_on_timeout(tmp_path: Path) -> None:
    async def timeout_runner(args: list[str], timeout: float) -> CommandResult:
        Path(args[-1]).parent.mkdir(parents=True, exist_ok=True)
        Path(args[-1]).write_bytes(wav_bytes())
        raise DownloadError("ffmpeg timed out after 120s")

    extractor = FfmpegAudioExtractor(
        AudioConfig(directory=str(tmp_path / "audio")),
        runner=timeout_runner,
    )
    source = make_source(tmp_path)
    destination = tmp_path / "audio" / "clip-1" / "audio.wav"

    with pytest.raises(DownloadError, match="timed out"):
        await extractor.extract(source, destination)

    assert not destination.exists()


@pytest.mark.asyncio
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
async def test_extract_real_ffmpeg_on_short_sample(tmp_path: Path) -> None:
    source = tmp_path / "sample.mp4"
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=1",
        "-c:a",
        "aac",
        "-y",
        str(source),
    )
    assert await process.wait() == 0

    destination = tmp_path / "audio" / "clip-1" / "audio.wav"
    extractor = FfmpegAudioExtractor(AudioConfig(directory=str(tmp_path / "audio")))
    await extractor.extract(source, destination)

    data = destination.read_bytes()
    assert data[:4] == b"RIFF"
    channels, rate = struct.unpack("<HI", data[22:28])
    assert (channels, rate) == (1, 16_000)
    # 16 кГц × 16 бит ≈ 32 КБ на секунду моно.
    assert 25_000 < len(data) < 40_000
