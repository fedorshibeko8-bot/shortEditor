from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from shorteditor.bot.notifications import TelegramReviewNotifier
from shorteditor.core.config import RenderConfig, SubtitlesConfig
from shorteditor.core.statuses import ClipStatus, RenderStatus
from shorteditor.pipeline.download import SOURCE_FILENAME
from shorteditor.pipeline.render import (
    ASS_FILENAME,
    META_FILENAME,
    RENDER_FILENAME,
    FfmpegRenderer,
    RenderError,
    RenderStep,
    SourceInfo,
    build_filter_graph,
    build_render_command,
    build_shrink_command,
    contained_bounds,
    fonts_dir_argument,
    parse_frame_rate,
    parse_probe_output,
    render_directory,
    resolve_fps,
    subtitle_center_y,
)
from shorteditor.pipeline.text import TextOverrideError
from shorteditor.pipeline.transcribe import TranscriptionError, Word, words_to_json
from shorteditor.pipeline.validation import RenderValidationError, ValidationReport
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository, RenderOptions


def config(**overrides: object) -> RenderConfig:
    values: dict[str, object] = {
        "width": 1080,
        "height": 1920,
        "fps": "auto",
        "video_codec": "libx264",
        "preset": "medium",
        "crf": 20,
        "audio_codec": "aac",
        "audio_bitrate": "192k",
        "max_size_mb": 45,
        "crf_step": 4,
        "max_size_retries": 2,
    }
    values.update(overrides)
    return RenderConfig(**values)  # type: ignore[arg-type]


def transcript() -> str:
    return words_to_json(
        [
            Word(0.0, 0.4, "Привет"),
            Word(0.4, 0.8, "мир"),
            Word(0.8, 1.2, "это"),
            Word(1.2, 1.6, "тестовый"),
            Word(1.6, 2.0, "ролик"),
            Word(2.0, 2.4, "клип"),
        ]
    )


class FakeRenderer:
    def __init__(
        self,
        *,
        fps: float = 30.0,
        width: int = 1920,
        height: int = 1080,
        size: int = 4096,
        shrink_size: int = 1024,
        fail: Exception | None = None,
    ) -> None:
        self.fps = fps
        self.width = width
        self.height = height
        self.size = size
        self.shrink_size = shrink_size
        self.fail = fail
        self.rendered: list[int | None] = []
        self.crfs: list[int] = []

    async def probe(self, source: Path) -> SourceInfo:
        return SourceInfo(fps=self.fps, width=self.width, height=self.height)

    async def render(self, source: Path, output: Path, *, fps: int | None) -> Path:
        self.rendered.append(fps)
        if self.fail is not None:
            raise self.fail
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"x" * self.size)
        return output

    async def shrink(self, output: Path, *, crf: int) -> Path:
        self.crfs.append(crf)
        output.write_bytes(b"x" * self.shrink_size)
        return output


async def prepare_clip(
    tmp_path: Path,
    *,
    status: ClipStatus = ClipStatus.RENDERING,
    payload: str | None = None,
    with_source: bool = True,
) -> ClipRepository:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("clip-1")
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
        ClipStatus.RENDERING,
    ):
        await repository.transition("clip-1", target)
        if target is status:
            break
    await repository.save_transcript("clip-1", transcript() if payload is None else payload)
    if with_source:
        source = tmp_path / "downloads" / "clip-1" / "source.mp4"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"fake video")
    return repository


def make_step(
    repository: ClipRepository,
    renderer: FakeRenderer,
    tmp_path: Path,
    *,
    render_config: RenderConfig | None = None,
    notifier: object | None = None,
    validator: object | None = None,
) -> RenderStep:
    return RenderStep(
        repository,
        renderer,
        render_config or config(directory=str(tmp_path / "rendered")),
        SubtitlesConfig(),
        downloads_directory=tmp_path / "downloads",
        review_notifier=notifier,  # type: ignore[arg-type]
        validator=validator,  # type: ignore[arg-type]
    )


