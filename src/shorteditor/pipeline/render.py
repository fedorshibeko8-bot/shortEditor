from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from shorteditor.core.config import RenderConfig, SubtitlesConfig
from shorteditor.core.statuses import ClipStatus, RenderStatus
from shorteditor.pipeline.download import SOURCE_FILENAME, CommandResult, run_command
from shorteditor.pipeline.dubbing import (
    DUBBING_CACHE_ROOT,
    dub_subtitle_lines,
    load_dubbing_meta,
)
from shorteditor.pipeline.subtitles import build_ass, write_ass
from shorteditor.pipeline.text import SubtitleLine, override_lines, postprocess
from shorteditor.pipeline.transcribe import Word, words_from_json
from shorteditor.pipeline.validation import (
    RenderValidationError,
    RenderValidator,
    ValidationReport,
)
from shorteditor.storage.repository import ClipRepository, RenderOptions, RenderRecord

RENDER_FILENAME = "render.mp4"
ASS_FILENAME = "subtitles.ass"
META_FILENAME = "meta.json"
META_SCHEMA_VERSION = 1
MAX_FPS = 60
SUPPORTED_SUBTITLE_MODES = frozenset({"karaoke", "lines"})
# Ниже этого зазора под исходником субтитры не помещаются без наезда на видео,
# и мы откатываемся к `margin_v_percent`.
MIN_BELOW_VIDEO_GAP_PX = 120
LINE_HEIGHT_RATIO = 1.2


class RenderError(RuntimeError):
    """The clip could not be rendered into a valid vertical video."""


@dataclass(frozen=True, slots=True)
class SourceInfo:
    """What the renderer needs to know about the source to lay out the frame."""

    fps: float
    width: int = 0
    height: int = 0


@dataclass(frozen=True, slots=True)
class FitOutcome:
    """How the finished file was squeezed under the Telegram size limit."""

    path: Path
    crf: int
    attempts: int
    size_bytes: int
    oversized: bool


class VideoRenderer(Protocol):
    """Replaceable ffmpeg backend; tests use a stub that writes a dummy file."""

    async def probe(self, source: Path) -> SourceInfo: ...

    async def render(
        self, source: Path, output: Path, *, fps: int | None, audio_track: Path | None = None
    ) -> Path: ...

    async def shrink(self, output: Path, *, crf: int) -> Path: ...


class ReviewNotifier(Protocol):
    """Delivers a finished render to the admin (moderation #2).

    Implemented in the bot layer so the pipeline stays free of Telegram markup.
    """

    async def send_for_review(
        self,
        clip_id: str,
        video: Path,
        *,
        version: int,
        dubbing: dict[str, object] | None = None,
    ) -> None: ...


def render_directory(config: RenderConfig, clip_id: str) -> Path:
    """Per-clip root; every render version lives in its own subdirectory."""
    return Path(config.directory) / clip_id


def render_version_directory(config: RenderConfig, clip_id: str, version: int) -> Path:
    if version < 1:
        raise ValueError("version must be at least 1")
    return render_directory(config, clip_id) / f"v{version}"


def utc_timestamp() -> str:
    """Second-precision UTC timestamp in the `...Z` form used across the DB."""
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def write_render_meta(path: Path, payload: dict[str, object]) -> Path:
    """Persist the render sidecar next to the video (`schema_version: 1`).

    Size and the *final* `crf` only existed in logs, so a shrunken render could
    not be told apart from an untouched one. The file mirrors the `render`
    block of §3.8 ТЗ; publication adds `clip`/`channel`/`published_at` later.
    """
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


