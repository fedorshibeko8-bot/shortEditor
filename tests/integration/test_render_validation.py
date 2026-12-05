"""Real ffmpeg checks: the validator must accept a correct render and see a crop."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from shorteditor.core.config import RenderConfig, ValidationConfig
from shorteditor.pipeline.validation import RenderValidationError, RenderValidator

FFMPEG = shutil.which("ffmpeg")

pytestmark = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg is required")


def run(*args: str) -> None:
    subprocess.run(
        [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture(scope="module")
def source(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("validation") / "source.mp4"
    run(
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=1280x720:rate=30:duration=3",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=3",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(path),
    )
    return path


def render_contained(source: Path, output: Path) -> Path:
    """Mimics the pipeline layout: source fits by width, centred, black bars."""
    run(
        "-i",
        str(source),
        "-vf",
        "scale=1080:608,pad=1080:1920:0:656:color=black",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(output),
    )
    return output


def render_cropped(source: Path, output: Path) -> Path:
    """Fills the frame by cropping the sides — exactly what validation must catch."""
    run(
        "-i",
        str(source),
        "-vf",
        "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(output),
    )
    return output


def validator() -> RenderValidator:
    return RenderValidator(ValidationConfig(), RenderConfig())


@pytest.mark.asyncio
async def test_contained_render_passes_on_real_ffmpeg(source: Path, tmp_path: Path) -> None:
    output = render_contained(source, tmp_path / "render.mp4")

    report = await validator()(output, source=source, expected_duration=3.0)

    assert (report.width, report.height) == (1080, 1920)
    assert (report.video_codec, report.audio_codec) == ("h264", "aac")
    assert report.duration_sec == pytest.approx(3.0, abs=0.5)
    assert report.ssim is not None and report.ssim > 0.9


@pytest.mark.asyncio
async def test_cropped_render_is_rejected_on_real_ffmpeg(source: Path, tmp_path: Path) -> None:
    output = render_cropped(source, tmp_path / "cropped.mp4")

    with pytest.raises(RenderValidationError, match="may be cropped"):
        await validator()(output, source=source, expected_duration=3.0)


@pytest.mark.asyncio
async def test_wrong_size_is_rejected_on_real_ffmpeg(source: Path, tmp_path: Path) -> None:
    output = tmp_path / "small.mp4"
    run(
        "-i",
        str(source),
        "-vf",
        "scale=720:1280",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(output),
    )

    with pytest.raises(RenderValidationError, match="720x1280, expected 1080x1920"):
        await validator()(output, source=source)
