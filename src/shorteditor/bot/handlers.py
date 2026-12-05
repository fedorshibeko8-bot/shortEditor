from __future__ import annotations

import html
import logging
import time
from enum import Enum
from pathlib import Path

import aiosqlite
from aiogram import F, Router
from aiogram.exceptions import AiogramError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from shorteditor import __version__
from shorteditor.bot import review
from shorteditor.bot.cards import (
    Decision,
    ReviewAction,
    build_keyboard,
    build_revision_keyboard,
    parse_callback,
    parse_review_callback,
    parse_take_callback,
)
from shorteditor.bot.filters import filters_command_response
from shorteditor.core.config import ConfigManager, DubbingConfig, SubtitlesConfig
from shorteditor.core.statuses import ClipStatus, InvalidStatusTransitionError
from shorteditor.pipeline.cleanup import ClipCleaner
from shorteditor.pipeline.text import TextOverrideError
from shorteditor.storage.repository import (
    ClaimStatus,
    ClipRepository,
    RenderOptions,
)
from shorteditor.storage.telegram_publisher import ClipPublisher

logger = logging.getLogger(__name__)

MAX_HOOK_CHARS = 120


class ReviewStates(StatesGroup):
    awaiting_text = State()
    awaiting_hook = State()


class DecisionOutcome(str, Enum):
    APPLIED = "applied"
    ALREADY_PROCESSED = "already_processed"
    NOT_FOUND = "not_found"
    INVALID_TRANSITION = "invalid_transition"
    NOT_OWNER = "not_owner"


def _admin_name(user: object) -> str:
    first = getattr(user, "first_name", None) or ""
    last = getattr(user, "last_name", None) or ""
    name = f"{first} {last}".strip()
    if name:
        return name
    username = getattr(user, "username", None)
    if username:
        return f"@{username}"
    return f"ID {getattr(user, 'id', '?')}"