def build_render_meta(
    *,
    clip_id: str,
    clip_url: str | None,
    version: int,
    file: str,
    fps: str,
    duration_sec: float | None,
    subtitles_mode: str,
    hook_text: str | None,
    fit: FitOutcome,
    config: RenderConfig,
    validation: ValidationReport | None = None,
    dubbing: dict[str, object] | None = None,
) -> dict[str, object]:
    """Render sidecar payload: the `render` block of the §3.8 schema.

    Dubbed clips carry the dubbing block too, so `meta.json` is schema v2;
    Russian clips keep v1 and the block stays absent.
    """
    payload: dict[str, object] = {
        "schema_version": 2 if dubbing is not None else META_SCHEMA_VERSION,
        "clip_id": clip_id,
        "clip_url": clip_url,
        "render": {
            "version": version,
            "file": file,
            "width": config.width,
            "height": config.height,
            "fps": fps,
            "duration_sec": duration_sec,
            "video_codec": config.video_codec,
            "audio_codec": config.audio_codec,
            "size_bytes": fit.size_bytes,
            "size_mb": round(fit.size_bytes / (1024 * 1024), 2),
            "size_limit_mb": config.max_size_mb,
            "crf": fit.crf,
            "crf_requested": config.crf,
            "crf_step": config.crf_step,
            "shrink_attempts": fit.attempts,
            "oversized": fit.oversized,
            "subtitles_mode": subtitles_mode,
            "hook_text": hook_text,
        },
        "created_at": utc_timestamp(),
    }
    if validation is not None:
        payload["validation"] = validation.as_meta()
    if dubbing is not None:
        payload["dubbing"] = dubbing
    return payload


def effective_subtitles_config(
    config: SubtitlesConfig,
    options: RenderOptions | None,
) -> SubtitlesConfig:
    """Apply moderation #2 overrides on top of the configured subtitle style."""
    if options is None:
        return config
    updates: dict[str, object] = {}
    if options.subtitles_mode is not None:
        if options.subtitles_mode not in SUPPORTED_SUBTITLE_MODES:
            raise RenderError(f"unsupported subtitles mode: {options.subtitles_mode}")
        updates["mode"] = options.subtitles_mode
    if options.hook_text is not None:
        hook_text = options.hook_text.strip()
        updates["hook"] = config.hook.model_copy(
            update={"enabled": bool(hook_text), "text": hook_text}
        )
    return config.model_copy(update=updates) if updates else config


def build_lines(
    words: list[Word],
    config: SubtitlesConfig,
    options: RenderOptions | None,
) -> list[SubtitleLine]:
    """Post-process the transcript, then apply an admin text rewrite if any."""
    lines = postprocess(
        words,
        max_chars_per_line=config.max_chars_per_line,
        max_words_per_line=config.max_words_per_line,
        fillers=config.fillers,
        max_word_seconds=config.max_word_seconds,
        pause_gap_seconds=config.pause_gap_seconds,
    )
    if options is None or options.text_override is None:
        return lines
    return override_lines(
        lines,
        options.text_override,
        max_chars_per_line=config.max_chars_per_line,
        max_words_per_line=config.max_words_per_line,
    )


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


def contained_bounds(
    frame_width: int,
    frame_height: int,
    source_width: int,
    source_height: int,
) -> tuple[int, int]:
    """Top and bottom edge of a `contain`-scaled source inside the vertical frame."""
    if source_width <= 0 or source_height <= 0:
        return 0, frame_height
    if source_width * frame_height >= source_height * frame_width:
        scaled_height = round(frame_width * source_height / source_width)
    else:
        scaled_height = frame_height
    scaled_height = max(1, min(scaled_height, frame_height))
    top = (frame_height - scaled_height) // 2
    return top, top + scaled_height


def subtitle_center_y(
    config: SubtitlesConfig,
    render_config: RenderConfig,
    source: SourceInfo,
    *,
    block_lines: int | None = None,
) -> int | None:
    """Vertical centre for the subtitle block, `None` to use `margin_v_percent`.

    With `placement: below_video` the block hangs directly under the source, on
    the blurred background: its top edge sits `gap_px` below the picture. When
    the source is tall enough that no usable gap is left (vertical clips), the
    caller falls back to the percentage position.
    """
    if config.placement == "percent":
        return None
    frame_height = render_config.height
    top, bottom = contained_bounds(render_config.width, frame_height, source.width, source.height)
    lines = max(1, block_lines or config.max_lines)
    half = round(config.font_size * LINE_HEIGHT_RATIO * lines / 2)
    if config.placement == "over_video":
        # Inside the picture, near its bottom edge: covers the baked-in English
        # captions instead of duplicating them on the blurred copy below.
        center = bottom - config.over_video_margin_px - half
        return max(top + half, min(bottom - half, center))
    available = frame_height - bottom
    if available < MIN_BELOW_VIDEO_GAP_PX:
        return None
    highest = frame_height - config.bottom_margin_px - half
    preferred = bottom + config.gap_px + half
    if preferred > highest:
        return None
    return preferred