class FakeNotifier:
    def __init__(self, *, fail_first: bool = False) -> None:
        self.calls: list[tuple[str, Path, int]] = []
        self.fail_first = fail_first

    async def send_for_review(
        self,
        clip_id: str,
        video: Path,
        *,
        version: int,
        dubbing: dict[str, object] | None = None,
    ) -> None:
        if self.fail_first and not self.calls:
            self.calls.append((clip_id, video, version))
            raise RuntimeError("telegram is down")
        self.calls.append((clip_id, video, version))


@pytest.mark.parametrize(
    ("source_fps", "overrides", "expected"),
    [
        (30.0, {}, None),
        (59.94, {}, None),
        (120.0, {}, 60),
        (60.0, {"downsample_60fps_to_30": True}, 30),
        (30.0, {"downsample_60fps_to_30": True}, None),
        (120.0, {"downsample_60fps_to_30": True}, 60),
        (0.0, {}, None),
        (30.0, {"fps": 25}, 25),
        (60.0, {"fps": 30}, 30),
    ],
)
def test_resolve_fps(
    source_fps: float,
    overrides: dict[str, object],
    expected: int | None,
) -> None:
    assert resolve_fps(source_fps, config(**overrides)) == expected


def test_contained_bounds_centers_source_by_aspect() -> None:
    # 16:9 in a 1080x1920 frame: full width, 608 px tall, centred.
    assert contained_bounds(1080, 1920, 2560, 1440) == (656, 1264)
    # 4:5 source is still wider than the frame, so it fits by width.
    assert contained_bounds(1080, 1920, 1080, 1350) == (285, 1635)
    # vertical source fills the frame completely.
    assert contained_bounds(1080, 1920, 1080, 1920) == (0, 1920)
    # unknown geometry must not crash the render.
    assert contained_bounds(1080, 1920, 0, 0) == (0, 1920)


def test_subtitle_center_y_hangs_block_right_under_wide_source() -> None:
    subs = SubtitlesConfig()
    render_config = config()

    center = subtitle_center_y(subs, render_config, SourceInfo(30.0, 2560, 1440))

    # video ends at y=1264; the block starts gap_px below it, not in the middle
    half = round(subs.font_size * 1.2 * subs.max_lines / 2)
    assert center == 1264 + subs.gap_px + half
    assert center - half == 1264 + subs.gap_px


def test_subtitle_center_y_keeps_block_above_bottom_edge() -> None:
    subs = SubtitlesConfig()
    center = subtitle_center_y(subs, config(), SourceInfo(30.0, 1080, 1350))

    # 4:5 source leaves only 285 px: the block is clamped, not pushed off-frame
    assert center is not None
    half = round(subs.font_size * 1.2 * subs.max_lines / 2)
    assert center + half <= 1920 - subs.bottom_margin_px


def test_subtitle_center_y_over_video_stays_inside_the_picture() -> None:
    subs = SubtitlesConfig(placement="over_video")
    source = SourceInfo(30.0, 2560, 1440)

    center = subtitle_center_y(subs, config(), source)

    top, bottom = contained_bounds(1080, 1920, source.width, source.height)
    half = round(subs.font_size * 1.2 * subs.max_lines / 2)
    assert center == bottom - subs.over_video_margin_px - half
    assert top + half <= center <= bottom - half


def test_subtitle_center_y_falls_back_for_vertical_source() -> None:
    assert subtitle_center_y(SubtitlesConfig(), config(), SourceInfo(30.0, 1080, 1920)) is None
    assert (
        subtitle_center_y(
            SubtitlesConfig(placement="percent"), config(), SourceInfo(30.0, 2560, 1440)
        )
        is None
    )


def test_parse_probe_output_reads_size_and_rate() -> None:
    payload = '{"streams": [{"width": 2560, "height": 1440, "r_frame_rate": "60/1"}]}'
    info = parse_probe_output(payload)

    assert (info.width, info.height) == (2560, 1440)
    assert info.fps == pytest.approx(60.0)

    with pytest.raises(RenderError, match="cannot parse"):
        parse_probe_output("not json")
    with pytest.raises(RenderError, match="no frame size"):
        parse_probe_output('{"streams": [{"r_frame_rate": "30/1"}]}')


