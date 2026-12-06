"""Pipeline failures must end in `failed` without stalling the queue."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from shorteditor.core.config import DownloadConfig, RenderConfig, SubtitlesConfig
from shorteditor.core.statuses import ClipStatus
from shorteditor.core.worker import Worker
from shorteditor.pipeline.download import SOURCE_FILENAME, DownloadError, DownloadStep
from shorteditor.pipeline.render import RENDER_FILENAME, RenderError, RenderStep, SourceInfo
from shorteditor.pipeline.transcribe import Word, words_to_json
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository


class FakeNotifier:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def send(self, text: str) -> None:
        self.messages.append(text)


class FakeReviewNotifier:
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


class FlakyFetcher:
    """Fails for the clip whose URL contains `bad`, writes a file otherwise."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def fetch(self, url: str, destination: Path) -> None:
        self.calls.append(url)
        if "bad" in url:
            raise DownloadError("yt-dlp failed: video unavailable")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"video")


class FakeProbe:
    async def probe(self, path: Path) -> float:
        return 12.0


class FailingRenderer:
    async def probe(self, source: Path) -> SourceInfo:
        return SourceInfo(fps=30.0, width=1920, height=1080)

    async def render(self, source: Path, output: Path, *, fps: int | None) -> Path:
        raise RenderError("ffmpeg exited with code 1")

    async def shrink(self, output: Path, *, crf: int) -> Path:  # pragma: no cover - unused
        raise AssertionError("shrink must not be called when rendering fails")


async def new_repository(tmp_path: Path) -> ClipRepository:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    return ClipRepository(database_path)


async def approve(repository: ClipRepository, clip_id: str, **fields: object) -> None:
    await repository.create_clip(clip_id, **fields)
    await repository.transition(clip_id, ClipStatus.SENT_TO_ADMIN)
    await repository.transition(clip_id, ClipStatus.APPROVED)


async def prepare_render_clip(repository: ClipRepository, clip_id: str, tmp_path: Path) -> None:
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
        words_to_json([Word(0.0, 0.4, "привет"), Word(0.4, 0.8, "мир")]),
    )
    source = tmp_path / "downloads" / clip_id / SOURCE_FILENAME
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")


async def run_until(predicate, *, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition was not reached in time")


async def start_worker(
    repository: ClipRepository,
    statuses: list[ClipStatus],
    handlers: dict[ClipStatus, object],
    notifier: FakeNotifier,
) -> tuple[Worker, asyncio.Task[None]]:
    worker = Worker(
        repository,
        statuses,
        handlers,  # type: ignore[arg-type]
        poll_interval_seconds=0.01,
        claim_ttl_minutes=10,
        max_attempts=3,
        notifier=notifier,
    )
    return worker, asyncio.create_task(worker.run())


@pytest.mark.asyncio
async def test_download_failure_marks_clip_failed_and_queue_continues(tmp_path: Path) -> None:
    repository = await new_repository(tmp_path)
    await approve(repository, "bad-download", clip_url="https://twitch.tv/bad")
    await approve(repository, "good-download", clip_url="https://twitch.tv/good")

    step = DownloadStep(
        repository,
        FlakyFetcher(),  # type: ignore[arg-type]
        FakeProbe(),  # type: ignore[arg-type]
        DownloadConfig(directory=str(tmp_path / "downloads")),
    )
    notifier = FakeNotifier()
    worker, task = await start_worker(
        repository,
        # A failed attempt leaves the clip in `downloading`, so both statuses
        # are processed — exactly like the real handler map in `app.py`.
        [ClipStatus.APPROVED, ClipStatus.DOWNLOADING],
        {ClipStatus.APPROVED: step, ClipStatus.DOWNLOADING: step},
        notifier,
    )
    try:
        await run_until(
            lambda: _both(
                repository,
                ("bad-download", ClipStatus.FAILED),
                ("good-download", ClipStatus.TRANSCRIBING),
            )
        )
    finally:
        # Stop the loop and let the current step finish: cancelling mid-write
        # leaves aiosqlite connections half-closed and makes the next test flaky.
        worker.stop()
        await asyncio.wait_for(task, timeout=5)

    assert notifier.messages == [
        "Клип bad-download переведён в failed: yt-dlp failed: video unavailable"
    ]
    # Three attempts, then the queue moved on to the healthy clip.
    assert await repository.get_status("good-download") == ClipStatus.TRANSCRIBING
    assert (tmp_path / "downloads" / "bad-download").exists() is False


@pytest.mark.asyncio
async def test_render_failure_marks_clip_failed_and_queue_continues(tmp_path: Path) -> None:
    repository = await new_repository(tmp_path)
    await prepare_render_clip(repository, "bad-render", tmp_path)
    await prepare_render_clip(repository, "good-render", tmp_path)

    class SelectiveRenderer(FailingRenderer):
        async def render(self, source: Path, output: Path, *, fps: int | None) -> Path:
            if "bad-render" in str(source):
                return await super().render(source, output, fps=fps)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b"x" * 1024)
            return output

    step = RenderStep(
        repository,
        SelectiveRenderer(),  # type: ignore[arg-type]
        RenderConfig(directory=str(tmp_path / "rendered")),
        SubtitlesConfig(),
        downloads_directory=tmp_path / "downloads",
        review_notifier=FakeReviewNotifier(),  # type: ignore[arg-type]
    )
    notifier = FakeNotifier()
    worker, task = await start_worker(
        repository, [ClipStatus.RENDERING], {ClipStatus.RENDERING: step}, notifier
    )
    try:
        await run_until(
            lambda: _both(
                repository,
                ("bad-render", ClipStatus.FAILED),
                ("good-render", ClipStatus.SENT_FOR_REVIEW),
            )
        )
    finally:
        # Stop the loop and let the current step finish: cancelling mid-write
        # leaves aiosqlite connections half-closed and makes the next test flaky.
        worker.stop()
        await asyncio.wait_for(task, timeout=5)

    assert notifier.messages == ["Клип bad-render переведён в failed: ffmpeg exited with code 1"]
    assert await repository.get_status("good-render") == ClipStatus.SENT_FOR_REVIEW
    assert not (tmp_path / "rendered" / "bad-render" / "v1" / RENDER_FILENAME).exists()


async def _both(repository: ClipRepository, *expected: tuple[str, ClipStatus]) -> bool:
    for clip_id, status in expected:
        try:
            current = await repository.get_status(clip_id)
        except sqlite3.OperationalError:
            # WAL + a write in flight: the reader may lose the race for the
            # shared-memory file. That is a "not yet", not a test failure.
            return False
        if current is not status:
            return False
    return True
