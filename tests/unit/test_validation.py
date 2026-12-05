from __future__ import annotations

import json
from pathlib import Path

import pytest

from shorteditor.core.config import RenderConfig, ValidationConfig
from shorteditor.pipeline.download import CommandResult
from shorteditor.pipeline.validation import (
    RenderValidationError,
    RenderValidator,
    parse_ssim,
    placed_rect,
)


def probe_payload(
    *,
    width: int = 1080,
    height: int = 1920,
    duration: float = 17.0,
    video_codec: str = "h264",
    audio_codec: str | None = "aac",
) -> dict[str, object]:
    streams: list[dict[str, object]] = [
        {"codec_type": "video", "codec_name": video_codec, "width": width, "height": height}
    ]
    if audio_codec is not None:
        streams.append({"codec_type": "audio", "codec_name": audio_codec})
    return {"format": {"duration": str(duration)}, "streams": streams}


class FakeRunner:
    """Answers ffprobe per file name and ffmpeg with a canned ssim line."""

    def __init__(
        self,
        probes: dict[str, dict[str, object]],
        *,
        ssim: str = "SSIM Y:0.99 All:0.981183 (17.2)",
        ssim_code: int = 0,
    ) -> None:
        self.probes = probes
        self.ssim = ssim
        self.ssim_code = ssim_code
        self.calls: list[list[str]] = []

    async def __call__(
        self,
        args: list[str],
        timeout: float,
        *,
        cwd: str | Path | None = None,
    ) -> CommandResult:
        self.calls.append(list(args))
        if "ffprobe" in str(args[0]):
            name = Path(args[-1]).name
            return CommandResult(0, json.dumps(self.probes[name]), "")
        return CommandResult(self.ssim_code, "", self.ssim)


def make_files(tmp_path: Path) -> tuple[Path, Path]:
    render = tmp_path / "render.mp4"
    source = tmp_path / "source.mp4"
    render.write_bytes(b"rendered")
    source.write_bytes(b"source")
    return render, source


def make_validator(runner: FakeRunner, **overrides: object) -> RenderValidator:
    return RenderValidator(
        ValidationConfig(**overrides),  # type: ignore[arg-type]
        RenderConfig(),
        runner=runner,  # type: ignore[arg-type]
    )


def test_placed_rect_matches_contain_layout() -> None:
    # 16:9 source inside 1080x1920: full width, 608 px tall, 656 px from the top.
    # The height matches `contained_bounds`, so both use the same rounding.
    assert placed_rect(2560, 1440, 1080, 1920) == (1080, 608, 0, 656)
    # vertical source fills the frame.
    assert placed_rect(1080, 1920, 1080, 1920) == (1080, 1920, 0, 0)
    with pytest.raises(ValueError, match="positive"):
        placed_rect(0, 1440, 1080, 1920)


def test_parse_ssim_reads_all_value() -> None:
    assert parse_ssim("SSIM Y:0.99 U:0.98 All:0.981183 (17.2)") == pytest.approx(0.981183)
    assert parse_ssim("no score here") is None
    assert parse_ssim("") is None


@pytest.mark.asyncio
async def test_valid_render_passes_and_reports_metrics(tmp_path: Path) -> None:
    render, source = make_files(tmp_path)
    runner = FakeRunner(
        {"render.mp4": probe_payload(), "source.mp4": probe_payload(width=2560, height=1440)}
    )

    report = await make_validator(runner)(render, source=source, expected_duration=17.0)

    assert (report.width, report.height) == (1080, 1920)
    assert report.video_codec == "h264"
    assert report.audio_codec == "aac"
    assert report.ssim == pytest.approx(0.981183)
    assert report.as_meta()["ssim"] == pytest.approx(0.9812)


@pytest.mark.asyncio
async def test_wrong_frame_size_is_rejected(tmp_path: Path) -> None:
    render, source = make_files(tmp_path)
    runner = FakeRunner(
        {
            "render.mp4": probe_payload(width=720, height=1280),
            "source.mp4": probe_payload(width=2560, height=1440),
        }
    )

    with pytest.raises(RenderValidationError, match="720x1280, expected 1080x1920"):
        await make_validator(runner)(render, source=source)


@pytest.mark.asyncio
async def test_missing_audio_track_is_rejected(tmp_path: Path) -> None:
    render, source = make_files(tmp_path)
    runner = FakeRunner(
        {
            "render.mp4": probe_payload(audio_codec=None),
            "source.mp4": probe_payload(width=2560, height=1440),
        }
    )

    with pytest.raises(RenderValidationError, match="no audio track"):
        await make_validator(runner)(render, source=source)