def test_filter_graph_blurs_background_and_keeps_source_contain() -> None:
    graph = build_filter_graph(config(), fps=None)

    assert "[0:v]split=2[bg][fg]" in graph
    assert "scale=1080:1920:force_original_aspect_ratio=increase" in graph
    assert "crop=1080:1920,gblur=sigma=20" in graph
    assert "force_original_aspect_ratio=decrease" in graph
    assert "overlay=(W-w)/2:(H-h)/2[base]" in graph
    assert "[base]ass=subtitles.ass[vout]" in graph
    assert "fps=" not in graph


def test_filter_graph_supports_boxblur_pad_and_fps() -> None:
    graph = build_filter_graph(
        config(
            background_blur={"enabled": False, "mode": "boxblur", "sigma": 20},
        ),
        fps=30,
    )

    assert "pad=1080:1920" in graph
    assert "gblur" not in graph
    assert "[base]fps=30[fpsv]" in graph
    assert "[fpsv]ass=subtitles.ass[vout]" in graph

    box = build_filter_graph(
        config(background_blur={"enabled": True, "mode": "boxblur", "sigma": 12}),
        fps=None,
    )
    assert "boxblur=12:1" in box


def test_filter_graph_passes_project_fonts_directory() -> None:
    graph = build_filter_graph(config(), fps=None, fonts_dir="../fonts")

    assert "[base]ass=subtitles.ass:fontsdir=../fonts[vout]" in graph


def test_fonts_dir_argument_is_relative_to_version_directory(tmp_path: Path) -> None:
    fonts = tmp_path / "assets" / "fonts"
    fonts.mkdir(parents=True)
    workdir = tmp_path / "rendered" / "clip-1" / "v1"
    workdir.mkdir(parents=True)

    assert fonts_dir_argument(fonts, workdir) == "../../../assets/fonts"


def test_fonts_dir_argument_skips_missing_directory(tmp_path: Path) -> None:
    assert fonts_dir_argument(None, tmp_path) is None
    assert fonts_dir_argument(tmp_path / "missing", tmp_path) is None


def test_render_command_encodes_vertical_video(tmp_path: Path) -> None:
    source = tmp_path / "source.mp4"
    output = tmp_path / "render.mp4"

    command = build_render_command(source, output, config(), fps=30)

    assert command[0] == "ffmpeg"
    assert command[command.index("-filter_complex") + 1].startswith("[0:v]split=2")
    assert command[command.index("-map") + 1] == "[vout]"
    assert command[command.index("-c:v") + 1] == "libx264"
    assert command[command.index("-preset") + 1] == "medium"
    assert command[command.index("-crf") + 1] == "20"
    assert command[command.index("-pix_fmt") + 1] == "yuv420p"
    assert command[command.index("-c:a") + 1] == "aac"
    assert command[command.index("-b:a") + 1] == "192k"
    assert command[command.index("-movflags") + 1] == "+faststart"
    assert command[-1] == str(output)


def test_dubbed_render_crops_the_caption_strip_from_the_background(tmp_path: Path) -> None:
    command = build_render_command(
        tmp_path / "source.mp4",
        tmp_path / "render.mp4",
        config(),
        fps=30,
        audio_track=tmp_path / "mixed.wav",
        background_crop_bottom=0.14,
    )

    graph = command[command.index("-filter_complex") + 1]
    assert "[bg]crop=iw:trunc(ih*0.8600/2)*2:0:0[bgcrop]" in graph
    assert "[bgcrop]scale=1080:1920" in graph


def test_shrink_command_reencodes_video_only(tmp_path: Path) -> None:
    command = build_shrink_command(
        tmp_path / "render.mp4", tmp_path / "next.mp4", config(), crf=24
    )

    assert command[command.index("-crf") + 1] == "24"
    assert command[command.index("-c:a") + 1] == "copy"
    assert command[command.index("-movflags") + 1] == "+faststart"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ("30/1\n", 30.0),
        ("30000/1001\n", pytest.approx(29.97, abs=0.01)),
        ("60", 60.0),
    ],
)
def test_parse_frame_rate(payload: str, expected: float) -> None:
    assert parse_frame_rate(payload) == expected


