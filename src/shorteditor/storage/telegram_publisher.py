from __future__ import annotations

import html
from pathlib import Path
from typing import Protocol

from aiogram import Bot
from aiogram.types import FSInputFile

from shorteditor.storage.repository import ClipRepository, Publication


class PublicationError(RuntimeError):
    """The finished render could not be stored in the Telegram channel."""


class ClipPublisher(Protocol):
    async def publish(self, clip_id: str) -> Publication: ...


def channel_message_url(chat_id: int, message_id: int) -> str:
    """Build a link for a message in a private channel.

    Telegram uses `-100...` chat IDs for channels/supergroups, but public links
    drop the `-100` prefix. Only channel members can open the result.
    """
    if message_id <= 0:
        raise ValueError("message_id must be positive")
    raw = str(abs(chat_id)).removeprefix("100")
    if not raw:
        raise ValueError("invalid chat_id")
    return f"https://t.me/c/{raw}/{message_id}"


class TelegramChannelPublisher:
    """Store a finished render as a Telegram document, without recompression."""

    def __init__(self, bot: Bot, chat_id: int, repository: ClipRepository) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.repository = repository

    async def publish(self, clip_id: str) -> Publication:
        render = await self.repository.latest_render(clip_id)
        if render is None or not render.file_path:
            raise PublicationError(f"clip {clip_id} has no finished render")
        path = Path(render.file_path)
        if not path.is_file() or path.stat().st_size == 0:
            raise PublicationError(f"render file is missing or empty: {path}")

        clip = await self.repository.get_clip(clip_id)
        title = html.escape(clip.title or "Без названия") if clip else "Без названия"
        channel = html.escape(clip.channel_login or "") if clip else ""
        lines = [f"<b>{title}</b>"]
        if channel:
            lines.append(f"Автор: {channel}")
        lines.append(f"Версия: {render.version} · <code>{html.escape(clip_id)}</code>")
        caption = "\n".join(lines)

        try:
            message = await self.bot.send_document(
                self.chat_id,
                FSInputFile(path),
                caption=caption,
                parse_mode="HTML",
                # Без этого Telegram определяет тип сам и отдаёт `.mp4` как
                # видео: `message.document` пустой, публикация падает с
                # «Telegram did not return a document file_id». Канал — хранилище,
                # файл должен остаться документом без пережатия.
                disable_content_type_detection=True,
            )
        except Exception as exc:
            raise PublicationError(f"send_document failed: {exc}") from exc

        # Страховка на случай, если сервер всё же вернул видео: file_id годится
        # любой, а терять уже загруженный в канал файл нельзя.
        document = message.document or message.video
        file_id = document.file_id if document else ""
        if not file_id:
            raise PublicationError("Telegram did not return a document file_id")
        return Publication(
            chat_id=self.chat_id,
            message_id=message.message_id,
            file_id=file_id,
            url=channel_message_url(self.chat_id, message.message_id),
        )
