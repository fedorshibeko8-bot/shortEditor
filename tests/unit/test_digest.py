from __future__ import annotations

from pathlib import Path

import aiosqlite
import pytest

from shorteditor.bot.digest import build_digest_text, send_daily_digest
from shorteditor.core.statuses import ClipStatus
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository, DigestCounts


async def prepare(tmp_path: Path) -> ClipRepository:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    return ClipRepository(database_path)


class RecordingNotifier:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def send(self, text: str) -> None:
        self.messages.append(text)


def test_digest_text_keeps_expired_out_of_admin_rejections() -> None:
    text = build_digest_text(
        DigestCounts(
            found=7, approved=3, published=2, rejected=1, expired=4, failed=1
        )
    )

    assert "Найдено: 7" in text
    assert "Одобрено: 3" in text
    assert "Опубликовано: 2" in text
    assert "Отклонено админом: 1" in text
    assert "Просрочено без решения: 4" in text
    assert "Ошибки: 1" in text


@pytest.mark.asyncio
async def test_digest_counts_from_the_database(tmp_path: Path) -> None:
    repository = await prepare(tmp_path)
    for clip_id in ("just-found", "approved", "published", "rejected", "expired", "failed"):
        await repository.create_clip(clip_id, title=clip_id)

    # Real transition: it also writes the `status_transition` event the SQL reads.
    await repository.transition("approved", ClipStatus.SENT_TO_ADMIN)
    await repository.transition("approved", ClipStatus.APPROVED)

    async with aiosqlite.connect(repository.database_path) as db:
        await db.execute(
            "UPDATE clips SET status = 'published', "
            "published_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE clip_id = 'published'"
        )
        await db.execute(
            "UPDATE clips SET status = 'rejected', "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE clip_id = 'rejected'"
        )
        await db.execute(
            "UPDATE clips SET status = 'rejected', rejection_reason = 'expired', "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE clip_id = 'expired'"
        )
        await db.execute(
            "UPDATE clips SET status = 'failed', "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE clip_id = 'failed'"
        )
        # Старый клип не должен попадать в суточное окно.
        await db.execute(
            "UPDATE clips SET created_record_at = '2020-01-01T00:00:00Z' "
            "WHERE clip_id = 'just-found'"
        )
        await db.commit()

    counts = await repository.digest_counts(hours=24)

    assert counts.found == 5
    assert counts.approved == 1
    assert counts.published == 1
    assert counts.rejected == 1
    assert counts.expired == 1
    assert counts.failed == 1


@pytest.mark.asyncio
async def test_send_daily_digest_notifies_with_the_counts(tmp_path: Path) -> None:
    repository = await prepare(tmp_path)
    await repository.create_clip("clip-1", title="Клип")
    notifier = RecordingNotifier()

    text = await send_daily_digest(repository, notifier)

    assert notifier.messages == [text]
    assert "Найдено: 1" in text
    assert "Просрочено без решения: 0" in text


@pytest.mark.asyncio
async def test_empty_database_gives_honest_zeroes(tmp_path: Path) -> None:
    repository = await prepare(tmp_path)

    counts = await repository.digest_counts()

    assert counts.as_dict() == {
        "found": 0,
        "approved": 0,
        "published": 0,
        "rejected": 0,
        "expired": 0,
        "failed": 0,
    }