def fonts_dir_argument(fonts_dir: Path | None, workdir: Path) -> str | None:
    """Path for the `fontsdir` option of the `ass` filter, `None` when unused.

    ffmpeg runs with `cwd` = version directory, so the font path is passed
    relative to it: that keeps the filtergraph free of Windows drive letters and
    of the escaping they would need.
    """
    if fonts_dir is None or not fonts_dir.is_dir():
        return None
    try:
        relative = os.path.relpath(fonts_dir.resolve(), workdir)
    except ValueError:  # different drives on Windows
        relative = str(fonts_dir.resolve())
    value = Path(relative).as_posix()
    if ":" in value:
        value = value.replace(":", r"\:")
    return value


def build_filter_graph(
    config: RenderConfig,
    *,
    fps: int | None,
    fonts_dir: str | None = None,
    background_crop_bottom: float = 0.0,
) -> str:
    """Blurred full-frame copy + untouched source (contain) + burned-in subtitles."""
    width, height = config.width, config.height
    subtitle_filter = f"ass={ASS_FILENAME}"
    if fonts_dir is not None:
        subtitle_filter = f"ass={ASS_FILENAME}:fontsdir={fonts_dir}"
    chains: list[str] = []
    if config.background_blur.enabled:
        blur = config.background_blur
        if blur.mode == "boxblur":
            effect = f"boxblur={blur.sigma}:1"
        else:
            effect = f"gblur=sigma={blur.sigma}"
        chains.append("[0:v]split=2[bg][fg]")
        background = "[bg]"
        if background_crop_bottom > 0:
            # The source's baked-in English captions are at the very bottom;
            # blurred at full height they stay readable and fight the Russian
            # text. Crop that strip before scaling the background.
            keep = max(0.5, 1.0 - background_crop_bottom)
            chains.append(f"[bg]crop=iw:trunc(ih*{keep:.4f}/2)*2:0:0[bgcrop]")
            background = "[bgcrop]"
        chains.append(
            f"{background}scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},{effect},setsar=1[bgv]"
        )
        chains.append(
            f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease,setsar=1[fgv]"
        )
        chains.append("[bgv][fgv]overlay=(W-w)/2:(H-h)/2[base]")
    else:
        chains.append(
            f"[0:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1[base]"
        )
    if fps is not None:
        chains.append(f"[base]fps={fps}[fpsv]")
        chains.append(f"[fpsv]{subtitle_filter}[vout]")
    else:
        chains.append(f"[base]{subtitle_filter}[vout]")
    return ";".join(chains)


