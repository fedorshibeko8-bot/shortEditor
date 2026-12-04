from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import pytest

from shorteditor.bot import review
from shorteditor.bot.middleware import AdminOnlyMiddleware
from shorteditor.core.config import AppSettings
from shorteditor.core.statuses import ClipStatus
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository, Publication
from shorteditor.storage.telegram_publisher import (
    TelegramChannelPublisher,
    channel_message_url,
)


def test_channel_message_url_strips_chat_id_prefix() -> None:
    assert channel_message_url(-1001234567890, 42) == "https://t.me/c/1234567890/42"


def test_admin_ids_merge_legacy_and_deduplicate() -> None:
    settings = AppSettings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="token",
        TELEGRAM_ADMIN_IDS="1, 2,1",
        TELEGRAM_ADMIN_ID=3,
        TELEGRAM_STORAGE_CHANNEL_ID=-1001234567890,
    )

    assert settings.telegram_admin_ids == [1, 2, 3]


@pytest.mark.asyncio
async def test_middleware_allows_any_configured_admin() -> None:
    middleware = AdminOnlyMiddleware([1, 2])
    called = False

    async def handler(event: object, data: dict[str, object]) -> str:
        nonlocal called
        called = True
        return "ok"

    event = SimpleNamespace(from_user=SimpleNamespace(id=2))
    assert await middleware(handler, event, {}) == "ok"  # type: ignore[arg-type]
    assert called is True


async def prepare_clip(tmp_path: Path) -> tuple[ClipRepository, Path]:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("clip-1", title="Клип", channel_login="streamer")
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
        ClipStatus.RENDERING,
    ):
        await repository.transition("clip-1", target)
    video = tmp_path / "render.mp4"
    video.write_bytes(b"video")
    record = await repository.begin_render("clip-1")
    await repository.complete_render(
        "clip-1",
        record.version,
        file_path=str(video),
        width=1080,
        height=1920,
        fps="30",
        duration_sec=10.0,
        size_bytes=video.stat().st_size,
        crf=20,
        subtitles_mode="karaoke",
        hook_text=None,
    )
    await repository.mark_render_delivered("clip-1", record.version)
    await repository.transition("clip-1", ClipStatus.SENT_FOR_REVIEW)
    return repository, video


class FakeBot:
    """Returns a document by default; `as_video` mimics Telegram's type detection."""

    def __init__(self, *, as_video: bool = False) -> None:
        self.calls: list[object] = []
        self.kwargs: list[dict[str, object]] = []
        self.as_video = as_video

    async def send_document(self, chat_id: int, document: object, **kwargs: object):
        self.calls.append(chat_id)
        self.kwargs.append(dict(kwargs))
        if self.as_video:
            return SimpleNamespace(
                message_id=42,
                document=None,
                video=SimpleNamespace(file_id="FILE-42"),
            )
        return SimpleNamespace(
            message_id=42,
            document=SimpleNamespace(file_id="FILE-42"),
            video=None,
        )


@pytest.mark.asyncio
async def test_publisher_sends_document_and_builds_publication(tmp_path) -> None:
    repository, _ = await prepare_clip(tmp_path)
    bot = FakeBot()
    publisher = TelegramChannelPublisher(bot, -1001234567890, repository)  # type: ignore[arg-type]

    publication = await publisher.publish("clip-1")

    assert publication.file_id == "FILE-42"
    assert publication.url == "https://t.me/c/1234567890/42"
    assert bot.calls == [-1001234567890]
    # Иначе Telegram пришлёт `.mp4` как видео и `message.document` будет пустым.
    assert bot.kwargs[0]["disable_content_type_detection"] is True


@pytest.mark.asyncio
async def test_publisher_accepts_video_when_telegram_detected_the_type(tmp_path) -> None:
    """Регрессия: сервер вернул видео вместо документа — публикация не падает."""
    repository, _ = await prepare_clip(tmp_path)
    bot = FakeBot(as_video=True)
    publisher = TelegramChannelPublisher(bot, -1001234567890, repository)  # type: ignore[arg-type]

    publication = await publisher.publish("clip-1")

    assert publication.file_id == "FILE-42"


class FakePublisher:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail

    async def publish(self, clip_id: str) -> Publication:
        if self.fail:
            raise RuntimeError("upload failed")
        return Publication(
            chat_id=-1001234567890,
            message_id=42,
            file_id="FILE-42",
            url="https://t.me/c/1234567890/42",
        )


@pytest.mark.asyncio
async def test_review_publish_stores_channel_location(tmp_path) -> None:
    repository, _ = await prepare_clip(tmp_path)

    outcome = await review.publish_clip(
        repository, "clip-1", publisher=FakePublisher()
    )

    assert outcome is review.ReviewOutcome.APPLIED
    assert await repository.get_status("clip-1") is ClipStatus.PUBLISHED
    async with aiosqlite.connect(repository.database_path) as db:
        cursor = await db.execute(
            "SELECT storage_message_id, storage_file_id, storage_url FROM clips "
            "WHERE clip_id = ?",
            ("clip-1",),
        )
        row = await cursor.fetchone()
    assert row == (42, "FILE-42", "https://t.me/c/1234567890/42")


@pytest.mark.asyncio
async def test_review_publish_failure_keeps_clip_in_review(tmp_path) -> None:
    repository, _ = await prepare_clip(tmp_path)

    outcome = await review.publish_clip(
        repository, "clip-1", publisher=FakePublisher(fail=True)
    )

    assert outcome is review.ReviewOutcome.PUBLISH_FAILED
    assert await repository.get_status("clip-1") is ClipStatus.SENT_FOR_REVIEW
