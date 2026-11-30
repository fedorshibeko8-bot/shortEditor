from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Protocol

from shorteditor.core.config import RenderConfig, SubtitlesConfig
from shorteditor.core.statuses import ClipStatus
from shorteditor.pipeline.download import SOURCE_FILENAME, CommandResult, run_command
from shorteditor.pipeline.subtitles import build_ass, write_ass
from shorteditor.pipeline.text import postprocess
from shorteditor.pipeline.transcribe import words_from_json
from shorteditor.storage.repository import ClipRepository

RENDER_FILENAME = "render.mp4"
ASS_FILENAME = "subtitles.ass"
MAX_FPS = 60


class RenderError(RuntimeError):
    """The clip could not be rendered into a valid vertical video."""


class VideoRenderer(Protocol):
    """Replaceable ffmpeg backend; tests use a stub that writes a dummy file."""

    async def probe_fps(self, source: Path) -> float: ...

    async def render(self, source: Path, output: Path, *, fps: int | None) -> Path: ...

    async def shrink(self, output: Path, *, crf: int) -> Path: ...


def render_directory(config: RenderConfig, clip_id: str) -> Path:
    return Path(config.directory) / clip_id


def resolve_fps(source_fps: float, config: RenderConfig) -> int | None:
    """Target frame rate; `None` means keep the source rate (already ≤ 60)."""
    if isinstance(config.fps, int):
        return config.fps
    if source_fps <= 0:
        return None
    if source_fps > MAX_FPS:
        return MAX_FPS
    if config.downsample_60fps_to_30 and source_fps >= 59:
        return 30
    return None


def build_filter_graph(config: RenderConfig, *, fps: int | None) -> str:
    """Blurred full-frame copy + untouched source (contain) + burned-in subtitles."""
    width, height = config.width, config.height
    chains: list[str] = []
    if config.background_blur.enabled:
        blur = config.background_blur
        if blur.mode == "boxblur":
            effect = f"boxblur={blur.sigma}:1"
        else:
            effect = f"gblur=sigma={blur.sigma}"
        chains.append("[0:v]split=2[bg][fg]")
        chains.append(
            f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},{effect},setsar=1[bgv]"
        )
        chains.append(
            f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease,"
            "setsar=1[fgv]"
        )
        chains.append("[bgv][fgv]overlay=(W-w)/2:(H-h)/2[base]")
    else:
        chains.append(
            f"[0:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1[base]"
        )
    if fps is not None:
        chains.append(f"[base]fps={fps}[fpsv]")
        chains.append(f"[fpsv]ass={ASS_FILENAME}[vout]")
    else:
        chains.append(f"[base]ass={ASS_FILENAME}[vout]")
    return ";".join(chains)


def build_render_command(
    source: Path,
    output: Path,
    config: RenderConfig,
    *,
    fps: int | None,
) -> list[str]:
    return [
        config.ffmpeg_binary,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-i",
        str(source),
        "-filter_complex",
        build_filter_graph(config, fps=fps),
        "-map",
        "[vout]",
        "-map",
        "0:a?",
        "-c:v",
        config.video_codec,
        "-preset",
        config.preset,
        "-crf",
        str(config.crf),
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        config.audio_codec,
        "-b:a",
        config.audio_bitrate,
        "-movflags",
        "+faststart",
        str(output),
    ]


def build_shrink_command(
    source: Path,
    output: Path,
    config: RenderConfig,
    *,
    crf: int,
) -> list[str]:
    return [
        config.ffmpeg_binary,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-i",
        str(source),
        "-c:v",
        config.video_codec,
        "-preset",
        config.preset,
        "-crf",
        str(crf),
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        str(output),
    ]


def parse_frame_rate(payload: str) -> float:
    """Parse ffprobe `r_frame_rate` (`30000/1001`) into frames per second."""
    value = payload.strip().splitlines()[0] if payload.strip() else ""
    numerator, _, denominator = value.partition("/")
    try:
        fps = float(numerator) / (float(denominator) if denominator else 1.0)
    except (ValueError, ZeroDivisionError) as exc:
        raise RenderError(f"cannot parse frame rate: {payload!r}") from exc
    if fps <= 0:
        raise RenderError(f"invalid frame rate: {payload!r}")
    return fps


def _command_failure(action: str, result: CommandResult) -> RenderError:
    tail = (result.stderr or result.stdout).strip().splitlines()[-3:]
    detail = " | ".join(line.strip() for line in tail) or f"exit code {result.returncode}"
    return RenderError(f"{action} failed: {detail}")


