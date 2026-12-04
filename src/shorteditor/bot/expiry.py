from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.exceptions import AiogramError
from aiogram.types import InlineKeyboardMarkup

from shorteditor.storage.repository import ClipRepository

EXPIRED_MARK = "⏳ Просрочено"
_EMPTY_KEYBOARD = InlineKeyboardMarkup(inline_keyboard=[])


async def cleanup_journal(
    repository: ClipRepository,
    days: int,
    *,
    logger: logging.Logger | None = None,
) -> tuple[int, int]:
    """Drop old clip/event rows so the dedup journal does not grow forever."""
    log = logger or logging.getLogger(__name__)
    clips, events = await repository.cleanup_old_records(days)
    if clips or events:
        log.info(
            "journal_cleanup_done",
            extra={
                "event": "journal_cleanup_done",
                "stage": "parser",
                "days": days,
                "clips": clips,
                "events": events,
            },
        )
    return clips, events


async def expire_candidates(
    repository: ClipRepository,
    bot: Bot,
    ttl_hours: int,
    *,
    limit: int = 50,
    logger: logging.Logger | None = None,
) -> int:
    """Reject stale moderation cards and update their Telegram messages.

    The database status changes first: a failed message edit must never leave a
    card actionable, so edit errors are logged and do not roll the status back.
    """
    log = logger or logging.getLogger(__name__)
    expired = await repository.expire_candidates(ttl_hours, limit=limit)

    for candidate in expired:
        if candidate.chat_id is None or candidate.message_id is None:
            log.info(
                "candidate_card_expire_skipped",
                extra={
                    "event": "candidate_card_expire_skipped",
                    "stage": "moderation",
                    "clip_id": candidate.clip_id,
                    "reason": "card_reference_missing",
                },
            )
            continue
        try:
            if candidate.caption:
                await bot.edit_message_caption(
                    chat_id=candidate.chat_id,
                    message_id=candidate.message_id,
                    caption=f"{candidate.caption}\n\n{EXPIRED_MARK}",
                    parse_mode="HTML",
                    reply_markup=_EMPTY_KEYBOARD,
                )
            else:
                await bot.edit_message_reply_markup(
                    chat_id=candidate.chat_id,
                    message_id=candidate.message_id,
                    reply_markup=_EMPTY_KEYBOARD,
                )
        except AiogramError as exc:
            log.exception(
                "candidate_card_expire_edit_failed",
                extra={
                    "event": "candidate_card_expire_edit_failed",
                    "stage": "moderation",
                    "clip_id": candidate.clip_id,
                    "error": str(exc) or exc.__class__.__name__,
                },
            )

    if expired:
        log.info(
            "candidates_expired",
            extra={
                "event": "candidates_expired",
                "stage": "moderation",
                "count": len(expired),
            },
        )
    return len(expired)
