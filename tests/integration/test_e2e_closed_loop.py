"""Closed-loop E2E: real ffmpeg render, real validator, real Telegram publisher.

The only stub is the Telegram Bot: `send_document` copies the bytes to a local
"channel" directory and returns a realistic message. No network, no real
channel — but every piece of project code between "approved" and "published"
is the production one.
"""

from __future__ import annotations

import asyncio
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from shorteditor.bot import review
from shorteditor.core.config import AppConfig
from shorteditor.core.statuses import ClipStatus, RenderStatus
from shorteditor.demo.scripted_asr import ScriptedProvider
from shorteditor.demo.source import make_sample_clip
from shorteditor.pipeline.audio import FfmpegAudioExtractor
from shorteditor.pipeline.cleanup import ClipCleaner
from shorteditor.pipeline.download import SOURCE_FILENAME
from shorteditor.pipeline.render import FfmpegRenderer, RenderStep
from shorteditor.pipeline.transcribe import Transcriber, TranscribeStep
from shorteditor.pipeline.validation import RenderValidator
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository
from shorteditor.storage.telegram_publisher import TelegramChannelPublisher


class RecordingBot:
    def __init__(self, channel_dir: Path) -> None:
        self.channel_dir = channel_dir
        self.sent: list[Path] = []
        self.captions: list[str | None] = []

    async def send_document(
        self, chat_id: int, document: object, *, caption: str | None, **kwargs: object
    ) -> object:
        # `disable_content_type_detection` is what keeps the bytes untouched;
        # assert the production publisher really asks for it.
        assert kwargs.get("disable_content_type_detection") is True
        assert chat_id == -1001234567890
        source = Path(document.path)  # type: ignore[attr-defined]
        self.channel_dir.mkdir(parents=True, exist_ok=True)
        stored = self.channel_dir / source.name
        stored.write_bytes(source.read_bytes())
        self.sent.append(stored)
        self.captions.append(caption)
        return SimpleNamespace(
            message_id=42,
            document=SimpleNamespace(file_id="FILE-ID-42"),
            video=None,
        )


class ReviewSink:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def send_for_review(
        self,
        clip_id: str,
        video: Path,
        *,
        version: int,
        dubbing: dict[str, object] | None = None,
    ) -> None:
        self.calls.append(clip_id)


def configured(tmp_path: Path) -> AppConfig:
    base = AppConfig()
    return base.model_copy(
        update={
            "download": base.download.model_copy(
                update={"directory": str(tmp_path / "downloads")}
            ),
            "audio": base.audio.model_copy(update={"directory": str(tmp_path / "audio")}),
            "render": base.render.model_copy(
                update={"directory": str(tmp_path / "rendered")}
            ),
        }
    )


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe are required for the closed-loop E2E test",
)
@pytest.mark.asyncio
async def test_full_cycle_ends_as_a_document_in_the_channel(tmp_path: Path) -> None:
    started = time.monotonic()
    config = configured(tmp_path)
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    clip_id = "e2e-closed-loop"
    await repository.create_clip(clip_id, title="Тестовый клип", duration_sec=3.0)
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
    ):
        await repository.transition(clip_id, target)

    source = await make_sample_clip(tmp_path / "sample.mp4", seconds=3.0)
    staged = Path(config.download.directory) / clip_id / SOURCE_FILENAME
    staged.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, staged)

    await TranscribeStep(
        repository,
        FfmpegAudioExtractor(config.audio),
        Transcriber(config.transcribe, provider=ScriptedProvider()),
        audio_directory=config.audio.directory,
        downloads_directory=config.download.directory,
    )(clip_id)

    sink = ReviewSink()
    await RenderStep(
        repository,
        FfmpegRenderer(config.render),
        config.render,
        config.subtitles,
        downloads_directory=config.download.directory,
        review_notifier=sink,
        validator=RenderValidator(config.validation, config.render),
    )(clip_id)
    assert sink.calls == [clip_id]
    assert await repository.get_status(clip_id) is ClipStatus.SENT_FOR_REVIEW
    rendered = await repository.latest_render(clip_id)
    assert rendered is not None and rendered.file_path
    rendered_bytes = Path(rendered.file_path).read_bytes()

    channel_dir = tmp_path / "channel"
    bot = RecordingBot(channel_dir)
    publisher = TelegramChannelPublisher(bot, -1001234567890, repository)
    cleaner = ClipCleaner(
        (config.download.directory, config.audio.directory, config.render.directory)
    )
    outcome = await review.publish_clip(
        repository, clip_id, publisher=publisher, cleaner=cleaner
    )

    elapsed = time.monotonic() - started
    assert outcome is review.ReviewOutcome.APPLIED
    assert await repository.get_status(clip_id) is ClipStatus.PUBLISHED
    latest = await repository.latest_render(clip_id)
    assert latest is not None and latest.status is RenderStatus.PUBLISHED
    assert latest.video_codec == "h264" and latest.audio_codec == "aac"

    clip = await repository.get_clip(clip_id)
    assert clip is not None
    assert clip.storage_url == "https://t.me/c/1234567890/42"
    assert clip.storage_file_id == "FILE-ID-42"
    assert clip.storage_message_id == 42

    assert len(bot.sent) == 1
    # Same bytes in the channel as the validated render — no recompression.
    assert bot.sent[0].read_bytes() == rendered_bytes
    # The master survives in the channel, local TEMP is gone.
    assert (channel_dir / bot.sent[0].name).is_file()
    assert not (tmp_path / "rendered" / clip_id).exists()
    assert not (tmp_path / "downloads" / clip_id).exists()
    assert database_path.is_file()
    assert elapsed < 15 * 60  # SPEC §1.2: ≤ 15 min per clip


