from __future__ import annotations

import logging
import time
from enum import Enum
from pathlib import Path

import aiosqlite
from aiogram import F, Router
from aiogram.exceptions import AiogramError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from shorteditor import __version__
from shorteditor.bot.cards import Decision, parse_callback
from shorteditor.bot.filters import filters_command_response
from shorteditor.core.config import ConfigManager
from shorteditor.core.statuses import ClipStatus, InvalidStatusTransitionError
from shorteditor.storage.repository import ClipRepository

logger = logging.getLogger(__name__)


class DecisionOutcome(str, Enum):
    APPLIED = "applied"
    ALREADY_PROCESSED = "already_processed"
    NOT_FOUND = "not_found"
    INVALID_TRANSITION = "invalid_transition"


async def apply_decision(
    repository: ClipRepository,
    clip_id: str,
    decision: Decision,
) -> DecisionOutcome:
    """Apply a moderation decision only while the card is awaiting review.

    A decision is accepted only from ``sent_to_admin``; a repeated click on the
    same decision is idempotent, while any other status means the card is stale.
    """
    target = (
        ClipStatus.APPROVED
        if decision is Decision.APPROVE
        else ClipStatus.REJECTED
    )
    status = await repository.get_status(clip_id)
    if status is None:
        return DecisionOutcome.NOT_FOUND
    if status == target:
        return DecisionOutcome.ALREADY_PROCESSED
    if status is not ClipStatus.SENT_TO_ADMIN:
        return DecisionOutcome.INVALID_TRANSITION
    try:
        changed = await repository.transition(clip_id, target)
    except InvalidStatusTransitionError:
        return DecisionOutcome.INVALID_TRANSITION
    if not changed:
        return DecisionOutcome.NOT_FOUND
    return DecisionOutcome.APPLIED


async def count_statuses(db: aiosqlite.Connection) -> dict[str, int]:
    cursor = await db.execute(
        """
        SELECT status, COUNT(*)
        FROM clips
        WHERE NOT (status = ? AND rejection_reason = 'expired')
        GROUP BY status
        """,
        (ClipStatus.REJECTED.value,),
    )
    rows = await cursor.fetchall()
    counts = {status.value: 0 for status in ClipStatus}
    counts.update({str(status): int(count) for status, count in rows})
    return counts


async def count_expired(db: aiosqlite.Connection) -> int:
    cursor = await db.execute(
        "SELECT COUNT(*) FROM clips WHERE status = ? AND rejection_reason = 'expired'",
        (ClipStatus.REJECTED.value,),
    )
    row = await cursor.fetchone()
    return int(row[0]) if row else 0


def create_handlers(
    database_path: str | Path,
    started_at: float,
    repository: ClipRepository | None = None,
    config_manager: ConfigManager | None = None,
) -> Router:
    router = Router(name="bot")
    clip_repository = repository or ClipRepository(database_path)

    @router.message(Command("start"))
    async def start_handler(message: Message) -> None:
        await message.answer("shortEditor готов к работе.")

    @router.message(Command("status"))
    async def status_handler(message: Message) -> None:
        async with aiosqlite.connect(database_path) as db:
            counts = await count_statuses(db)
            expired = await count_expired(db)

        uptime_seconds = max(0, int(time.monotonic() - started_at))
        uptime_hours, remainder = divmod(uptime_seconds, 3600)
        uptime_minutes, uptime_seconds = divmod(remainder, 60)
        lines = [
            f"Версия: {__version__}",
            f"Uptime: {uptime_hours:02d}:{uptime_minutes:02d}:{uptime_seconds:02d}",
            "Клипы:",
        ]
        lines.extend(f"- {status}: {count}" for status, count in counts.items())
        lines.append(f"- expired (auto): {expired}")
        await message.answer("\n".join(lines))

    @router.message(Command("filters"))
    async def filters_handler(message: Message) -> None:
        await message.answer(
            filters_command_response(config_manager, message.text or ""),
            parse_mode="HTML",
        )

    @router.callback_query(F.data.startswith("clip:"))
    async def moderation_handler(query: CallbackQuery) -> None:
        parsed = parse_callback(query.data or "")
        if parsed is None:
            await query.answer("Неизвестное действие", show_alert=True)
            return

        decision, clip_id = parsed
        logger.info(
            "clip_moderation_decision",
            extra={
                "event": "clip_moderation_decision",
                "stage": "moderation",
                "clip_id": clip_id,
                "action": decision.value,
            },
        )
        outcome = await apply_decision(clip_repository, clip_id, decision)
        if outcome in {
            DecisionOutcome.APPLIED,
            DecisionOutcome.ALREADY_PROCESSED,
        }:
            if isinstance(query.message, Message):
                try:
                    await query.message.edit_reply_markup(reply_markup=None)
                except AiogramError:
                    logger.exception(
                        "clip_moderation_keyboard_removal_failed",
                        extra={
                            "event": "clip_moderation_keyboard_removal_failed",
                            "stage": "moderation",
                            "clip_id": clip_id,
                            "action": decision.value,
                        },
                    )
            text = (
                "Уже обработано"
                if outcome is DecisionOutcome.ALREADY_PROCESSED
                else "Одобрено"
                if decision is Decision.APPROVE
                else "Отклонено"
            )
            await query.answer(text)
            return

        text = (
            "Клип не найден"
            if outcome is DecisionOutcome.NOT_FOUND
            else "Клип уже обработан"
        )
        await query.answer(text, show_alert=True)

    return router
