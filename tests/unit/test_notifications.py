from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from shorteditor.bot.notifications import TelegramNotifier, TelegramReviewNotifier
from shorteditor.core.config import SubtitlesConfig


class FakeBot:
    """Records calls; raises for chats listed in `unreachable`."""

    def __init__(self, unreachable: set[int] | None = None) -> None:
        self.unreachable = unreachable or set()
        self.messages: list[tuple[int, str]] = []
        self.videos: list[tuple[int, str]] = []

    def _guard(self, chat_id: int) -> None:
        if chat_id in self.unreachable:
            raise RuntimeError("Telegram server says - Bad Request: chat not found")

    async def send_message(self, chat_id: int, text: str) -> SimpleNamespace:
        self._guard(chat_id)
        self.messages.append((chat_id, text))
        return SimpleNamespace(message_id=1)

    async def send_video(self, chat_id: int, document: object, **kwargs: object) -> SimpleNamespace:
        self._guard(chat_id)
        self.videos.append((chat_id, str(getattr(document, "path", ""))))
        return SimpleNamespace(message_id=2)


class FakeRepository:
    async def latest_render(self, clip_id: str) -> SimpleNamespace:
        return SimpleNamespace(subtitles_mode="karaoke", hook_text=None, size_bytes=1024)

    async def get_clip(self, clip_id: str) -> SimpleNamespace:
        return SimpleNamespace(title="Title", channel_login="streamer")


@pytest.mark.asyncio
async def test_notifier_survives_unreachable_admin(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    bot = FakeBot(unreachable={111})

    await TelegramNotifier(bot, [111, 222]).send("hello")  # type: ignore[arg-type]

    assert bot.messages == [(222, "hello")]
    assert any(record.event == "admin_notification_failed" for record in caplog.records)


@pytest.mark.asyncio
async def test_review_notifier_delivers_to_reachable_admins_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    video = tmp_path / "render.mp4"
    video.write_bytes(b"\x00" * 1024)
    bot = FakeBot(unreachable={111})
    notifier = TelegramReviewNotifier(
        bot,  # type: ignore[arg-type]
        [111, 222],
        FakeRepository(),  # type: ignore[arg-type]
        SubtitlesConfig(),
    )

    await notifier.send_for_review("clip-1", video, version=1)

    assert [chat_id for chat_id, _ in bot.videos] == [222]
    failed = [record for record in caplog.records if record.event == "review_delivery_failed"]
    assert [record.chat_id for record in failed] == [111]


@pytest.mark.asyncio
async def test_review_notifier_raises_when_nobody_received_the_video(
    tmp_path: Path,
) -> None:
    video = tmp_path / "render.mp4"
    video.write_bytes(b"\x00" * 1024)
    bot = FakeBot(unreachable={111, 222})
    notifier = TelegramReviewNotifier(
        bot,  # type: ignore[arg-type]
        [111, 222],
        FakeRepository(),  # type: ignore[arg-type]
        SubtitlesConfig(),
    )

    with pytest.raises(RuntimeError, match="chat not found"):
        await notifier.send_for_review("clip-1", video, version=1)


@pytest.mark.asyncio
async def test_review_notifier_skips_known_unreachable_admins(tmp_path: Path) -> None:
    """Недоступный админ не должен задерживать переход в `sent_for_review`."""
    video = tmp_path / "render.mp4"
    video.write_bytes(b"\x00" * 1024)
    bot = FakeBot()
    notifier = TelegramReviewNotifier(
        bot,  # type: ignore[arg-type]
        [111, 222, 333],
        FakeRepository(),  # type: ignore[arg-type]
        SubtitlesConfig(),
        skip_ids={222},
    )

    await notifier.send_for_review("clip-1", video, version=1)

    assert [chat_id for chat_id, _ in bot.videos] == [111, 333]