class FailUntilRestartRenderer:
    """Simulates a process dying in the middle of a render.

    Every attempt fails until the test explicitly allows success — otherwise a
    fast worker can retry and finish before it is stopped, which makes the
    restart check racy (CI caught exactly that).
    """

    def __init__(self) -> None:
        self.calls = 0
        self.allow_success = False

    async def probe(self, source: Path) -> object:
        return SimpleNamespace(fps=30.0, width=1920, height=1080)

    async def render(self, source: Path, output: Path, *, fps: int | None) -> Path:
        self.calls += 1
        if not self.allow_success:
            raise RuntimeError("simulated process death")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"rendered")
        return output

    async def shrink(self, output: Path, *, crf: int) -> Path:
        return output


class NoopNotifier:
    async def send(self, text: str) -> None:
        return None


async def until(predicate: object, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():  # type: ignore[operator]
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition was not reached in time")


@pytest.mark.asyncio
async def test_worker_restart_inside_a_render_does_not_lose_the_clip(
    tmp_path: Path,
) -> None:
    from shorteditor.core.worker import Worker
    from shorteditor.pipeline.render import SOURCE_FILENAME

    config = configured(tmp_path)
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    clip_id = "restart-mid-render"
    await repository.create_clip(clip_id)
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
        ClipStatus.RENDERING,
    ):
        await repository.transition(clip_id, target)
    await repository.save_transcript(
        clip_id,
        '[{"start": 0.0, "end": 0.4, "text": "привет"}, '
        '{"start": 0.4, "end": 0.8, "text": "мир"}]',
    )
    source = Path(config.download.directory) / clip_id / SOURCE_FILENAME
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"source")

    renderer = FailUntilRestartRenderer()
    step = RenderStep(
        repository,
        renderer,  # type: ignore[arg-type]
        config.render,
        config.subtitles,
        downloads_directory=config.download.directory,
        review_notifier=ReviewSink(),
    )
    handlers: dict[ClipStatus, object] = {
        ClipStatus.RENDERING: step,
        ClipStatus.SENT_FOR_REVIEW: lambda clip_id: asyncio.sleep(0),
    }
    statuses = [ClipStatus.RENDERING, ClipStatus.SENT_FOR_REVIEW]

    async def run_worker(*, max_attempts: int) -> tuple[Worker, asyncio.Task[None]]:
        worker = Worker(
            repository,
            statuses,
            handlers,  # type: ignore[arg-type]
            poll_interval_seconds=0.01,
            claim_ttl_minutes=10,
            max_attempts=max_attempts,
            notifier=NoopNotifier(),  # type: ignore[arg-type]
        )
        return worker, asyncio.create_task(worker.run())

    async def reached_review() -> bool:
        return await repository.get_status(clip_id) is ClipStatus.SENT_FOR_REVIEW

    # First process: repeated attempts all fail, so it cannot accidentally
    # finish between "stop" and "restart" on a fast machine.
    first, first_task = await run_worker(max_attempts=100)
    await until(lambda: asyncio.sleep(0, result=renderer.calls >= 1))
    first.stop()
    await asyncio.wait_for(first_task, timeout=5)
    assert await repository.get_status(clip_id) is ClipStatus.RENDERING

    renderer.allow_success = True
    second, second_task = await run_worker(max_attempts=3)
    try:
        await until(reached_review)
        assert renderer.calls >= 2
    finally:
        second.stop()
        await asyncio.wait_for(second_task, timeout=5)

    assert await repository.get_status(clip_id) is ClipStatus.SENT_FOR_REVIEW