@pytest.mark.asyncio
async def test_wrong_codecs_are_rejected(tmp_path: Path) -> None:
    render, source = make_files(tmp_path)
    video_runner = FakeRunner(
        {
            "render.mp4": probe_payload(video_codec="vp9"),
            "source.mp4": probe_payload(width=2560, height=1440),
        }
    )
    with pytest.raises(RenderValidationError, match="video codec is vp9"):
        await make_validator(video_runner)(render, source=source)

    audio_runner = FakeRunner(
        {
            "render.mp4": probe_payload(audio_codec="opus"),
            "source.mp4": probe_payload(width=2560, height=1440),
        }
    )
    with pytest.raises(RenderValidationError, match="audio codec is opus"):
        await make_validator(audio_runner)(render, source=source)


@pytest.mark.asyncio
async def test_duration_outside_tolerance_is_rejected(tmp_path: Path) -> None:
    render, source = make_files(tmp_path)
    runner = FakeRunner(
        {
            "render.mp4": probe_payload(duration=18.4),
            "source.mp4": probe_payload(width=2560, height=1440, duration=17.0),
        }
    )

    with pytest.raises(RenderValidationError, match="lasts 18.40s"):
        await make_validator(runner)(render, source=source, expected_duration=17.0)


@pytest.mark.asyncio
async def test_duration_within_tolerance_passes(tmp_path: Path) -> None:
    render, source = make_files(tmp_path)
    runner = FakeRunner(
        {
            "render.mp4": probe_payload(duration=17.4),
            "source.mp4": probe_payload(width=2560, height=1440),
        }
    )

    report = await make_validator(runner)(render, source=source, expected_duration=17.0)
    assert report.duration_sec == pytest.approx(17.4)


@pytest.mark.asyncio
async def test_source_duration_is_the_reference_when_clip_duration_is_missing(
    tmp_path: Path,
) -> None:
    render, source = make_files(tmp_path)
    runner = FakeRunner(
        {
            "render.mp4": probe_payload(duration=17.2),
            "source.mp4": probe_payload(width=2560, height=1440, duration=17.0),
        }
    )

    report = await make_validator(runner)(render, source=source)

    assert report.duration_sec == pytest.approx(17.2)


@pytest.mark.asyncio
async def test_render_longer_than_the_source_is_rejected(tmp_path: Path) -> None:
    render, source = make_files(tmp_path)
    runner = FakeRunner(
        {
            "render.mp4": probe_payload(duration=18.0),
            "source.mp4": probe_payload(width=2560, height=1440, duration=17.0),
        }
    )

    with pytest.raises(RenderValidationError, match="lasts 18.00s"):
        await make_validator(runner)(render, source=source)


@pytest.mark.asyncio
async def test_cropped_source_fails_ssim(tmp_path: Path) -> None:
    render, source = make_files(tmp_path)
    runner = FakeRunner(
        {
            "render.mp4": probe_payload(),
            "source.mp4": probe_payload(width=2560, height=1440),
        },
        ssim="SSIM Y:0.65 U:0.66 All:0.658269 (12.1)",
    )

    with pytest.raises(RenderValidationError, match="may be cropped"):
        await make_validator(runner)(render, source=source)


@pytest.mark.asyncio
async def test_unmeasurable_ssim_does_not_lose_the_clip(tmp_path: Path) -> None:
    render, source = make_files(tmp_path)
    runner = FakeRunner(
        {
            "render.mp4": probe_payload(),
            "source.mp4": probe_payload(width=2560, height=1440),
        },
        ssim="",
        ssim_code=1,
    )

    report = await make_validator(runner)(render, source=source)

    assert report.ssim is None
    assert report.width == 1080


@pytest.mark.asyncio
async def test_empty_file_is_rejected_before_probing(tmp_path: Path) -> None:
    render, source = make_files(tmp_path)
    render.write_bytes(b"")
    runner = FakeRunner({"render.mp4": probe_payload()})

    with pytest.raises(RenderValidationError, match="missing or empty"):
        await make_validator(runner)(render, source=source)
    assert runner.calls == []


@pytest.mark.asyncio
async def test_ssim_command_crops_the_upper_half_of_the_placed_source(tmp_path: Path) -> None:
    render, source = make_files(tmp_path)
    runner = FakeRunner(
        {"render.mp4": probe_payload(), "source.mp4": probe_payload(width=2560, height=1440)}
    )

    await make_validator(runner)(render, source=source)

    graph = runner.calls[-1][runner.calls[-1].index("-filter_complex") + 1]
    assert "scale=1080:608" in graph
    # upper half of a 608 px tall placement, aligned to the render's y=656
    assert "crop=1080:304:0:656" in graph
    assert "-ss" in runner.calls[-1]