@pytest.mark.parametrize("payload", ["", "0/0", "abc"])
def test_parse_frame_rate_rejects_garbage(payload: str) -> None:
    with pytest.raises(RenderError):
        parse_frame_rate(payload)


def test_render_directory_is_deterministic() -> None:
    assert render_directory(config(directory="data/rendered"), "abc") == Path(
        "data/rendered/abc"
    )


@pytest.mark.asyncio
async def test_step_renders_and_moves_to_review(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path)
    renderer = FakeRenderer()

    await make_step(repository, renderer, tmp_path)("clip-1")

    assert await repository.get_status("clip-1") == ClipStatus.SENT_FOR_REVIEW
    workdir = tmp_path / "rendered" / "clip-1" / "v1"
    assert (workdir / RENDER_FILENAME).is_file()
    ass = (workdir / ASS_FILENAME).read_text(encoding="utf-8")
    assert "Dialogue:" in ass
    assert "\\k" in ass
    assert renderer.rendered == [None]


@pytest.mark.asyncio
async def test_step_passes_resolved_fps_to_renderer(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path)
    renderer = FakeRenderer(fps=120.0)

    await make_step(repository, renderer, tmp_path)("clip-1")

    assert renderer.rendered == [60]


@pytest.mark.asyncio
async def test_step_rejects_missing_or_empty_transcript(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path, payload="[]")

    with pytest.raises(RenderError, match="empty transcript"):
        await make_step(repository, FakeRenderer(), tmp_path)("clip-1")

    repository = await prepare_clip(tmp_path / "other", payload="not json")
    with pytest.raises(TranscriptionError):
        await make_step(repository, FakeRenderer(), tmp_path / "other")("clip-1")


@pytest.mark.asyncio
async def test_step_rejects_wrong_status_and_missing_source(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path, status=ClipStatus.TRANSCRIBING)
    with pytest.raises(RenderError, match="expected rendering"):
        await make_step(repository, FakeRenderer(), tmp_path)("clip-1")

    repository = await prepare_clip(tmp_path / "other", with_source=False)
    with pytest.raises(RenderError, match="source video is missing"):
        await make_step(repository, FakeRenderer(), tmp_path / "other")("clip-1")


@pytest.mark.asyncio
async def test_step_cleans_partial_output_on_render_failure(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path)
    renderer = FakeRenderer(fail=RenderError("boom"))

    with pytest.raises(RenderError, match="boom"):
        await make_step(repository, renderer, tmp_path)("clip-1")

    assert not (tmp_path / "rendered" / "clip-1" / RENDER_FILENAME).exists()
    assert await repository.get_status("clip-1") == ClipStatus.RENDERING