class FfmpegRenderer:
    """One-pass ffmpeg renderer: blur background, contain source, burn `ass=`."""

    def __init__(self, config: RenderConfig) -> None:
        self.config = config

    async def probe_fps(self, source: Path) -> float:
        result = await run_command(
            [
                self.config.ffprobe_binary,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=r_frame_rate",
                "-of",
                "default=nw=1:nk=1",
                str(source),
            ],
            self.config.timeout_seconds,
        )
        if result.returncode != 0:
            raise _command_failure("ffprobe", result)
        return parse_frame_rate(result.stdout)

    async def render(self, source: Path, output: Path, *, fps: int | None) -> Path:
        output.parent.mkdir(parents=True, exist_ok=True)
        result = await run_command(
            build_render_command(source, output, self.config, fps=fps),
            self.config.timeout_seconds,
            cwd=output.parent,
        )
        if result.returncode != 0:
            raise _command_failure("ffmpeg render", result)
        return output

    async def shrink(self, output: Path, *, crf: int) -> Path:
        temporary = output.with_name(f"{output.stem}.crf{crf}{output.suffix}")
        result = await run_command(
            build_shrink_command(output, temporary, self.config, crf=crf),
            self.config.timeout_seconds,
        )
        if result.returncode != 0:
            temporary.unlink(missing_ok=True)
            raise _command_failure("ffmpeg shrink", result)
        os.replace(temporary, output)
        return output


class RenderStep:
    """Worker step: `rendering` -> .ass + one ffmpeg pass -> `sent_for_review`."""

    def __init__(
        self,
        repository: ClipRepository,
        renderer: VideoRenderer,
        render_config: RenderConfig,
        subtitles_config: SubtitlesConfig,
        *,
        downloads_directory: str | Path,
    ) -> None:
        self.repository = repository
        self.renderer = renderer
        self.render_config = render_config
        self.subtitles_config = subtitles_config
        self.downloads_directory = Path(downloads_directory)
        self._logger = logging.getLogger(__name__)

    async def __call__(self, clip_id: str) -> None:
        started = time.monotonic()
        clip = await self.repository.get_clip(clip_id)
        if clip is None:
            raise RenderError(f"clip {clip_id} not found")
        if clip.status is not ClipStatus.RENDERING:
            raise RenderError(f"clip {clip_id} is in {clip.status.value}, expected rendering")

        transcript = await self.repository.load_transcript(clip_id)
        if transcript is None:
            raise RenderError(f"clip {clip_id} has no stored transcript")
        words = words_from_json(transcript)
        if not words:
            raise RenderError(f"clip {clip_id} has an empty transcript")

        source = self.downloads_directory / clip_id / SOURCE_FILENAME
        if not source.is_file():
            raise RenderError(f"source video is missing for clip {clip_id}")

        workdir = render_directory(self.render_config, clip_id)
        workdir.mkdir(parents=True, exist_ok=True)
        lines = postprocess(
            words,
            max_chars_per_line=self.subtitles_config.max_chars_per_line,
            max_words_per_line=self.subtitles_config.max_words_per_line,
            fillers=self.subtitles_config.fillers,
        )
        write_ass(
            workdir / ASS_FILENAME,
            build_ass(
                lines,
                self.subtitles_config,
                width=self.render_config.width,
                height=self.render_config.height,
            ),
        )

        fps = resolve_fps(await self.renderer.probe_fps(source), self.render_config)
        output = workdir / RENDER_FILENAME
        try:
            await self.renderer.render(source, output, fps=fps)
            output = await self._fit_size(output)
        except Exception:
            output.unlink(missing_ok=True)
            raise

        if not output.is_file() or output.stat().st_size == 0:
            raise RenderError(f"ffmpeg produced no output for clip {clip_id}")

        await self.repository.transition(clip_id, ClipStatus.SENT_FOR_REVIEW)
        self._logger.info(
            "render_succeeded",
            extra={
                "event": "render_succeeded",
                "clip_id": clip_id,
                "stage": "rendering",
                "duration_ms": round((time.monotonic() - started) * 1000),
                "fps": fps,
                "size_mb": round(output.stat().st_size / (1024 * 1024), 2),
            },
        )

    async def _fit_size(self, output: Path) -> Path:
        limit = self.render_config.max_size_mb * 1024 * 1024
        crf = self.render_config.crf
        for _ in range(self.render_config.max_size_retries):
            size = output.stat().st_size if output.is_file() else 0
            if size <= limit:
                return output
            crf += self.render_config.crf_step
            output = await self.renderer.shrink(output, crf=crf)
            self._logger.info(
                "render_resized",
                extra={
                    "event": "render_resized",
                    "stage": "rendering",
                    "crf": crf,
                    "size_mb": round(output.stat().st_size / (1024 * 1024), 2)
                    if output.is_file()
                    else 0,
                },
            )
        if output.is_file() and output.stat().st_size > limit:
            self._logger.warning(
                "render_oversized",
                extra={
                    "event": "render_oversized",
                    "stage": "rendering",
                    "size_mb": round(output.stat().st_size / (1024 * 1024), 2),
                    "limit_mb": self.render_config.max_size_mb,
                },
            )
        return output
