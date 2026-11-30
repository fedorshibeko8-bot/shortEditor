from __future__ import annotations

import html
from dataclasses import dataclass
from enum import Enum
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from shorteditor.core.statuses import ClipStatus
from shorteditor.storage.repository import ClipRepository


@dataclass(frozen=True)
class CandidateCard:
    clip_id: str
    title: str
    channel_name: str
    category_name: str
    duration_sec: float
    views: int
    clip_url: str
    thumbnail_url: str


class Decision(str, Enum):
    APPROVE = "approve"
    REJECT = "reject"


class CandidateAlreadySent(ValueError):
    pass


def _safe_clip_url(url: str) -> str | None:
    if any(character.isspace() or ord(character) < 32 for character in url):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None
    return url


def format_card(card: CandidateCard) -> str:
    duration = min(60, max(0, int(card.duration_sec)))
    views = f"{card.views:,}".replace(",", " ")
    safe_url = _safe_clip_url(card.clip_url)
    link = (
        f'\n<a href="{html.escape(safe_url, quote=True)}">Ссылка на клип</a>'
        if safe_url is not None
        else ""
    )
    return (
        f"<b>{html.escape(card.title)}</b>\n"
        f"Автор: {html.escape(card.channel_name)}\n"
        f"Категория: {html.escape(card.category_name)}\n"
        f"Длительность: {duration} сек\n"
        f"Просмотры: {views}"
        f"{link}"
    )


def build_keyboard(clip_id: str) -> InlineKeyboardMarkup:
    if not clip_id or ":" in clip_id:
        raise ValueError("clip_id must be non-empty and contain no colons")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Одобрить",
                    callback_data=f"clip:{Decision.APPROVE.value}:{clip_id}",
                ),
                InlineKeyboardButton(
                    text="❌ Отклонить",
                    callback_data=f"clip:{Decision.REJECT.value}:{clip_id}",
                ),
            ]
        ]
    )


def parse_callback(data: str) -> tuple[Decision, str] | None:
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "clip" or not parts[2]:
        return None
    try:
        decision = Decision(parts[1])
    except ValueError:
        return None
    return decision, parts[2]


async def send_candidate(
    bot: Bot,
    chat_id: int,
    card: CandidateCard,
    repository: ClipRepository,
) -> int:
    if await repository.get_status(card.clip_id) != ClipStatus.NEW:
        raise CandidateAlreadySent(f"Candidate {card.clip_id} is not new")

    caption = format_card(card)
    message = await bot.send_photo(
        chat_id=chat_id,
        photo=card.thumbnail_url,
        caption=caption,
        parse_mode="HTML",
        reply_markup=build_keyboard(card.clip_id),
    )
    registered = await repository.mark_sent_to_admin(
        card.clip_id,
        chat_id=chat_id,
        message_id=message.message_id,
        caption=caption,
    )
    if not registered:
        raise CandidateAlreadySent(f"Candidate {card.clip_id} is no longer new")
    return message.message_id
