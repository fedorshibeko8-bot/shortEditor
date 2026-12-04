from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite
import pytest

from shorteditor.bot.expiry import cleanup_journal
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository

_ISO = "%Y-%m-%dT%H:%M:%fZ"


def _start_of_cutoff_day(days: int) -> str:
    """A timestamp definitely older than `days`, on the cutoff date itself."""
    moment = (datetime.now(UTC) - timedelta(days=days)).replace(
        hour=0, minute=0, second=0, microsecond=0
    ) - timedelta(seconds=1)
    return moment.strftime(_ISO)


@pytest.mark.asyncio
async def test_cleanup_old_records_removes_only_expired_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)

    for clip_id in ("old", "old_same_day", "fresh"):
        assert await repository.create_clip(clip_id, title=clip_id)

    old_iso = (datetime.now(UTC) - timedelta(days=8)).strftime(_ISO)
    fresh_iso = (datetime.now(UTC) - timedelta(days=1)).strftime(_ISO)
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "UPDATE clips SET created_record_at = ? WHERE clip_id = 'old'", (old_iso,)
        )
        await db.execute(
            "UPDATE clips SET created_record_at = ? WHERE clip_id = 'old_same_day'",
            (_start_of_cutoff_day(7),),
        )
        await db.execute(
            "UPDATE clips SET created_record_at = ? WHERE clip_id = 'fresh'", (fresh_iso,)
        )
        for clip_id, created_at in (
            ("old", old_iso),
            ("old_same_day", _start_of_cutoff_day(7)),
            ("fresh", fresh_iso),
        ):
            await db.execute(
                "INSERT INTO events(clip_id, event_type, created_at) VALUES (?, ?, ?)",
                (clip_id, "created", created_at),
            )
        await db.commit()

    assert await repository.cleanup_old_records(7) == (2, 2)

    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute("SELECT clip_id FROM clips ORDER BY clip_id")
        clips = [row[0] for row in await cursor.fetchall()]
        cursor = await db.execute("SELECT clip_id FROM events ORDER BY clip_id")
        events = [row[0] for row in await cursor.fetchall()]

    assert clips == ["fresh"]
    assert events == ["fresh"]


@pytest.mark.asyncio
async def test_cleanup_old_records_rejects_invalid_retention(tmp_path: Path) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)

    with pytest.raises(ValueError, match="at least 1"):
        await repository.cleanup_old_records(0)


@pytest.mark.asyncio
async def test_cleanup_journal_uses_configured_retention(tmp_path: Path) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)
    assert await repository.create_clip("stale", title="Stale")

    old_iso = (datetime.now(UTC) - timedelta(days=30)).strftime(_ISO)
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "UPDATE clips SET created_record_at = ? WHERE clip_id = 'stale'", (old_iso,)
        )
        await db.execute(
            "INSERT INTO events(clip_id, event_type, created_at) VALUES (?, ?, ?)",
            ("stale", "created", old_iso),
        )
        await db.commit()

    assert await cleanup_journal(repository, 7) == (1, 1)
    assert await repository.get_status("stale") is None
