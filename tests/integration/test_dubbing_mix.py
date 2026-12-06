"""Real ffmpeg check for the dub mix and the renderer's second audio input."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from shorteditor.core.config import AppConfig
from shorteditor.pipeline.download import run_command
from shorteditor.pipeline.mixing import DubMixer
from shorteditor.pipeline.render import FfmpegRenderer, build_render_command

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg and ffprobe are required",
)


def _ffmpeg(*args: str) -> None:
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr[-500:]


def _probe(path: Path) -> dict[str, object]:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type",
            "-of",
            "json",
            str(path),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr[-500:]
    return json.loads(result.stdout)


@pytest.mark.asyncio
async def test_real_ffmpeg_mixes_dub_and_renders_with_second_input(tmp_path: Path) -> None:
    source = tmp_path / "source.mp4"
    dub = tmp_path / "dub.m4a"
    mixed = tmp_path / "mixed.wav"
    output = tmp_path / "render.mp4"

    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=640x360:rate=30:duration=2",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=2",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-c:a",
        "aac",
        "-shortest",
        str(source),
    )
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=220:duration=2",
        "-c:a",
        "aac",
        str(dub),
    )

    config = AppConfig()
    mixed_path, report = await DubMixer(config.dubbing.audio).mix(source, dub, mixed)
    assert mixed_path.is_file() and mixed_path.stat().st_size > 44
    assert report.duck_mode in {"sidechain", "constant", "dub_only"}
    streams = _probe(mixed_path).get("streams") or []
    assert any(item.get("codec_type") == "audio" for item in streams)

    command = build_render_command(source, output, config.render, fps=30, audio_track=mixed_path)
    assert command.count("-i") == 2
    # FfmpegRenderer expects the script next to the output (written by RenderStep).
    from shorteditor.pipeline.subtitles import build_ass, write_ass
    from shorteditor.pipeline.text import SubtitleLine
    from shorteditor.pipeline.transcribe import Word

    words = (Word(0.0, 1.0, "тест"),)
    write_ass(
        output.parent / "subtitles.ass",
        build_ass(
            [SubtitleLine(words=words, text="тест")],
            config.subtitles,
            width=640,
            height=360,
        ),
    )
    renderer = FfmpegRenderer(config.render)
    await renderer.render(source, output, fps=30, audio_track=mixed_path)

    payload = _probe(output)
    assert any(item.get("codec_type") == "video" for item in payload.get("streams") or [])
    assert any(item.get("codec_type") == "audio" for item in payload.get("streams") or [])
    assert float(payload["format"]["duration"]) > 0


@pytest.mark.asyncio
async def test_real_ffmpeg_sidechain_filter_is_accepted(tmp_path: Path) -> None:
    """If the filter graph is invalid, the fallback must still produce audio."""
    source = tmp_path / "source.mp4"
    dub = tmp_path / "dub.m4a"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=320x180:rate=15:duration=1",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=300:duration=1",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-c:a",
        "aac",
        "-shortest",
        str(source),
    )
    _ffmpeg("-f", "lavfi", "-i", "sine=frequency=200:duration=1", "-c:a", "aac", str(dub))

    mixed, report = await DubMixer(AppConfig().dubbing.audio).mix(
        source, dub, tmp_path / "mixed.wav"
    )
    assert mixed.is_file() and mixed.stat().st_size > 44
    assert report.duck_mode != "dub_only"

    # run_command is the same runner used by the mixer in production.
    result = await run_command(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(mixed),
        ],
        30,
    )
    assert result.returncode == 0
    assert float(result.stdout.strip()) > 0
