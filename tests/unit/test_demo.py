from __future__ import annotations

import wave
from pathlib import Path

import pytest

from shorteditor.core.config import TranscribeConfig
from shorteditor.demo.console import ConsoleReviewer
from shorteditor.demo.runner import _read_decision, load_demo_config
from shorteditor.demo.scripted_asr import ScriptedProvider, build_words
from shorteditor.demo.source import sanitize_clip_id, stage_clip
from shorteditor.pipeline.transcribe import Transcriber, TranscriptionError


def make_wav(path: Path, *, seconds: float = 2.0, rate: int = 16000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(rate)
        stream.writeframes(b"\x00\x00" * int(rate * seconds))
    return path


def test_build_words_spreads_text_over_duration() -> None:
    words = build_words("раз два три четыре", 4.0)

    assert [word.text for word in words] == ["раз", "два", "три", "четыре"]
    assert words[0].start == 0.0
    assert words[-1].end == pytest.approx(4.0)
    assert words[1].start == pytest.approx(words[0].end)


@pytest.mark.parametrize(("text", "duration"), [("", 1.0), ("раз", 0.0), ("раз", -1.0)])
def test_build_words_rejects_bad_input(text: str, duration: float) -> None:
    with pytest.raises(ValueError):
        build_words(text, duration)


@pytest.mark.asyncio
async def test_scripted_provider_passes_quality_gates(tmp_path: Path) -> None:
    audio = make_wav(tmp_path / "audio.wav", seconds=3.0)
    transcriber = Transcriber(
        TranscribeConfig(),
        provider=ScriptedProvider("раз два три четыре пять шесть"),
    )

    words = await transcriber.transcribe(audio)

    assert len(words) == 6
    assert words[-1].end == pytest.approx(3.0)


@pytest.mark.asyncio
async def test_scripted_provider_too_short_still_fails_the_gates(tmp_path: Path) -> None:
    audio = make_wav(tmp_path / "audio.wav", seconds=3.0)
    transcriber = Transcriber(TranscribeConfig(), provider=ScriptedProvider("раз"))

    with pytest.raises(TranscriptionError, match="too_few_words"):
        await transcriber.transcribe(audio)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("My Clip #1", "My-Clip-1"),
        ("  ...  ", "demo-clip"),
        ("a" * 80, "a" * 40),
        ("клип", "demo-clip"),
    ],
)
def test_sanitize_clip_id(name: str, expected: str) -> None:
    assert sanitize_clip_id(name) == expected


def test_stage_clip_copies_file_into_downloads(tmp_path: Path) -> None:
    origin = tmp_path / "input.mp4"
    origin.write_bytes(b"video")

    staged = stage_clip(origin, tmp_path / "downloads", "clip-1")

    assert staged == tmp_path / "downloads" / "clip-1" / "source.mp4"
    assert staged.read_bytes() == b"video"


def test_stage_clip_requires_input(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        stage_clip(tmp_path / "missing.mp4", tmp_path / "downloads", "clip-1")


@pytest.mark.asyncio
async def test_console_reviewer_prints_card(tmp_path: Path) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"x" * 2048)
    lines: list[str] = []
    reviewer = ConsoleReviewer(lines.append)

    await reviewer.send_for_review("clip-1", video, version=2)

    assert reviewer.last is not None
    assert reviewer.last.version == 2
    assert reviewer.last.size_mb == pytest.approx(2048 / (1024 * 1024))
    assert any("версия 2" in line for line in lines)
    assert any("Опубликовать" in line for line in lines)


def test_read_decision_maps_console_answers() -> None:
    assert _read_decision("publish", lambda _: "3") == "publish"
    assert _read_decision("reject", lambda _: "1") == "reject"
    assert _read_decision("ask", lambda _: "1") == "publish"
    assert _read_decision("ask", lambda _: "3") == "reject"
    assert _read_decision("ask", lambda _: "что-то") == "revise"


def test_demo_config_roots_directories_in_workdir(tmp_path: Path) -> None:
    config = load_demo_config(tmp_path)

    assert Path(config.download.directory) == tmp_path / "downloads"
    assert Path(config.audio.directory) == tmp_path / "audio"
    assert Path(config.render.directory) == tmp_path / "rendered"