async def apply_decision(
    repository: ClipRepository,
    clip_id: str,
    decision: Decision,
    *,
    actor_id: int | None = None,
    actor_name: str | None = None,
) -> DecisionOutcome:
    """Apply a moderation decision only while the card is awaiting review.

    With ``actor_id`` the decision is owner-only: a second admin who presses a
    stale card gets ``NOT_OWNER`` instead of silently changing the clip. Without
    an actor the legacy behaviour is kept for demo/tests.
    """
    target = (
        ClipStatus.APPROVED
        if decision is Decision.APPROVE
        else ClipStatus.REJECTED
    )
    if actor_id is not None:
        result = await repository.decide_clip(
            clip_id,
            target,
            actor_id=actor_id,
            actor_name=actor_name or str(actor_id),
            rejection_reason="admin" if target is ClipStatus.REJECTED else None,
        )
        return {
            "applied": DecisionOutcome.APPLIED,
            "already": DecisionOutcome.ALREADY_PROCESSED,
            "invalid": DecisionOutcome.INVALID_TRANSITION,
            "not_owner": DecisionOutcome.NOT_OWNER,
            "not_found": DecisionOutcome.NOT_FOUND,
        }[result.outcome]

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
    *,
    subtitles_config: SubtitlesConfig | None = None,
    cleaner: ClipCleaner | None = None,
    publisher: ClipPublisher | None = None,
    claim_minutes: int = 10,
    cleanup_after_publish: bool = True,
    cleanup_after_reject: bool = True,
    dubbing_config: DubbingConfig | None = None,
) -> Router:
    router = Router(name="bot")
    clip_repository = repository or ClipRepository(database_path)
    subtitles = subtitles_config or SubtitlesConfig()

    def _panel_text(clip_id: str, options: RenderOptions, version: int) -> str:
        mode = review.effective_mode(options, subtitles)
        hook = review.effective_hook_text(options, subtitles)
        lines = [
            f"✏️ Переделка клипа <code>{html.escape(clip_id)}</code>",
            f"Версия: {version} · Субтитры: {mode}",
            f"Хук: {html.escape(hook) if hook else '—'}",
            f"Текст: {'изменён админом' if options.text_override else 'из транскрипта'}",
        ]
        return "\n".join(lines)

    def _panel_markup(clip_id: str, options: RenderOptions):
        return build_revision_keyboard(
            clip_id,
            mode=review.effective_mode(options, subtitles),
            has_hook=review.effective_hook_text(options, subtitles) is not None,
            has_text_override=options.text_override is not None,
        )

    async def _panel_payload(clip_id: str):
        options = await review.load_options(clip_repository, clip_id)
        latest = await clip_repository.latest_render(clip_id)
        version = latest.version if latest is not None else 0
        return _panel_text(clip_id, options, version), _panel_markup(clip_id, options)

    async def _refresh_panel(query: CallbackQuery, clip_id: str) -> None:
        text, markup = await _panel_payload(clip_id)
        if isinstance(query.message, Message):
            try:
                await query.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
                return
            except AiogramError:
                logger.exception(
                    "review_panel_refresh_failed",
                    extra={
                        "event": "review_panel_refresh_failed",
                        "stage": "review",
                        "clip_id": clip_id,
                    },
                )
        await query.bot.send_message(
            query.from_user.id, text, parse_mode="HTML", reply_markup=markup
        )

    async def _update_cards(
        bot: object,
        clip_id: str,
        stage: str,
        suffix: str,
        *,
        owner_chat_id: int | None = None,
        owner_markup: InlineKeyboardMarkup | None = None,
        fallback: Message | None = None,
    ) -> None:
        """Edit every delivered copy so no stale buttons stay actionable."""
        empty = InlineKeyboardMarkup(inline_keyboard=[])
        edited: set[tuple[int, int]] = set()
        for ref in await clip_repository.card_refs(clip_id, stage):
            markup = (
                owner_markup
                if owner_chat_id is not None and ref.chat_id == owner_chat_id
                else empty
            )
            try:
                if ref.caption is not None:
                    await bot.edit_message_caption(
                        chat_id=ref.chat_id,
                        message_id=ref.message_id,
                        caption=f"{ref.caption}\n\n{suffix}",
                        parse_mode="HTML",
                        reply_markup=markup,
                    )
                else:
                    await bot.edit_message_reply_markup(
                        chat_id=ref.chat_id,
                        message_id=ref.message_id,
                        reply_markup=markup,
                    )
                edited.add((ref.chat_id, ref.message_id))
            except AiogramError:
                logger.exception(
                    "moderation_card_edit_failed",
                    extra={
                        "event": "moderation_card_edit_failed",
                        "stage": stage,
                        "clip_id": clip_id,
                        "chat_id": ref.chat_id,
                    },
                )
        if fallback is None or fallback.chat is None:
            return
        key = (fallback.chat.id, fallback.message_id)
        if key in edited:
            return
        markup = (
            owner_markup
            if owner_chat_id is not None and fallback.chat.id == owner_chat_id
            else empty
        )
        try:
            if fallback.caption is not None:
                await fallback.edit_caption(
                    caption=f"{fallback.caption}\n\n{suffix}",
                    parse_mode="HTML",
                    reply_markup=markup,
                )
            else:
                await fallback.edit_reply_markup(reply_markup=markup)
        except AiogramError:
            logger.exception(
                "moderation_card_edit_failed",
                extra={
                    "event": "moderation_card_edit_failed",
                    "stage": stage,
                    "clip_id": clip_id,
                    "chat_id": fallback.chat.id,
                },
            )

    async def _finish_review(
        query: CallbackQuery,
        clip_id: str,
        outcome: review.ReviewOutcome,
        applied_text: str,
        already_text: str,
        *,
        suffix: str,
    ) -> None:
        if outcome in {review.ReviewOutcome.APPLIED, review.ReviewOutcome.ALREADY_PROCESSED}:
            await _update_cards(
                query.bot,
                clip_id,
                "review",
                suffix,
                fallback=query.message if isinstance(query.message, Message) else None,
            )
            text = (
                already_text
                if outcome is review.ReviewOutcome.ALREADY_PROCESSED
                else applied_text
            )
            await query.answer(text)
            return
        if outcome is review.ReviewOutcome.NOT_OWNER:
            await query.answer(
                "Клип уже у другого админа — попросите его завершить.",
                show_alert=True,
            )
            return
        text = (
            "Клип не найден"
            if outcome is review.ReviewOutcome.NOT_FOUND
            else "Клип уже обработан"
        )
        await query.answer(text, show_alert=True)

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

    @router.callback_query(F.data.startswith("take:") | F.data.startswith("t:"))
    async def take_handler(query: CallbackQuery) -> None:
        clip_id = parse_take_callback(query.data or "")
        if clip_id is None:
            await query.answer("Кнопка устарела, попробуйте новую.", show_alert=True)
            return
        user = query.from_user
        if user is None:
            await query.answer("Не удалось определить пользователя.", show_alert=True)
            return

        name = _admin_name(user)
        result = await clip_repository.claim_clip(
            clip_id,
            user.id,
            name,
            ttl_minutes=claim_minutes,
        )
        if result.status is ClaimStatus.TAKEN:
            clip = await clip_repository.get_clip(clip_id)
            markup = build_keyboard(
                clip_id, clip_url=clip.clip_url if clip is not None else None
            )
            await _update_cards(
                query.bot,
                clip_id,
                "candidate",
                f"👤 Взял: {name}",
                owner_chat_id=user.id,
                owner_markup=markup,
                fallback=query.message if isinstance(query.message, Message) else None,
            )
            logger.info(
                "clip_claimed",
                extra={
                    "event": "clip_claimed",
                    "stage": "moderation",
                    "clip_id": clip_id,
                    "admin_id": user.id,
                },
            )
            await query.answer(
                f"Клип ваш. Время на решение — {claim_minutes} мин."
            )
            return

        if result.status is ClaimStatus.BUSY:
            title = f" «{result.title}»" if result.title else ""
            await query.answer(
                f"У вас уже есть активный клип{title}. Сначала завершите его.",
                show_alert=True,
            )
            return
        if result.status is ClaimStatus.ALREADY_TAKEN:
            owner = result.owner_name or "другой админ"
            await query.answer(f"Клип уже взял {owner}.", show_alert=True)
            return
        await query.answer("Клип уже обработан или недоступен.", show_alert=True)

    @router.callback_query(
        F.data.startswith("clip:")
        | F.data.startswith("a:")
        | F.data.startswith("r:")
    )
    async def moderation_handler(query: CallbackQuery) -> None:
        parsed = parse_callback(query.data or "")
        if parsed is None:
            await query.answer("Неизвестное действие", show_alert=True)
            return

        decision, clip_id = parsed
        user = query.from_user
        name = _admin_name(user) if user is not None else "админ"
        logger.info(
            "clip_moderation_decision",
            extra={
                "event": "clip_moderation_decision",
                "stage": "moderation",
                "clip_id": clip_id,
                "action": decision.value,
                "admin_id": user.id if user is not None else None,
            },
        )
        outcome = await apply_decision(
            clip_repository,
            clip_id,
            decision,
            actor_id=user.id if user is not None else None,
            actor_name=name,
        )
        if outcome in {
            DecisionOutcome.APPLIED,
            DecisionOutcome.ALREADY_PROCESSED,
        }:
            mark = "✅ Одобрил" if decision is Decision.APPROVE else "❌ Отклонил"
            owner = name
            if outcome is DecisionOutcome.ALREADY_PROCESSED:
                current = await clip_repository.get_clip(clip_id)
                if current is not None:
                    owner = current.owner_name or name
                    mark = (
                        "✅ Одобрил"
                        if current.status is ClipStatus.APPROVED
                        else "❌ Отклонил"
                    )
            await _update_cards(
                query.bot,
                clip_id,
                "candidate",
                f"{mark}: {owner}",
                fallback=query.message if isinstance(query.message, Message) else None,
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

        if outcome is DecisionOutcome.NOT_OWNER:
            current = await clip_repository.get_clip(clip_id)
            owner = (current.owner_name if current is not None else None) or "другой админ"
            await query.answer(
                f"Клип уже взял {owner}. Попросите его завершить.",
                show_alert=True,
            )
            return

        text = (
            "Клип не найден"
            if outcome is DecisionOutcome.NOT_FOUND
            else "Клип уже обработан"
        )
        await query.answer(text, show_alert=True)

    @router.callback_query(F.data.startswith("review:"))
    async def review_handler(query: CallbackQuery, state: FSMContext) -> None:
        parsed = parse_review_callback(query.data or "")
        if parsed is None:
            await query.answer("Неизвестное действие", show_alert=True)
            return

        action, clip_id = parsed
        user = query.from_user
        name = _admin_name(user) if user is not None else "админ"
        logger.info(
            "clip_review_action",
            extra={
                "event": "clip_review_action",
                "stage": "review",
                "clip_id": clip_id,
                "action": action.value,
                "admin_id": user.id if user is not None else None,
            },
        )

        if action is not ReviewAction.CANCEL:
            current = await clip_repository.get_clip(clip_id)
            if (
                current is not None
                and current.owner_id is not None
                and (user is None or current.owner_id != user.id)
            ):
                owner = current.owner_name or "другой админ"
                await query.answer(
                    f"Клип на проверке у {owner}. Попросите его завершить.",
                    show_alert=True,
                )
                return

        if action is ReviewAction.PUBLISH:
            outcome = await review.publish_clip(
                clip_repository,
                clip_id,
                publisher=publisher,
                # Мастер уже в канале, локальная копия больше не нужна —
                # но только если заказчик не выключил очистку в конфиге.
                cleaner=cleaner if cleanup_after_publish else None,
                actor_id=user.id if user is not None else None,
            )
            if outcome is review.ReviewOutcome.PUBLISH_FAILED:
                await query.answer(
                    "Не удалось загрузить файл в канал — попробуйте ещё раз",
                    show_alert=True,
                )
                return
            published = await clip_repository.get_clip(clip_id)
            suffix = f"✅ Опубликовал: {name}"
            if published is not None and published.storage_url:
                suffix = f"{suffix}\n🔗 {published.storage_url}"
            await _finish_review(
                query,
                clip_id,
                outcome,
                "Опубликовано",
                "Уже опубликовано",
                suffix=suffix,
            )
            return

        if action is ReviewAction.REJECT:
            outcome = await review.reject_clip(
                clip_repository,
                clip_id,
                comment="rejected_at_review",
                cleaner=cleaner if cleanup_after_reject else None,
                actor_id=user.id if user is not None else None,
            )
            await _finish_review(
                query,
                clip_id,
                outcome,
                "Отклонено",
                "Уже отклонено",
                suffix=f"❌ Отклонил: {name}",
            )
            return

        if action is ReviewAction.REVISE:
            text, markup = await _panel_payload(clip_id)
            await query.bot.send_message(
                query.from_user.id, text, parse_mode="HTML", reply_markup=markup
            )
            await query.answer("Выберите, что изменить")
            return

        if action is ReviewAction.TOGGLE_KARAOKE:
            options = await review.toggle_karaoke(
                clip_repository, clip_id, config=subtitles
            )
            await _refresh_panel(query, clip_id)
            await query.answer(f"Субтитры: {review.effective_mode(options, subtitles)}")
            return

        if action is ReviewAction.EDIT_TEXT:
            await state.set_state(ReviewStates.awaiting_text)
            await state.update_data(clip_id=clip_id)
            await query.answer()
            await query.bot.send_message(
                query.from_user.id,
                "Пришлите новый текст субтитров одним сообщением.\n"
                "Число слов должно совпадать с текущим текстом, "
                "таймкоды берутся из транскрипта. Отмена — /cancel.",
            )
            return

        if action is ReviewAction.EDIT_HOOK:
            await state.set_state(ReviewStates.awaiting_hook)
            await state.update_data(clip_id=clip_id)
            await query.answer()
            await query.bot.send_message(
                query.from_user.id,
                f"Пришлите текст хука (до {MAX_HOOK_CHARS} символов). "
                "Пустое сообщение снимает хук. Отмена — /cancel.",
            )
            return

        if action is ReviewAction.CLEAR_HOOK:
            await review.save_hook(clip_repository, clip_id, None)
            await _refresh_panel(query, clip_id)
            await query.answer("Хук снят")
            return

        if action is ReviewAction.APPLY:
            outcome = await review.request_revision(
                clip_repository,
                clip_id,
                comment="revision_requested",
                actor_id=user.id if user is not None else None,
                dubbing=dubbing_config,
            )
            await _finish_review(
                query,
                clip_id,
                outcome,
                "Отправлено на перерендер",
                "Уже в рендере",
                suffix=f"✏️ Отправил на переделку: {name}",
            )
            return

        if action is ReviewAction.CANCEL:
            await state.clear()
            if isinstance(query.message, Message):
                try:
                    await query.message.delete()
                except AiogramError:
                    logger.exception(
                        "review_panel_delete_failed",
                        extra={
                            "event": "review_panel_delete_failed",
                            "stage": "review",
                            "clip_id": clip_id,
                        },
                    )
            await query.answer("Отменено")
            return

        await query.answer("Неизвестное действие", show_alert=True)

    @router.message(ReviewStates.awaiting_text)
    async def review_text_handler(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        clip_id = data.get("clip_id")
        if not clip_id or message.text is None:
            await state.clear()
            await message.answer("Не понял правку, переделка отменена.")
            return
        if message.text.startswith("/"):
            await state.clear()
            await message.answer("Переделка отменена.")
            return
        try:
            options = await review.save_text_override(
                clip_repository, clip_id, message.text, config=subtitles
            )
        except TextOverrideError as exc:
            await message.answer(f"Правка не принята: {exc}\nПришлите текст ещё раз или /cancel.")
            return
        await state.clear()
        await message.answer(
            "Текст сохранён.",
            reply_markup=_panel_markup(clip_id, options),
        )

    @router.message(ReviewStates.awaiting_hook)
    async def review_hook_handler(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        clip_id = data.get("clip_id")
        if not clip_id or message.text is None:
            await state.clear()
            await message.answer("Не понял хук, переделка отменена.")
            return
        if message.text.startswith("/"):
            await state.clear()
            await message.answer("Переделка отменена.")
            return
        hook_text = " ".join(message.text.split())
        if len(hook_text) > MAX_HOOK_CHARS:
            await message.answer(
                f"Хук длиннее {MAX_HOOK_CHARS} символов, сократите и пришлите снова."
            )
            return
        options = await review.save_hook(clip_repository, clip_id, hook_text)
        await state.clear()
        await message.answer(
            "Хук снят." if not hook_text else "Хук сохранён.",
            reply_markup=_panel_markup(clip_id, options),
        )

    return router