class StubValidator:
    """Stands in for `RenderValidator`; records what the step asked it to check."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[Path, Path | None, float | None]] = []

    async def __call__(
        self,
        path: Path,
        *,
        source: Path | None = None,
        expected_duration: float | None = None,
    ) -> ValidationReport:
        self.calls.append((path, source, expected_duration))
        if self.error is not None:
            raise self.error
        return ValidationReport(
            width=1080,
            height=1920,
            duration_sec=2.4,
            video_codec="h264",
            audio_codec="aac",
            ssim=0.97,
        )


@pytest.mark.asyncio
async def test_step_records_validation_metrics(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path)
    validator = StubValidator()

    await make_step(repository, FakeRenderer(), tmp_path, validator=validator)("clip-1")

    assert len(validator.calls) == 1
    checked_path, checked_source, checked_duration = validator.calls[0]
    assert checked_path.name == RENDER_FILENAME
    assert checked_source is not None and checked_source.name == SOURCE_FILENAME
    # The step forwards the clip duration; the validator falls back to the
    # source file when it is missing, which is why None is acceptable here.
    assert checked_duration is None

    meta = json.loads((tmp_path / "rendered" / "clip-1" / "v1" / META_FILENAME).read_text("utf-8"))
    assert meta["validation"]["ssim"] == pytest.approx(0.97)
    assert meta["validation"]["video_codec"] == "h264"

    record = await repository.latest_render("clip-1")
    assert record is not None
    assert (record.video_codec, record.audio_codec) == ("h264", "aac")
    assert await repository.get_status("clip-1") == ClipStatus.SENT_FOR_REVIEW


@pytest.mark.asyncio
async def test_step_fails_render_version_when_validation_rejects(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path)
    notifier = FakeNotifier()
    validator = StubValidator(
        error=RenderValidationError("render is 720x1280, expected 1080x1920")
    )

    with pytest.raises(RenderValidationError, match="720x1280"):
        await make_step(
            repository,
            FakeRenderer(),
            tmp_path,
            notifier=notifier,
            validator=validator,
        )("clip-1")

    # The admin never sees the bad file and the clip stays queued for a retry.
    assert notifier.calls == []
    assert await repository.get_status("clip-1") == ClipStatus.RENDERING
    record = await repository.latest_render("clip-1")
    assert record is not None
    assert record.status is RenderStatus.FAILED
    assert "720x1280" in (record.comment or "")
    assert not (tmp_path / "rendered" / "clip-1" / "v1" / RENDER_FILENAME).exists()


@pytest.mark.asyncio
async def test_step_shrinks_oversized_render_until_it_fits(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path)
    renderer = FakeRenderer(size=2 * 1024 * 1024, shrink_size=512 * 1024)

    await make_step(
        repository,
        renderer,
        tmp_path,
        render_config=config(directory=str(tmp_path / "rendered"), max_size_mb=1),
    )("clip-1")

    assert renderer.crfs == [24]
    assert (
        tmp_path / "rendered" / "clip-1" / "v1" / RENDER_FILENAME
    ).stat().st_size == 512 * 1024
    assert await repository.get_status("clip-1") == ClipStatus.SENT_FOR_REVIEW

    meta = json.loads((tmp_path / "rendered" / "clip-1" / "v1" / META_FILENAME).read_text("utf-8"))
    assert meta["render"]["size_bytes"] == 512 * 1024
    assert meta["render"]["crf"] == 24
    assert meta["render"]["crf_requested"] == 20
    assert meta["render"]["shrink_attempts"] == 1
    assert meta["render"]["oversized"] is False


@pytest.mark.asyncio
async def test_step_gives_up_after_max_shrink_attempts(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path)
    renderer = FakeRenderer(size=2 * 1024 * 1024, shrink_size=2 * 1024 * 1024)

    await make_step(
        repository,
        renderer,
        tmp_path,
        render_config=config(directory=str(tmp_path / "rendered"), max_size_mb=1),
    )("clip-1")

    assert renderer.crfs == [24, 28]
    assert await repository.get_status("clip-1") == ClipStatus.SENT_FOR_REVIEW

    meta = json.loads((tmp_path / "rendered" / "clip-1" / "v1" / META_FILENAME).read_text("utf-8"))
    assert meta["render"]["crf"] == 28
    assert meta["render"]["shrink_attempts"] == 2
    assert meta["render"]["oversized"] is True


class RecordingBot:
    """Just enough of `Bot` to see which method the review notifier picked."""

    def __init__(self) -> None:
        self.videos: list[str] = []
        self.documents: list[str] = []
        self.captions: list[str] = []

    async def send_video(self, chat_id: int, document: object, **kwargs: object) -> SimpleNamespace:
        self.videos.append(str(getattr(document, "path", "")))
        self.captions.append(str(kwargs.get("caption") or ""))
        return SimpleNamespace(message_id=1)

    async def send_document(
        self, chat_id: int, document: object, **kwargs: object
    ) -> SimpleNamespace:
        self.documents.append(str(getattr(document, "path", "")))
        self.captions.append(str(kwargs.get("caption") or ""))
        return SimpleNamespace(message_id=2)


@pytest.mark.asyncio
async def test_oversized_render_goes_as_document_and_keeps_status(tmp_path: Path) -> None:
    """2 усадки не помогли → документ + предупреждение, клип всё равно на модерации."""
    repository = await prepare_clip(tmp_path)
    renderer = FakeRenderer(size=2 * 1024 * 1024, shrink_size=2 * 1024 * 1024)
    bot = RecordingBot()
    notifier = TelegramReviewNotifier(
        bot,  # type: ignore[arg-type]
        [111],
        repository,
        SubtitlesConfig(),
        video_limit_mb=1,
    )

    await make_step(
        repository,
        renderer,
        tmp_path,
        render_config=config(directory=str(tmp_path / "rendered"), max_size_mb=1),
        notifier=notifier,
    )("clip-1")

    assert renderer.crfs == [24, 28]
    assert bot.videos == []
    assert len(bot.documents) == 1
    assert "⚠️ Файл больше 1 МБ — отправлен документом." in bot.captions[0]
    assert await repository.get_status("clip-1") == ClipStatus.SENT_FOR_REVIEW

    meta = json.loads((tmp_path / "rendered" / "clip-1" / "v1" / META_FILENAME).read_text("utf-8"))
    assert meta["render"]["oversized"] is True
    assert meta["render"]["size_bytes"] == 2 * 1024 * 1024
    assert meta["render"]["crf"] == 28


FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


@pytest.mark.skipif(not FFMPEG or not FFPROBE, reason="ffmpeg/ffprobe not installed")
@pytest.mark.asyncio
async def test_ffmpeg_renderer_produces_vertical_video(tmp_path: Path) -> None:
    from shorteditor.pipeline.download import run_command

    source = tmp_path / "source.mp4"
    await run_command(
        [
            FFMPEG,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x240:rate=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440",
            "-t",
            "1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(source),
        ],
        120,
    )
    renderer = FfmpegRenderer(config(directory=str(tmp_path / "rendered")))
    workdir = tmp_path / "rendered" / "clip-1"
    workdir.mkdir(parents=True)
    (workdir / ASS_FILENAME).write_text(
        build_ass_for_test(),
        encoding="utf-8",
    )
    output = workdir / RENDER_FILENAME

    await renderer.render(source, output, fps=30)

    assert output.is_file() and output.stat().st_size > 0
    info = await renderer.probe(output)
    assert info.fps == pytest.approx(30.0, abs=0.1)
    assert (info.width, info.height) == (1080, 1920)
    probe = await run_command(
        [
            FFPROBE,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0",
            str(output),
        ],
        60,
    )
    assert probe.stdout.strip() == "1080,1920"


def build_ass_for_test() -> str:
    from shorteditor.pipeline.subtitles import build_ass
    from shorteditor.pipeline.text import SubtitleLine

    return build_ass(
        [SubtitleLine(words=(Word(0.0, 0.5, "тест"),), text="тест")],
        SubtitlesConfig(),
    )


@pytest.mark.asyncio
async def test_step_notifies_reviewer_with_version_and_file(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path)
    notifier = FakeNotifier()

    await make_step(repository, FakeRenderer(), tmp_path, notifier=notifier)("clip-1")

    assert len(notifier.calls) == 1
    clip_id, video, version = notifier.calls[0]
    assert clip_id == "clip-1"
    assert version == 1
    assert video == tmp_path / "rendered" / "clip-1" / "v1" / RENDER_FILENAME
    latest = await repository.latest_render("clip-1")
    assert latest is not None and latest.status.value == "awaiting_review"


@pytest.mark.asyncio
async def test_revision_creates_a_second_version_and_keeps_the_first(
    tmp_path: Path,
) -> None:
    repository = await prepare_clip(tmp_path)
    await make_step(repository, FakeRenderer(), tmp_path)("clip-1")
    await repository.request_revision(
        "clip-1",
        options=RenderOptions(subtitles_mode="lines"),
        comment="переделать",
    )

    renderer = FakeRenderer()
    await make_step(repository, renderer, tmp_path)("clip-1")

    assert await repository.get_status("clip-1") == ClipStatus.SENT_FOR_REVIEW
    first = tmp_path / "rendered" / "clip-1" / "v1" / RENDER_FILENAME
    second = tmp_path / "rendered" / "clip-1" / "v2" / RENDER_FILENAME
    assert first.is_file() and second.is_file()
    versions = [record.version for record in await repository.list_renders("clip-1")]
    assert versions == [1, 2]
    # karaoke off in v2: no \k tags, but v1 keeps them
    assert "\\k" in (tmp_path / "rendered" / "clip-1" / "v1" / ASS_FILENAME).read_text(
        encoding="utf-8"
    )
    assert "\\k" not in (
        tmp_path / "rendered" / "clip-1" / "v2" / ASS_FILENAME
    ).read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_revision_applies_hook_and_text_override(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path)
    await make_step(repository, FakeRenderer(), tmp_path)("clip-1")
    await repository.request_revision(
        "clip-1",
        options=RenderOptions(
            text_override="Привет мир это новый ролик клип",
            hook_text="СМОТРИ",
        ),
    )

    await make_step(repository, FakeRenderer(), tmp_path)("clip-1")

    ass = (tmp_path / "rendered" / "clip-1" / "v2" / ASS_FILENAME).read_text(
        encoding="utf-8"
    )
    assert "СМОТРИ" in ass
    assert "новый" in ass
    assert "тестовый" not in ass
    record = await repository.latest_render("clip-1")
    assert record is not None
    assert record.hook_text == "СМОТРИ"


@pytest.mark.asyncio
async def test_failed_delivery_is_retried_without_rendering_again(
    tmp_path: Path,
) -> None:
    repository = await prepare_clip(tmp_path)
    notifier = FakeNotifier(fail_first=True)
    renderer = FakeRenderer()

    with pytest.raises(RuntimeError, match="telegram is down"):
        await make_step(repository, renderer, tmp_path, notifier=notifier)("clip-1")

    assert await repository.get_status("clip-1") == ClipStatus.RENDERING
    await make_step(repository, renderer, tmp_path, notifier=notifier)("clip-1")

    assert len(renderer.rendered) == 1
    assert await repository.get_status("clip-1") == ClipStatus.SENT_FOR_REVIEW
    assert len(notifier.calls) == 2


@pytest.mark.asyncio
async def test_text_override_with_wrong_word_count_fails_the_step(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path)
    await make_step(repository, FakeRenderer(), tmp_path)("clip-1")
    await repository.request_revision("clip-1", options=RenderOptions())
    await repository.save_render_options(
        "clip-1", RenderOptions(text_override="Слишком коротко")
    )

    with pytest.raises(TextOverrideError, match="слов"):
        await make_step(repository, FakeRenderer(), tmp_path)("clip-1")


@pytest.mark.asyncio
async def test_renderer_passes_absolute_paths_when_running_from_version_dir(
    tmp_path: Path, monkeypatch
) -> None:
    """ffmpeg runs with cwd = version dir, so relative input would break."""
    from shorteditor.pipeline import render as render_module

    captured: dict[str, object] = {}

    async def fake_run_command(command, timeout, cwd=None):  # type: ignore[no-untyped-def]
        captured["command"] = list(command)
        captured["cwd"] = cwd
        Path(command[-1]).write_bytes(b"x")
        return render_module.CommandResult(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(render_module, "run_command", fake_run_command)
    renderer = FfmpegRenderer(config())
    source = Path("data") / "downloads" / "clip-1" / SOURCE_FILENAME
    # Dubbing metadata keeps cache paths relative to the bot's cwd.
    audio_track = Path("data") / "dubbing" / "clip-1" / "mixed.wav"
    output = tmp_path / "rendered" / "clip-1" / "v1" / RENDER_FILENAME

    await renderer.render(source, output, fps=30, audio_track=audio_track)

    command = captured["command"]
    assert isinstance(command, list)
    input_arguments = [Path(command[index + 1]) for index, arg in enumerate(command) if arg == "-i"]
    assert len(input_arguments) == 2
    assert all(item.is_absolute() for item in input_arguments)
    assert input_arguments[1] == audio_track.resolve()
    assert Path(command[-1]).is_absolute()
    assert captured["cwd"] == output.parent.resolve()
