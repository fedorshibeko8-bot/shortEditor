"""Post-render validation: geometry, codecs, duration and «the source is intact».

`RenderStep` used to trust ffmpeg: if the file existed and had a size, it went to
the admin. A wrong filter graph, a missing audio map or an accidental crop could
still produce a playable file, so the checks live here and run before the video
is delivered.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from shorteditor.core.config import RenderConfig, ValidationConfig
from shorteditor.pipeline.download import CommandResult, run_command

SSIM_PATTERN = re.compile(r"All:([0-9.]+)")
# libx264 is the encoder, h264 is the codec name ffprobe reports.
ENCODER_TO_CODEC = {"libx264": "h264", "libx265": "hevc", "libvpx-vp9": "vp9"}


class RenderValidationError(RuntimeError):
    """The finished render does not match what the pipeline promised."""


@dataclass(frozen=True, slots=True)
class ValidationReport:
    """What the checks actually measured; stored in `renders` and `meta.json`."""

    width: int
    height: int
    duration_sec: float
    video_codec: str
    audio_codec: str
    ssim: float | None

    def as_meta(self) -> dict[str, object]:
        return {
            "width": self.width,
            "height": self.height,
            "duration_sec": round(self.duration_sec, 3),
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
            "ssim": None if self.ssim is None else round(self.ssim, 4),
        }


@dataclass(frozen=True, slots=True)
class _ProbeResult:
    width: int
    height: int
    duration_sec: float
    video_codec: str
    audio_codec: str | None


class CommandRunner(Protocol):
    async def __call__(
        self,
        args: Sequence[str],
        timeout: float,
        *,
        cwd: str | Path | None = None,
    ) -> CommandResult: ...


def placed_rect(
    source_width: int,
    source_height: int,
    output_width: int,
    output_height: int,
) -> tuple[int, int, int, int]:
    """Where `contain` puts the source inside the vertical frame: w, h, x, y."""
    if min(source_width, source_height, output_width, output_height) <= 0:
        raise ValueError("frame sizes must be positive")
    scale = min(output_width / source_width, output_height / source_height)
    width = max(2, round(source_width * scale))
    height = max(2, round(source_height * scale))
    return width, height, (output_width - width) // 2, (output_height - height) // 2


def parse_ssim(stderr: str) -> float | None:
    """Pull `All:0.982` out of ffmpeg's ssim filter summary."""
    match = SSIM_PATTERN.search(stderr or "")
    return float(match.group(1)) if match else None


def expected_codec_name(encoder: str) -> str:
    """`libx264` -> `h264`, so config and ffprobe can be compared."""
    return ENCODER_TO_CODEC.get(encoder, encoder)


