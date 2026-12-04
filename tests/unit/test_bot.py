from __future__ import annotations

from types import SimpleNamespace

import aiosqlite
import pytest

from shorteditor.bot.app import _build_scheduler_jobs
from shorteditor.bot.cards import Decision
from shorteditor.bot.handlers import DecisionOutcome, apply_decision, count_statuses
from shorteditor.bot.middleware import AdminOnlyMiddleware
from shorteditor.core.statuses import ClipStatus
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository


def test_scheduler_registers_only_supplied_callbacks_with_configured_schedules() -> None:
    async def callback() -> None:
        pass

    jobs = _build_scheduler_jobs(
        {"parser_poll": callback, "daily_digest": callback},
        poll_interval_minutes=15,
        digest_at="21:00",
        candidate_ttl_scan_minutes=10,
        claim_scan_minutes=1,
        disk_check_minutes=5,
        tz="Europe/Moscow",
    )

    assert [job.name for job in jobs] == ["parser_poll", "daily_digest"]
    assert jobs[0].schedule.interval_seconds == 900


@pytest.mark.asyncio
async def test_admin_middleware_rejects_foreign_id() -> None:
    middleware = AdminOnlyMiddleware(admin_ids=[123])
    called = False

    async def handler(event: object, data: dict[str, object]) -> str:
        nonlocal called
        called = True
        return "handler-called"

    event = SimpleNamespace(from_user=SimpleNamespace(id=999))
    result = await middleware(handler, event, {})  # type: ignore[arg-type]

    assert result is None
    assert called is False


@pytest.mark.asyncio
async def test_admin_middleware_accepts_admin_id() -> None:
    middleware = AdminOnlyMiddleware(admin_ids=[123])

    async def handler(event: object, data: dict[str, object]) -> str:
        return "handler-called"

    event = SimpleNamespace(from_user=SimpleNamespace(id=123))
    result = await middleware(handler, event, {})  # type: ignore[arg-type]

    assert result == "handler-called"


@pytest.mark.asyncio
async def test_empty_database_status_counts_are_honest(tmp_path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)

    async with aiosqlite.connect(database_path) as db:
        counts = await count_statuses(db)

    assert counts
    assert all(count == 0 for count in counts.values())


@pytest.mark.asyncio
async def test_late_click_on_expired_card_does_not_change_status(tmp_path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("clip-1")
    await repository.mark_sent_to_admin(
        "clip-1",
        chat_id=77,
        message_id=4321,
        caption="card",
    )
    async with aiosqlite.connect(database_path) as db:
        await db.execute(
            "UPDATE clips SET sent_to_admin_at = '2000-01-01T00:00:00.000Z' WHERE clip_id = 'clip-1'"
        )
        await db.commit()

    assert await repository.expire_candidates(24)
    assert (
        await apply_decision(repository, "clip-1", Decision.APPROVE)
        is DecisionOutcome.INVALID_TRANSITION
    )
    assert await repository.get_status("clip-1") == ClipStatus.REJECTED
    async with aiosqlite.connect(database_path) as db:
        cursor = await db.execute(
            "SELECT rejection_reason FROM clips WHERE clip_id = 'clip-1'"
        )
        assert await cursor.fetchone() == ("expired",)
