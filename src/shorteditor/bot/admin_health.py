"""Startup check that every configured admin can actually receive cards."""

from __future__ import annotations

import logging
from collections.abc import Collection

from aiogram import Bot

log = logging.getLogger(__name__)


async def find_unreachable_admins(
    bot: Bot,
    admin_ids: Collection[int],
    *,
    logger: logging.Logger | None = None,
    log_each: bool = True,
) -> tuple[int, ...]:
    """Return admin IDs the bot cannot open a private chat with.

    Telegram answers ``chat not found`` until a person presses Start in the
    bot's DM, so a freshly added admin silently receives nothing. Checking at
    startup turns that silence into an explicit log line.
    """
    log_ = logger or log
    unreachable: list[int] = []
    for chat_id in admin_ids:
        try:
            await bot.get_chat(chat_id)
        except Exception as exc:  # noqa: BLE001 - any failure means «no delivery»
            unreachable.append(chat_id)
            if log_each:
                log_.warning(
                    "admin_chat_unreachable",
                    extra={
                        "event": "admin_chat_unreachable",
                        "stage": "startup",
                        "chat_id": chat_id,
                        "error": str(exc),
                    },
                )
    if unreachable and log_each:
        log_.warning(
            "admin_chats_unreachable_summary",
            extra={
                "event": "admin_chats_unreachable_summary",
                "stage": "startup",
                "unreachable": list(unreachable),
                "hint": "each admin must press Start in the bot DM",
            },
        )
    return tuple(unreachable)


class AdminReachability:
    """Live set of admins without a chat, refreshed while the bot runs.

    The set is mutated in place, so notifiers that keep a reference start
    delivering to an admin as soon as they press Start — no restart needed.
    """

    def __init__(self, admin_ids: Collection[int]) -> None:
        self.admin_ids = tuple(admin_ids)
        self.unreachable: set[int] = set()
        self._initialized = False

    async def refresh(
        self, bot: Bot, *, logger: logging.Logger | None = None
    ) -> set[int]:
        """Re-check every admin; log only transitions, not repeats."""
        log_ = logger or log
        first_run = not self._initialized
        found = set(
            await find_unreachable_admins(
                bot, self.admin_ids, logger=log_, log_each=first_run
            )
        )
        became_reachable = self.unreachable - found
        became_unreachable = found - self.unreachable
        self.unreachable.clear()
        self.unreachable.update(found)
        self._initialized = True

        if first_run:
            return set(self.unreachable)

        for chat_id in sorted(became_reachable):
            log_.info(
                "admin_chat_reachable",
                extra={
                    "event": "admin_chat_reachable",
                    "stage": "startup",
                    "chat_id": chat_id,
                },
            )
        for chat_id in sorted(became_unreachable):
            log_.warning(
                "admin_chat_lost",
                extra={
                    "event": "admin_chat_lost",
                    "stage": "startup",
                    "chat_id": chat_id,
                },
            )
        return set(self.unreachable)

    def __contains__(self, chat_id: object) -> bool:
        return chat_id in self.unreachable