class RenderValidator:
    """Validates a rendered file against the render config and the source."""

    def __init__(
        self,
        config: ValidationConfig,
        render_config: RenderConfig,
        *,
        runner: CommandRunner = run_command,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.render_config = render_config
        self._runner = runner
        self._logger = logger or logging.getLogger(__name__)

    async def __call__(
        self,
        path: Path,
        *,
        source: Path | None = None,
        expected_duration: float | None = None,
    ) -> ValidationReport:
        if not path.is_file() or path.stat().st_size == 0:
            raise RenderValidationError(f"render file is missing or empty: {path}")

        probe = await self._probe(path)
        self._check_geometry(probe)
        self._check_codecs(probe)

        source_probe: _ProbeResult | None = None
        if source is not None:
            try:
                source_probe = await self._probe(source)
            except Exception as exc:  # noqa: BLE001 - the clip must not be lost
                self._logger.warning(
                    "render_source_unprobeable",
                    extra={
                        "event": "render_source_unprobeable",
                        "stage": "rendering",
                        "error": str(exc) or exc.__class__.__name__,
                    },
                )
        # The source file is the ground truth: Twitch reports whole seconds, so
        # a 59.6 s clip looks like 59 and a ±0.5 s check against it would lie.
        reference = source_probe.duration_sec if source_probe else expected_duration
        self._check_duration(probe, reference)

        ssim: float | None = None
        if source_probe is not None and source is not None:
            ssim = await self._check_source_intact(source, path, probe, source_probe, reference)

        report = ValidationReport(
            width=probe.width,
            height=probe.height,
            duration_sec=probe.duration_sec,
            video_codec=probe.video_codec,
            audio_codec=probe.audio_codec or "",
            ssim=ssim,
        )
        self._logger.info(
            "render_validated",
            extra={
                "event": "render_validated",
                "stage": "rendering",
                "width": report.width,
                "height": report.height,
                "duration_sec": round(report.duration_sec, 3),
                "video_codec": report.video_codec,
                "audio_codec": report.audio_codec,
                "ssim": None if ssim is None else round(ssim, 4),
            },
        )
        return report

    def _check_geometry(self, probe: _ProbeResult) -> None:
        expected = (self.render_config.width, self.render_config.height)
        if (probe.width, probe.height) != expected:
            raise RenderValidationError(
                f"render is {probe.width}x{probe.height}, expected {expected[0]}x{expected[1]}"
            )

    def _check_codecs(self, probe: _ProbeResult) -> None:
        expected_video = expected_codec_name(self.render_config.video_codec)
        if probe.video_codec != expected_video:
            raise RenderValidationError(
                f"video codec is {probe.video_codec}, expected {expected_video}"
            )
        if probe.audio_codec is None:
            raise RenderValidationError("render has no audio track")
        expected_audio = self.render_config.audio_codec
        if probe.audio_codec != expected_audio:
            raise RenderValidationError(
                f"audio codec is {probe.audio_codec}, expected {expected_audio}"
            )

    def _check_duration(self, probe: _ProbeResult, expected_duration: float | None) -> None:
        if expected_duration is None:
            return
        tolerance = self.config.duration_tolerance_seconds
        if abs(probe.duration_sec - expected_duration) > tolerance:
            raise RenderValidationError(
                f"render lasts {probe.duration_sec:.2f}s, "
                f"source {expected_duration:.2f}s (tolerance {tolerance:g}s)"
            )

    async def _check_source_intact(
        self,
        source: Path,
        path: Path,
        probe: _ProbeResult,
        source_probe: _ProbeResult,
        reference_duration: float | None,
    ) -> float | None:
        """SSIM between the source frame and the same spot inside the render.

        A cropped or zoomed source changes the relative position of everything
        in the frame, so the score collapses (≈0.66 against the blurred
        background vs ≈0.98 for an intact frame). If ffmpeg cannot measure it,
        the clip is not failed: the check is a heuristic, not a contract.
        """
        try:
            width, height, x, y = placed_rect(
                source_probe.width,
                source_probe.height,
                probe.width,
                probe.height,
            )
            # Only the upper half: subtitles sit lower and would drag the score.
            band = max(2, height // 2)
            band -= band % 2
            stamp = self._sample_timestamp(reference_duration or probe.duration_sec)
            graph = (
                f"[0:v]scale={width}:{height},crop={width}:{band}:0:0[a];"
                f"[1:v]crop={width}:{band}:{x}:{y}[b];[a][b]ssim"
            )
            result = await self._runner(
                [
                    self.render_config.ffmpeg_binary,
                    "-hide_banner",
                    "-loglevel",
                    "info",
                    "-ss",
                    f"{stamp:.3f}",
                    "-i",
                    str(source),
                    "-ss",
                    f"{stamp:.3f}",
                    "-i",
                    str(path),
                    "-filter_complex",
                    graph,
                    "-frames:v",
                    "1",
                    "-f",
                    "null",
                    "-",
                ],
                self.config.timeout_seconds,
            )
            if result.returncode != 0:
                raise RenderValidationError("ssim filter failed")
            ssim = parse_ssim(result.stderr)
            if ssim is None:
                raise RenderValidationError("ffmpeg did not report an ssim score")
        except Exception as exc:  # noqa: BLE001 - the check must not lose the clip
            self._logger.warning(
                "render_ssim_unavailable",
                extra={
                    "event": "render_ssim_unavailable",
                    "stage": "rendering",
                    "error": str(exc) or exc.__class__.__name__,
                },
            )
            return None

        threshold = self.config.ssim_threshold
        if ssim < threshold:
            raise RenderValidationError(
                f"source and render differ (ssim {ssim:.3f} < {threshold:.2f}): "
                "the source may be cropped, zoomed or shifted"
            )
        return ssim

    def _sample_timestamp(self, duration: float) -> float:
        if duration <= 0:
            return 0.0
        stamp = duration * self.config.sample_percent / 100
        # Keep the seek inside the file: the last frame is not decodable on some
        # containers and ffmpeg would return an empty frame.
        return max(0.0, min(stamp, max(0.0, duration - 0.2)))

    async def _probe(self, path: Path) -> _ProbeResult:
        result = await self._runner(
            [
                self.render_config.ffprobe_binary,
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type,codec_name,width,height",
                "-of",
                "json",
                str(path),
            ],
            self.config.timeout_seconds,
        )
        if result.returncode != 0:
            raise RenderValidationError(f"ffprobe failed for {path.name}")
        payload = _load_json(result.stdout)
        streams: list[dict[str, Any]] = payload.get("streams") or []
        video = next((item for item in streams if item.get("codec_type") == "video"), None)
        audio = next((item for item in streams if item.get("codec_type") == "audio"), None)
        if video is None:
            raise RenderValidationError(f"{path.name} has no video stream")
        duration = _as_float((payload.get("format") or {}).get("duration"))
        return _ProbeResult(
            width=int(video.get("width") or 0),
            height=int(video.get("height") or 0),
            duration_sec=duration,
            video_codec=str(video.get("codec_name") or ""),
            audio_codec=None if audio is None else str(audio.get("codec_name") or ""),
        )


def _load_json(payload: str) -> dict[str, Any]:
    try:
        parsed = json.loads(payload or "{}")
    except json.JSONDecodeError as exc:
        raise RenderValidationError(f"cannot parse ffprobe output: {payload[:200]!r}") from exc
    return parsed if isinstance(parsed, dict) else {}


def _as_float(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
