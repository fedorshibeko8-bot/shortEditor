from __future__ import annotations

import logging
from collections.abc import Collection, Container
from pathlib import Path

from aiogram import Bot
from aiogram.types import FSInputFile

from shorteditor.bot.cards import build_review_keyboard, format_review_caption
from shorteditor.core.config import SubtitlesConfig
from shorteditor.storage.repository import ClipRepository

# Жёсткий предел Bot API для `sendVideo`; выше — только документом.
TELEGRAM_VIDEO_LIMIT_MB = 50
# Рабочий порог из ТЗ: файл больше `render.max_size_mb` (45 МБ) уходит документом,
# даже если Bot API ещё согласен отправить его как видео.
DEFAULT_VIDEO_LIMIT_MB = 45

log = logging.getLogger(__name__)


class TelegramNotifier:
    """Best-effort text notifications: one unreachable admin must not fail a job."""

    def __init__(
        self,
        bot: Bot,
        admin_ids: Collection[int],
        *,
        skip_ids: Container[int] = frozenset(),
    ) -> None:
        self.bot = bot
        self.admin_ids = tuple(admin_ids)
        # Не frozenset: множество может обновляться фоновой проверкой,
        # чтобы админ начал получать карточки сразу после нажатия Start.
        self.skip_ids = skip_ids

    async def send(self, text: str) -> None:
        for admin_id in self.admin_ids:
            if admin_id in self.skip_ids:
                continue
            try:
                await self.bot.send_message(admin_id, text)
            except Exception as exc:  # noqa: BLE001 - notifications never block work
                log.warning(
                    "admin_notification_failed",
                    extra={
                        "event": "admin_notification_failed",
                        "stage": "notify",
                        "chat_id": admin_id,
                        "error": str(exc),
                    },
                )


class TelegramReviewNotifier:
    """Sends a finished render to the admin with moderation #2 buttons."""

    def __init__(
        self,
        bot: Bot,
        admin_ids: Collection[int],
        repository: ClipRepository,
        subtitles_config: SubtitlesConfig,
        *,
        skip_ids: Container[int] = frozenset(),
        video_limit_mb: int = DEFAULT_VIDEO_LIMIT_MB,
    ) -> None:
        self.bot = bot
        self.admin_ids = tuple(admin_ids)
        self.repository = repository
        self.subtitles_config = subtitles_config
        # Порог берётся из `render.max_size_mb`, но не может превысить лимит
        # Bot API: иначе `send_video` упадёт на файле, который не удалось ужать.
        self.video_limit_mb = min(video_limit_mb, TELEGRAM_VIDEO_LIMIT_MB)
        # Админы без чата с ботом: каждая попытка отправки висит десятки секунд
        # и откладывает переход в `sent_for_review`, из-за чего кнопки на уже
        # доставленной карточке ещё не работают. Ссылка на живое множество —
        # проверка обновляет его в фоне.
        self.skip_ids = skip_ids

    async def send_for_review(
        self,
        clip_id: str,
        video: Path,
        *,
        version: int,
        dubbing: dict[str, object] | None = None,
    ) -> None:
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
            dubbing=dubbing,
        )
        keyboard = build_review_keyboard(clip_id)
        size_mb = path.stat().st_size / (1024 * 1024) if path.is_file() else 0
        owner_id = getattr(clip, "owner_id", None) if clip is not None else None
        if owner_id is not None and owner_id in self.skip_ids:
            # Владелец недоступен: карточка снова общая, иначе клип зависнет.
            await self.repository.release_admin_claim(clip_id)
            owner_id = None
        targets = (
            [owner_id]
            if owner_id is not None
            else [admin_id for admin_id in self.admin_ids if admin_id not in self.skip_ids]
        )
        delivered: list[tuple[int, int, str]] = []
        errors: list[Exception] = []
        for admin_id in targets:
            document = FSInputFile(path)
            caption_text = caption
            try:
                if size_mb > self.video_limit_mb:
                    caption_text = (
                        f"{caption}\n⚠️ Файл больше {self.video_limit_mb} МБ — "
                        "отправлен документом."
                    )
                    message = await self.bot.send_document(
                        admin_id,
                        document,
                        caption=caption_text,
                        parse_mode="HTML",
                        reply_markup=keyboard,
                        # Иначе Telegram сам определит тип и пришлёт видео,
                        # хотя в подписи обещано «отправлен документом».
                        disable_content_type_detection=True,
                    )
                else:
                    message = await self.bot.send_video(
                        admin_id,
                        document,
                        caption=caption_text,
                        parse_mode="HTML",
                        reply_markup=keyboard,
                        supports_streaming=True,
                    )
            except Exception as exc:  # noqa: BLE001 - unreachable admin must not block the rest
                errors.append(exc)
                log.warning(
                    "review_delivery_failed",
                    extra={
                        "event": "review_delivery_failed",
                        "stage": "review",
                        "clip_id": clip_id,
                        "chat_id": admin_id,
                        "error": str(exc),
                    },
                )
                continue
            delivered.append((admin_id, message.message_id, caption_text))
        if not delivered:
            if errors:
                raise errors[-1]
            raise RuntimeError(f"review for {clip_id} was not delivered to any admin")
        record = getattr(self.repository, "record_cards", None)
        if record is not None:
            await record(clip_id, "review", delivered)