def build_render_command(
    source: Path,
    output: Path,
    config: RenderConfig,
    *,
    fps: int | None,
    fonts_dir: str | None = None,
    audio_track: Path | None = None,
    background_crop_bottom: float = 0.0,
) -> list[str]:
    extra_input = ["-i", str(audio_track)] if audio_track is not None else []
    audio_map = ["-map", "1:a"] if audio_track is not None else ["-map", "0:a?"]
    return [
        config.ffmpeg_binary,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-i",
        str(source),
        *extra_input,
        "-filter_complex",
        build_filter_graph(
            config,
            fps=fps,
            fonts_dir=fonts_dir,
            background_crop_bottom=background_crop_bottom,
        ),
        "-map",
        "[vout]",
        *audio_map,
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


def parse_probe_output(payload: str) -> SourceInfo:
    """Read `width`/`height`/`r_frame_rate` out of ffprobe JSON output."""
    try:
        streams = json.loads(payload)["streams"]
        stream = streams[0]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise RenderError(f"cannot parse ffprobe output: {payload[:200]!r}") from exc
    try:
        width = int(stream["width"])
        height = int(stream["height"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RenderError(f"ffprobe reported no frame size: {payload[:200]!r}") from exc
    return SourceInfo(
        fps=parse_frame_rate(str(stream.get("r_frame_rate") or "")),
        width=width,
        height=height,
    )


def _command_failure(action: str, result: CommandResult) -> RenderError:
    tail = (result.stderr or result.stdout).strip().splitlines()[-3:]
    detail = " | ".join(line.strip() for line in tail) or f"exit code {result.returncode}"
    return RenderError(f"{action} failed: {detail}")


class FfmpegRenderer:
    """One-pass ffmpeg renderer: blur background, contain source, burn `ass=`."""

    def __init__(self, config: RenderConfig, *, fonts_dir: Path | None = None) -> None:
        self.config = config
        self.fonts_dir = fonts_dir

    async def probe(self, source: Path) -> SourceInfo:
        result = await run_command(
            [
                self.config.ffprobe_binary,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,r_frame_rate",
                "-of",
                "json",
                str(source),
            ],
            self.config.timeout_seconds,
        )
        if result.returncode != 0:
            raise _command_failure("ffprobe", result)
        return parse_probe_output(result.stdout)

    async def render(
        self, source: Path, output: Path, *, fps: int | None, audio_track: Path | None = None
    ) -> Path:
        # ffmpeg runs with cwd = output.parent so `ass=subtitles.ass` needs no
        # escaping; both paths must therefore be absolute, otherwise a relative
        # source resolves against the wrong directory.
        absolute_source = Path(source).resolve()
        absolute_output = Path(output).resolve()
        # Dubbing metadata stores cache paths relative to the bot's working
        # directory, while ffmpeg runs from the version directory. Resolve the
        # extra input here as well, or the dub track silently disappears.
        absolute_audio_track = Path(audio_track).resolve() if audio_track is not None else None
        absolute_output.parent.mkdir(parents=True, exist_ok=True)
        fonts = fonts_dir_argument(self.fonts_dir, absolute_output.parent)
        result = await run_command(
            build_render_command(
                absolute_source,
                absolute_output,
                self.config,
                fps=fps,
                fonts_dir=fonts,
                audio_track=absolute_audio_track,
                background_crop_bottom=0.14 if absolute_audio_track is not None else 0.0,
            ),
            self.config.timeout_seconds,
            cwd=absolute_output.parent,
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
    """Worker step: `rendering` -> versioned render -> admin review.

    Each run produces a new version directory (`v1`, `v2`, …), so a revision
    never overwrites the copy the admin already watched. A render that finished
    but was not delivered yet is reused instead of re-encoded, which keeps
    Telegram retries cheap.
    """

    def __init__(
        self,
        repository: ClipRepository,
        renderer: VideoRenderer,
        render_config: RenderConfig,
        subtitles_config: SubtitlesConfig,
        *,
        downloads_directory: str | Path,
        review_notifier: ReviewNotifier | None = None,
        validator: RenderValidator | None = None,
        dubbing_cache_root: str | Path = DUBBING_CACHE_ROOT,
    ) -> None:
        self.repository = repository
        self.renderer = renderer
        self.render_config = render_config
        self.subtitles_config = subtitles_config
        self.downloads_directory = Path(downloads_directory)
        self.review_notifier = review_notifier
        self.validator = validator
        self.dubbing_cache_root = Path(dubbing_cache_root)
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
        dubbing_block = load_dubbing_meta(clip_id, self.dubbing_cache_root)
        audio_track: Path | None = None
        if dubbing_block is not None and dubbing_block.get("mix_path"):
            candidate = Path(str(dubbing_block["mix_path"]))
            if candidate.is_file():
                audio_track = candidate

        options = await self.repository.load_render_options(clip_id)
        subtitles_config = effective_subtitles_config(self.subtitles_config, options)
        if dubbing_block is not None:
            # D-059: the dubbed clip speaks Russian TTS, so karaoke over the
            # English words is wrong — plain lines built from the spoken text.
            # D-069: the source already has baked-in English captions; put a
            # larger boxed Russian line inside the picture instead of a second
            # caption on the blurred copy below.
            subtitles_config = subtitles_config.model_copy(
                update={
                    "mode": "lines",
                    "placement": subtitles_config.dubbed_placement,
                    "font_size": subtitles_config.dubbed_font_size,
                    "max_chars_per_line": subtitles_config.dubbed_max_chars_per_line,
                    "max_words_per_line": subtitles_config.dubbed_max_words_per_line,
                    "max_lines": subtitles_config.dubbed_max_lines,
                    "boxed": subtitles_config.dubbed_boxed,
                }
            )
            lines = dub_subtitle_lines(dubbing_block, subtitles_config)
            if options is not None and options.text_override:
                self._logger.warning(
                    "render_text_override_ignored_for_dubbed_clip",
                    extra={
                        "event": "render_text_override_ignored_for_dubbed_clip",
                        "clip_id": clip_id,
                        "stage": "rendering",
                    },
                )
            if not lines:
                raise RenderError(f"dubbing block for {clip_id} has no spoken segments")
        else:
            lines = build_lines(words, subtitles_config, options)

        record = await self._undelivered_render(clip_id)
        if record is None:
            record = await self.repository.begin_render(clip_id)
            output = await self._render(
                clip_id,
                record.version,
                source,
                lines,
                subtitles_config,
                duration_sec=clip.duration_sec,
                clip_url=clip.clip_url,
                audio_track=audio_track,
                dubbing_block=dubbing_block,
            )
        else:
            output = Path(record.file_path or "")
            self._logger.info(
                "render_reused",
                extra={
                    "event": "render_reused",
                    "clip_id": clip_id,
                    "stage": "rendering",
                    "version": record.version,
                },
            )

        if self.review_notifier is not None:
            await self.review_notifier.send_for_review(
                clip_id, output, version=record.version, dubbing=dubbing_block
            )

        await self.repository.transition(clip_id, ClipStatus.SENT_FOR_REVIEW)
        await self.repository.mark_render_delivered(clip_id, record.version)
        self._logger.info(
            "render_succeeded",
            extra={
                "event": "render_succeeded",
                "clip_id": clip_id,
                "stage": "rendering",
                "version": record.version,
                "duration_ms": round((time.monotonic() - started) * 1000),
                "size_mb": round(output.stat().st_size / (1024 * 1024), 2),
                "subtitles_mode": subtitles_config.mode,
            },
        )

    async def _undelivered_render(self, clip_id: str) -> RenderRecord | None:
        """A version rendered but never sent to the admin — reuse it."""
        latest = await self.repository.latest_render(clip_id)
        if latest is None or latest.status is not RenderStatus.RENDERED:
            return None
        if not latest.file_path or not Path(latest.file_path).is_file():
            return None
        return latest

    async def _render(
        self,
        clip_id: str,
        version: int,
        source: Path,
        lines: list[SubtitleLine],
        subtitles_config: SubtitlesConfig,
        *,
        duration_sec: float | None,
        clip_url: str | None,
        audio_track: Path | None = None,
        dubbing_block: dict[str, object] | None = None,
    ) -> Path:
        workdir = render_version_directory(self.render_config, clip_id, version)
        workdir.mkdir(parents=True, exist_ok=True)
        source_info = await self.renderer.probe(source)
        center_y = subtitle_center_y(subtitles_config, self.render_config, source_info)
        write_ass(
            workdir / ASS_FILENAME,
            build_ass(
                lines,
                subtitles_config,
                width=self.render_config.width,
                height=self.render_config.height,
                center_y=center_y,
            ),
        )

        fps = resolve_fps(source_info.fps, self.render_config)
        output = workdir / RENDER_FILENAME
        report: ValidationReport | None = None
        try:
            # Stubs in older tests implement the original signature; only pass
            # the extra input when a dub track was actually prepared.
            audio_kwargs = {} if audio_track is None else {"audio_track": audio_track}
            await self.renderer.render(source, output, fps=fps, **audio_kwargs)
            fit = await self._fit_size(output)
            output = fit.path
            if self.validator is not None:
                report = await self.validator(
                    output,
                    source=source,
                    expected_duration=duration_sec,
                )
        except Exception as exc:
            output.unlink(missing_ok=True)
            (workdir / RENDER_FILENAME).unlink(missing_ok=True)
            if isinstance(exc, RenderValidationError):
                await self.repository.fail_render(clip_id, version, str(exc))
            raise

        if not output.is_file() or fit.size_bytes == 0:
            raise RenderError(f"ffmpeg produced no output for clip {clip_id}")

        hook = subtitles_config.hook
        fps_value = str(fps if fps is not None else round(source_info.fps, 3))
        hook_text = hook.text if hook.enabled and hook.text else None
        await self.repository.complete_render(
            clip_id,
            version,
            file_path=str(output),
            width=self.render_config.width,
            height=self.render_config.height,
            fps=fps_value,
            duration_sec=duration_sec,
            size_bytes=fit.size_bytes,
            crf=fit.crf,
            subtitles_mode=subtitles_config.mode,
            hook_text=hook_text,
            video_codec=None if report is None else report.video_codec,
            audio_codec=None if report is None else report.audio_codec,
        )
        write_render_meta(
            workdir / META_FILENAME,
            build_render_meta(
                clip_id=clip_id,
                clip_url=clip_url,
                version=version,
                file=output.name,
                fps=fps_value,
                duration_sec=duration_sec,
                subtitles_mode=subtitles_config.mode,
                hook_text=hook_text,
                fit=fit,
                config=self.render_config,
                validation=report,
                dubbing=dubbing_block,
            ),
        )
        self._logger.info(
            "subtitles_positioned",
            extra={
                "event": "subtitles_positioned",
                "clip_id": clip_id,
                "stage": "rendering",
                "placement": subtitles_config.placement,
                "center_y": center_y,
                "source_width": source_info.width,
                "source_height": source_info.height,
            },
        )
        self._logger.info(
            "render_meta_written",
            extra={
                "event": "render_meta_written",
                "clip_id": clip_id,
                "stage": "rendering",
                "version": version,
                "size_mb": round(fit.size_bytes / (1024 * 1024), 2),
                "crf": fit.crf,
                "shrink_attempts": fit.attempts,
                "oversized": fit.oversized,
            },
        )
        return output

    async def _fit_size(self, output: Path) -> FitOutcome:
        """Re-encode up to `max_size_retries` times until the file fits the limit.

        An oversized result is not an error: the render is still delivered, just
        as a document instead of a video, so moderation #2 keeps working.
        """
        limit = self.render_config.max_size_mb * 1024 * 1024
        crf = self.render_config.crf
        attempts = 0
        for _ in range(self.render_config.max_size_retries):
            size = output.stat().st_size if output.is_file() else 0
            if size <= limit:
                return FitOutcome(output, crf, attempts, size, oversized=False)
            crf += self.render_config.crf_step
            output = await self.renderer.shrink(output, crf=crf)
            attempts += 1
            self._logger.info(
                "render_resized",
                extra={
                    "event": "render_resized",
                    "stage": "rendering",
                    "crf": crf,
                    "attempt": attempts,
                    "size_mb": round(output.stat().st_size / (1024 * 1024), 2)
                    if output.is_file()
                    else 0,
                },
            )
        size = output.stat().st_size if output.is_file() else 0
        oversized = size > limit
        if oversized:
            self._logger.warning(
                "render_oversized",
                extra={
                    "event": "render_oversized",
                    "stage": "rendering",
                    "size_mb": round(size / (1024 * 1024), 2),
                    "limit_mb": self.render_config.max_size_mb,
                    "crf": crf,
                    "attempts": attempts,
                },
            )
        return FitOutcome(output, crf, attempts, size, oversized)
