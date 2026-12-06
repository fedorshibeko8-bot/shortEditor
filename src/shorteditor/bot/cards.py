from __future__ import annotations

import html
import logging
from collections.abc import Collection
from dataclasses import dataclass
from enum import Enum
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from shorteditor.core.statuses import ClipStatus
from shorteditor.storage.repository import ClipRepository

log = logging.getLogger(__name__)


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
    # Предупреждение админу, например «возможен 18+ контент» (SPEC §3.1).
    warning: str | None = None


class Decision(str, Enum):
    APPROVE = "approve"
    REJECT = "reject"


class CandidateAlreadySent(ValueError):
    pass


class NoFreeAdmins(RuntimeError):
    """Every admin is busy with another card, so nothing was delivered."""


TAKE_CALLBACK_PREFIX = "take"
COMPACT_TAKE_PREFIX = "t"


def _take_callback(clip_id: str) -> str | None:
    readable = f"{TAKE_CALLBACK_PREFIX}:{clip_id}"
    if len(readable.encode("utf-8")) <= MAX_CALLBACK_BYTES:
        return readable
    compact = f"{COMPACT_TAKE_PREFIX}:{clip_id}"
    if len(compact.encode("utf-8")) <= MAX_CALLBACK_BYTES:
        return compact
    return None


def parse_take_callback(data: str) -> str | None:
    for prefix in (f"{TAKE_CALLBACK_PREFIX}:", f"{COMPACT_TAKE_PREFIX}:"):
        if data.startswith(prefix):
            clip_id = data[len(prefix) :]
            return clip_id or None
    return None


