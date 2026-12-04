from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.exceptions import AiogramError
from aiogram.types import InlineKeyboardMarkup

from shorteditor.bot.cards import build_claim_keyboard
from shorteditor.storage.repository import CardRef, ClipRepository

EXPIRED_MARK = "⏳ Просрочено"
RELEASED_MARK = "⏳ Время истекло — клип снова в очереди"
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
        refs = await repository.card_refs(candidate.clip_id, "candidate")
        if not refs and candidate.chat_id is not None and candidate.message_id is not None:
            refs = [
                CardRef(
                    chat_id=candidate.chat_id,
                    message_id=candidate.message_id,
                    caption=candidate.caption,
                    stage="candidate",
                )
            ]
        if not refs:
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
        for ref in refs:
            try:
                if ref.caption:
                    await bot.edit_message_caption(
                        chat_id=ref.chat_id,
                        message_id=ref.message_id,
                        caption=f"{ref.caption}\n\n{EXPIRED_MARK}",
                        parse_mode="HTML",
                        reply_markup=_EMPTY_KEYBOARD,
                    )
                else:
                    await bot.edit_message_reply_markup(
                        chat_id=ref.chat_id,
                        message_id=ref.message_id,
                        reply_markup=_EMPTY_KEYBOARD,
                    )
            except AiogramError as exc:
                log.exception(
                    "candidate_card_expire_edit_failed",
                    extra={
                        "event": "candidate_card_expire_edit_failed",
                        "stage": "moderation",
                        "clip_id": candidate.clip_id,
                        "chat_id": ref.chat_id,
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


async def expire_admin_claims(
    repository: ClipRepository,
    bot: Bot,
    admin_ids: tuple[int, ...] | list[int],
    *,
    limit: int = 50,
    logger: logging.Logger | None = None,
) -> int:
    """Return abandoned cards to the common queue and notify every admin.

    The database clears the owner first, then the delivered copies get their
    «Взять инициативу» button back. A failed edit is logged and never rolls the
    release back, otherwise a single deleted message would keep the card stuck.
    """
    log = logger or logging.getLogger(__name__)
    released = await repository.expire_admin_claims(limit=limit)
    if not released:
        return 0

    for item in released:
        clip = await repository.get_clip(item.clip_id)
        markup = build_claim_keyboard(
            item.clip_id, clip_url=clip.clip_url if clip is not None else None
        )
        for ref in await repository.card_refs(item.clip_id, "candidate"):
            try:
                if ref.caption:
                    await bot.edit_message_caption(
                        chat_id=ref.chat_id,
                        message_id=ref.message_id,
                        caption=f"{ref.caption}\n\n{RELEASED_MARK}",
                        parse_mode="HTML",
                        reply_markup=markup,
                    )
                else:
                    await bot.edit_message_reply_markup(
                        chat_id=ref.chat_id,
                        message_id=ref.message_id,
                        reply_markup=markup,
                    )
            except AiogramError as exc:
                log.exception(
                    "claim_release_edit_failed",
                    extra={
                        "event": "claim_release_edit_failed",
                        "stage": "moderation",
                        "clip_id": item.clip_id,
                        "chat_id": ref.chat_id,
                        "error": str(exc) or exc.__class__.__name__,
                    },
                )
        title = f" «{item.title}»" if item.title else ""
        for admin_id in admin_ids:
            try:
                await bot.send_message(
                    admin_id,
                    f"⏳ Клип{title} снова свободен: предыдущий админ не успел "
                    "принять решение.",
                )
            except AiogramError:
                log.exception(
                    "claim_release_notify_failed",
                    extra={
                        "event": "claim_release_notify_failed",
                        "stage": "moderation",
                        "clip_id": item.clip_id,
                        "chat_id": admin_id,
                    },
                )
        log.info(
            "admin_claim_released",
            extra={
                "event": "admin_claim_released",
                "stage": "moderation",
                "clip_id": item.clip_id,
                "admin_id": item.owner_id,
            },
        )
    return len(released)
