from __future__ import annotations

from pathlib import Path

from aiogram import Bot
from aiogram.types import FSInputFile

from shorteditor.bot.cards import build_review_keyboard, format_review_caption
from shorteditor.core.config import SubtitlesConfig
from shorteditor.storage.repository import ClipRepository

# Bot API allows 50 MB for `sendVideo`; bigger files still go out as documents.
TELEGRAM_VIDEO_LIMIT_MB = 50


class TelegramNotifier:
    def __init__(self, bot: Bot, admin_id: int) -> None:
        self.bot = bot
        self.admin_id = admin_id

    async def send(self, text: str) -> None:
        await self.bot.send_message(self.admin_id, text)


class TelegramReviewNotifier:
    """Sends a finished render to the admin with moderation #2 buttons."""

    def __init__(
        self,
        bot: Bot,
        admin_id: int,
        repository: ClipRepository,
        subtitles_config: SubtitlesConfig,
    ) -> None:
        self.bot = bot
        self.admin_id = admin_id
        self.repository = repository
        self.subtitles_config = subtitles_config

    async def send_for_review(self, clip_id: str, video: Path, *, version: int) -> None:
        path = Path(video)
        record = await self.repository.latest_render(clip_id)
        clip = await self.repository.get_clip(clip_id)
        mode = (record.subtitles_mode if record else None) or self.subtitles_config.mode
        caption = format_review_caption(
            title=clip.title if clip else None,
            channel_name=clip.channel_login if clip else None,
            version=version,
            mode=mode,
            hook_text=record.hook_text if record else None,
            size_bytes=record.size_bytes if record else None,
        )
        keyboard = build_review_keyboard(clip_id)
        document = FSInputFile(path)
        size_mb = path.stat().st_size / (1024 * 1024) if path.is_file() else 0
        if size_mb > TELEGRAM_VIDEO_LIMIT_MB:
            await self.bot.send_document(
                self.admin_id,
                document,
                caption=f"{caption}\n⚠️ Файл больше {TELEGRAM_VIDEO_LIMIT_MB} МБ — отправлен документом.",
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            return
        await self.bot.send_video(
            self.admin_id,
            document,
            caption=caption,
            parse_mode="HTML",
            reply_markup=keyboard,
            supports_streaming=True,
        )
