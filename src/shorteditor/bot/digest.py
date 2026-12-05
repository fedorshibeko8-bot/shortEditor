from __future__ import annotations

import logging
from typing import Protocol

from shorteditor.storage.repository import ClipRepository, DigestCounts

logger = logging.getLogger(__name__)


class DigestNotifier(Protocol):
    async def send(self, text: str) -> None: ...


def build_digest_text(counts: DigestCounts, *, hours: int = 24) -> str:
    """Суточная сводка. Просроченные клипы — отдельной строкой (SPEC §3.9).

    Их нельзя складывать с отказами админа: никто не принимал решения, а
    «отклонено админом» должно означать именно действие человека.
    """
    return "\n".join(
        [
            f"📊 Сводка за {hours} ч",
            f"Найдено: {counts.found}",
            f"Одобрено: {counts.approved}",
            f"Опубликовано: {counts.published}",
            f"Отклонено админом: {counts.rejected}",
            f"Просрочено без решения: {counts.expired}",
            f"Ошибки: {counts.failed}",
        ]
    )


async def send_daily_digest(
    repository: ClipRepository,
    notifier: DigestNotifier,
    *,
    hours: int = 24,
) -> str:
    """Считает окно и отправляет сводку. Возвращает текст (для тестов и логов)."""

    counts = await repository.digest_counts(hours=hours)
    text = build_digest_text(counts, hours=hours)
    await notifier.send(text)
    logger.info(
        "daily_digest_sent",
        extra={
            "event": "daily_digest_sent",
            "stage": "digest",
            "hours": hours,
            **counts.as_dict(),
        },
    )
    return text