def build_claim_keyboard(
    clip_id: str, *, clip_url: str | None = None
) -> InlineKeyboardMarkup:
    """A card that is still in the queue: only «Взять инициативу»."""
    rows: list[list[InlineKeyboardButton]] = []
    data = _take_callback(clip_id)
    if data is None:
        log.warning(
            "candidate_callback_too_long",
            extra={"event": "candidate_callback_too_long", "clip_id": clip_id},
        )
    else:
        rows.append(
            [InlineKeyboardButton(text="✋ Взять инициативу", callback_data=data)]
        )
    safe_url = _safe_clip_url(clip_url) if clip_url else None
    if safe_url is not None:
        rows.append([InlineKeyboardButton(text="🎬 Открыть на Twitch", url=safe_url)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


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
    # URL itself is the link text: the admin can copy it or tap it, and it stays
    # readable when Telegram strips formatting on forward.
    link = (
        f'\nКлип: <a href="{html.escape(safe_url, quote=True)}">'
        f"{html.escape(safe_url)}</a>"
        if safe_url is not None
        else ""
    )
    warning = f"\n⚠️ {html.escape(card.warning)}" if card.warning else ""
    return (
        f"<b>{html.escape(card.title)}</b>\n"
        f"Автор: {html.escape(card.channel_name)}\n"
        f"Категория: {html.escape(card.category_name)}\n"
        f"Длительность: {duration} сек\n"
        f"Просмотры: {views}"
        f"{link}"
        f"{warning}"
    )


_COMPACT_ACTION = {Decision.APPROVE.value: "a", Decision.REJECT.value: "r"}


def _candidate_callback(decision: Decision, clip_id: str) -> str | None:
    """Return Telegram-safe callback data, or ``None`` when the id is too long.

    The readable ``clip:<action>:<id>`` form is kept while it fits. Long Twitch
    slugs fall back to ``a:<id>`` / ``r:<id>`` so the card stays actionable
    instead of failing with ``BUTTON_DATA_INVALID``.
    """
    readable = f"clip:{decision.value}:{clip_id}"
    if len(readable.encode("utf-8")) <= MAX_CALLBACK_BYTES:
        return readable
    compact = f"{_COMPACT_ACTION[decision.value]}:{clip_id}"
    if len(compact.encode("utf-8")) <= MAX_CALLBACK_BYTES:
        return compact
    return None


def build_keyboard(clip_id: str, *, clip_url: str | None = None) -> InlineKeyboardMarkup:
    if not clip_id or ":" in clip_id:
        raise ValueError("clip_id must be non-empty and contain no colons")
    rows: list[list[InlineKeyboardButton]] = []
    approve = _candidate_callback(Decision.APPROVE, clip_id)
    reject = _candidate_callback(Decision.REJECT, clip_id)
    if approve is not None and reject is not None:
        rows.append(
            [
                InlineKeyboardButton(text="✅ Одобрить", callback_data=approve),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=reject),
            ]
        )
    else:
        # Delivery still matters more than the buttons: keep the Twitch link.
        log.warning(
            "candidate_callback_too_long",
            extra={"event": "candidate_callback_too_long", "clip_id": clip_id},
        )
    safe_url = _safe_clip_url(clip_url) if clip_url else None
    if safe_url is not None:
        rows.append(
            [InlineKeyboardButton(text="🎬 Открыть на Twitch", url=safe_url)]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def parse_callback(data: str) -> tuple[Decision, str] | None:
    # Compact form used when a long clip id would not fit Telegram's 64-byte cap.
    if len(data) > 2 and data[0] in {"a", "r"} and data[1] == ":":
        decision = Decision.APPROVE if data[0] == "a" else Decision.REJECT
        return decision, data[2:]
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "clip" or not parts[2]:
        return None
    try:
        decision = Decision(parts[1])
    except ValueError:
        return None
    return decision, parts[2]


async def send_candidate_to_admins(
    bot: Bot,
    chat_ids: Collection[int],
    card: CandidateCard,
    repository: ClipRepository,
) -> int:
    """Announce a candidate only to admins who are not busy with another card."""
    ids = tuple(chat_ids)
    if not ids:
        raise ValueError("at least one admin id is required")
    if await repository.get_status(card.clip_id) != ClipStatus.NEW:
        raise CandidateAlreadySent(f"Candidate {card.clip_id} is not new")

    busy = await repository.busy_admin_ids(ids)
    recipients = tuple(chat_id for chat_id in ids if chat_id not in busy)
    if not recipients:
        raise NoFreeAdmins(f"Candidate {card.clip_id}: every admin is busy")

    caption = format_card(card)
    reply_markup = build_claim_keyboard(card.clip_id, clip_url=card.clip_url)
    delivered: list[tuple[int, int]] = []
    errors: list[Exception] = []
    for chat_id in recipients:
        try:
            message = await bot.send_photo(
                chat_id=chat_id,
                photo=card.thumbnail_url,
                caption=caption,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
        except Exception as exc:  # noqa: BLE001 - one unreachable admin must not block others
            errors.append(exc)
            # Без этого лога недоступный админ молча не получает карточки,
            # и выглядит так, будто бот ничего не присылал.
            log.warning(
                "candidate_card_delivery_failed",
                extra={
                    "event": "candidate_card_delivery_failed",
                    "stage": "moderation",
                    "clip_id": card.clip_id,
                    "chat_id": chat_id,
                    "error": str(exc),
                },
            )
            continue
        delivered.append((chat_id, message.message_id))
    if not delivered:
        if errors:
            raise errors[-1]
        raise RuntimeError(f"Candidate {card.clip_id} could not be delivered to any admin")

    await repository.record_cards(
        card.clip_id,
        "candidate",
        [(chat_id, message_id, caption) for chat_id, message_id in delivered],
    )
    # Reference the chat that actually received the card: expiry edits/deletes it.
    registered = await repository.mark_sent_to_admin(
        card.clip_id,
        chat_id=delivered[0][0],
        message_id=delivered[0][1],
        caption=caption,
    )
    if not registered:
        raise CandidateAlreadySent(f"Candidate {card.clip_id} is no longer new")
    return delivered[0][1]


async def send_candidate(
    bot: Bot,
    chat_id: int,
    card: CandidateCard,
    repository: ClipRepository,
) -> int:
    """Backward-compatible single-admin wrapper."""
    return await send_candidate_to_admins(bot, [chat_id], card, repository)


class ReviewAction(str, Enum):
    """Moderation #2 buttons (SPEC §3.7)."""

    PUBLISH = "publish"
    REVISE = "revise"
    REJECT = "reject"
    TOGGLE_KARAOKE = "karaoke"
    EDIT_TEXT = "text"
    EDIT_HOOK = "hook"
    CLEAR_HOOK = "clearhook"
    APPLY = "apply"
    CANCEL = "cancel"


REVIEW_CALLBACK_PREFIX = "review"
MAX_CALLBACK_BYTES = 64


def _review_callback(action: ReviewAction, clip_id: str) -> str:
    if not clip_id or ":" in clip_id:
        raise ValueError("clip_id must be non-empty and contain no colons")
    data = f"{REVIEW_CALLBACK_PREFIX}:{action.value}:{clip_id}"
    if len(data.encode("utf-8")) > MAX_CALLBACK_BYTES:
        raise ValueError("clip_id is too long for Telegram callback data")
    return data


def parse_review_callback(data: str) -> tuple[ReviewAction, str] | None:
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != REVIEW_CALLBACK_PREFIX or not parts[2]:
        return None
    try:
        action = ReviewAction(parts[1])
    except ValueError:
        return None
    return action, parts[2]


def build_review_keyboard(clip_id: str) -> InlineKeyboardMarkup:
    """«Опубликовать» / «На переделку» / «Отказ» for a finished render."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🚀 Опубликовать",
                    callback_data=_review_callback(ReviewAction.PUBLISH, clip_id),
                )
            ],
            [
                InlineKeyboardButton(
                    text="✏️ На переделку",
                    callback_data=_review_callback(ReviewAction.REVISE, clip_id),
                ),
                InlineKeyboardButton(
                    text="🗑 Отказ",
                    callback_data=_review_callback(ReviewAction.REJECT, clip_id),
                ),
            ],
        ]
    )


def build_revision_keyboard(
    clip_id: str,
    *,
    mode: str,
    has_hook: bool,
    has_text_override: bool,
) -> InlineKeyboardMarkup:
    """Revision panel: text / karaoke / hook, then re-render or cancel."""
    karaoke_on = mode == "karaoke"
    rows = [
        [
            InlineKeyboardButton(
                text=f"🎤 Karaoke: {'вкл' if karaoke_on else 'выкл'}",
                callback_data=_review_callback(ReviewAction.TOGGLE_KARAOKE, clip_id),
            )
        ],
        [
            InlineKeyboardButton(
                text=(
                    "🏷 Текст: изменён"
                    if has_text_override
                    else "🏷 Изменить текст субтитров"
                ),
                callback_data=_review_callback(ReviewAction.EDIT_TEXT, clip_id),
            )
        ],
        [
            InlineKeyboardButton(
                text="✏️ Задать хук" if not has_hook else "✏️ Заменить хук",
                callback_data=_review_callback(ReviewAction.EDIT_HOOK, clip_id),
            ),
            InlineKeyboardButton(
                text="🚫 Снять хук",
                callback_data=_review_callback(ReviewAction.CLEAR_HOOK, clip_id),
            ),
        ],
        [
            InlineKeyboardButton(
                text="🔁 Перерендерить",
                callback_data=_review_callback(ReviewAction.APPLY, clip_id),
            ),
            InlineKeyboardButton(
                text="✖️ Отмена",
                callback_data=_review_callback(ReviewAction.CANCEL, clip_id),
            ),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_review_caption(
    *,
    title: str | None,
    channel_name: str | None,
    version: int,
    mode: str,
    hook_text: str | None,
    size_bytes: int | None,
    comment: str | None = None,
    dubbing: dict[str, object] | None = None,
) -> str:
    lines = [f"<b>{html.escape(title or 'Без названия')}</b>"]
    if channel_name:
        lines.append(f"Автор: {html.escape(channel_name)}")
    lines.append(f"Версия: {version} · Субтитры: {html.escape(mode)}")
    if hook_text:
        lines.append(f"Хук: {html.escape(hook_text)}")
    if size_bytes:
        lines.append(f"Размер: {size_bytes / (1024 * 1024):.1f} МБ")
    if dubbing:
        lines.append(format_dubbing_line(dubbing))
    if comment:
        lines.append(f"Комментарий: {html.escape(comment)}")
    return "\n".join(lines)


def format_dubbing_line(dubbing: dict[str, object]) -> str:
    """`🌐 EN→RU · AI-озвучка` plus a warning when ducking fell back."""
    source = str(dubbing.get("source_language") or "?").upper()
    target = str(dubbing.get("target_language") or "?").upper()
    voice = dubbing.get("voice")
    gender = dubbing.get("voice_gender")
    details = " · ".join(str(item) for item in (voice, gender) if item)
    line = f"🌐 {html.escape(source)}→{html.escape(target)} · AI-озвучка"
    if details:
        line = f"{line} ({html.escape(details)})"
    mode = str(dubbing.get("duck_mode") or "")
    if mode and mode != "sidechain":
        line = f"{line}\n⚠️ Ducking недоступен: игра приглушена постоянно"
    return line
