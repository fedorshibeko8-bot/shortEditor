import asyncio
from pathlib import Path

import aiosqlite
import pytest

from shorteditor.core.statuses import ClipStatus
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository


@pytest.mark.asyncio
async def test_database_uses_rollback_journal(tmp_path: Path) -> None:
    # WAL on Windows loses the `-shm` race between two connections and reports
    # "attempt to write a readonly database"; see D-061.
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)

    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute("PRAGMA journal_mode")
        row = await cursor.fetchone()

    assert row is not None and row[0].lower() == "delete"


@pytest.mark.asyncio
async def test_idempotent_migration_creates_tables_and_ttl_index(tmp_path: Path) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    await initialize_database(db_path)

    async with aiosqlite.connect(db_path) as db:
        tables_cursor = await db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
        tables = {row[0] for row in await tables_cursor.fetchall()}
        columns_cursor = await db.execute("PRAGMA table_info(clips)")
        clip_columns = {row[1] for row in await columns_cursor.fetchall()}
        indexes_cursor = await db.execute("PRAGMA index_list(clips)")
        indexes = {row[1] for row in await indexes_cursor.fetchall()}
        migrations_cursor = await db.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        )
        migrations = [row[0] for row in await migrations_cursor.fetchall()]

    assert {
        "clips",
        "renders",
        "events",
        "schema_migrations",
        "background_job_locks",
        "render_options",
        "dubs",
    } <= tables
    assert "sent_to_admin_at" in clip_columns
    assert {"card_chat_id", "card_message_id", "card_caption"} <= clip_columns
    assert "idx_clips_status_sent_at" in indexes
    assert "language" in clip_columns
    assert migrations == [1, 2, 3, 4, 5, 6, 7, 8]


@pytest.mark.asyncio
async def test_migration_upgrades_existing_clips_table(tmp_path: Path) -> None:
    db_path = tmp_path / "shorteditor.db"
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "CREATE TABLE clips (clip_id TEXT PRIMARY KEY, status TEXT NOT NULL)"
        )
        await db.execute(
            "INSERT INTO clips(clip_id, status) VALUES ('existing-clip', 'new')"
        )
        await db.commit()

    await initialize_database(db_path)

    async with aiosqlite.connect(db_path) as db:
        columns_cursor = await db.execute("PRAGMA table_info(clips)")
        columns = {row[1] for row in await columns_cursor.fetchall()}
        cursor = await db.execute("SELECT status FROM clips WHERE clip_id = 'existing-clip'")
        existing_clip = await cursor.fetchone()
    assert "sent_to_admin_at" in columns
    assert {"card_chat_id", "card_message_id", "card_caption"} <= columns
    assert existing_clip == ("new",)


@pytest.mark.asyncio
async def test_repository_updates_status_and_sent_admin_timestamp(tmp_path: Path) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)
    await repository.create_clip("clip-1", title="Test")

    assert await repository.get_status("clip-1") == ClipStatus.NEW
    assert await repository.transition("clip-1", ClipStatus.SENT_TO_ADMIN)
    assert await repository.transition("clip-1", ClipStatus.APPROVED)
    assert await repository.get_status("clip-1") == ClipStatus.APPROVED

    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute(
            "SELECT sent_to_admin_at FROM clips WHERE clip_id = 'clip-1'"
        )
        row = await cursor.fetchone()
    assert row[0]


@pytest.mark.asyncio
async def test_create_clip_reports_insert_and_duplicate_results(tmp_path: Path) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)

    assert await repository.create_clip("clip-1", title="First")
    assert not await repository.create_clip("clip-1", title="Duplicate")

    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute("SELECT COUNT(*) FROM clips WHERE clip_id = 'clip-1'")
        assert await cursor.fetchone() == (1,)


@pytest.mark.asyncio
async def test_create_clip_can_store_a_pre_moderation_reject(tmp_path: Path) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)

    assert await repository.create_clip(
        "foreign-clip",
        status=ClipStatus.REJECTED,
        rejection_reason="language_audio:en:0.95",
    )

    assert await repository.get_status("foreign-clip") is ClipStatus.REJECTED
    assert await repository.existing_clip_ids(["foreign-clip"]) == {"foreign-clip"}
    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute(
            "SELECT rejection_reason FROM clips WHERE clip_id = 'foreign-clip'"
        )
        assert await cursor.fetchone() == ("language_audio:en:0.95",)


@pytest.mark.asyncio
async def test_existing_clip_ids_chunks_input_and_handles_empty_iterable(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)
    await repository.create_clip("candidate-5")
    await repository.create_clip("candidate-1000")

    all_ids = (f"candidate-{index}" for index in range(1001))
    assert await repository.existing_clip_ids(all_ids) == {"candidate-5", "candidate-1000"}
    assert await repository.existing_clip_ids(iter(())) == set()


@pytest.mark.asyncio
async def test_existing_clip_ids_skip_new_keeps_undelivered_clips_retryable(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)
    await repository.create_clip("undelivered")
    await repository.create_clip("delivered")
    await repository.mark_sent_to_admin(
        "delivered", chat_id=1, message_id=2, caption="card"
    )

    ids = ["undelivered", "delivered"]
    assert await repository.existing_clip_ids(ids) == {"undelivered", "delivered"}
    # Клип, чья карточка никому не дошла, обязан попасть в следующий опрос.
    assert await repository.existing_clip_ids(ids, skip_new=True) == {"delivered"}


@pytest.mark.asyncio
async def test_mark_sent_to_admin_stores_card_reference_once(tmp_path: Path) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)
    await repository.create_clip("clip-1")

    assert await repository.mark_sent_to_admin(
        "clip-1",
        chat_id=77,
        message_id=4321,
        caption="<b>Title</b>",
    )
    assert not await repository.mark_sent_to_admin(
        "clip-1",
        chat_id=77,
        message_id=9999,
        caption="second",
    )

    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute(
            """
            SELECT status, sent_to_admin_at, card_chat_id, card_message_id, card_caption
            FROM clips WHERE clip_id = 'clip-1'
            """
        )
        status, sent_at, chat_id, message_id, caption = await cursor.fetchone()
        events_cursor = await db.execute(
            "SELECT COUNT(*) FROM events WHERE clip_id = 'clip-1' AND event_type = ?",
            ("status_transition",),
        )
        event_count = (await events_cursor.fetchone())[0]

    assert status == ClipStatus.SENT_TO_ADMIN.value
    assert sent_at
    assert (chat_id, message_id, caption) == (77, 4321, "<b>Title</b>")
    assert event_count == 1


@pytest.mark.asyncio
async def test_expire_candidates_rejects_only_stale_cards(tmp_path: Path) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)
    for clip_id in ("stale-a", "stale-b", "fresh", "untouched"):
        await repository.create_clip(clip_id)
        if clip_id != "untouched":
            await repository.mark_sent_to_admin(
                clip_id,
                chat_id=77,
                message_id=1000,
                caption=f"card {clip_id}",
            )

    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "UPDATE clips SET sent_to_admin_at = '2000-01-01T00:00:00.000Z' WHERE clip_id = 'stale-a'"
        )
        await db.execute(
            "UPDATE clips SET sent_to_admin_at = '2000-01-02T00:00:00.000Z' WHERE clip_id = 'stale-b'"
        )
        await db.commit()

    assert [candidate.clip_id for candidate in await repository.expire_candidates(24, limit=1)] == [
        "stale-a"
    ]
    assert [candidate.clip_id for candidate in await repository.expire_candidates(24)] == [
        "stale-b"
    ]
    assert await repository.expire_candidates(24) == []
    assert await repository.get_status("fresh") == ClipStatus.SENT_TO_ADMIN
    assert await repository.get_status("untouched") == ClipStatus.NEW

    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute(
            "SELECT clip_id, rejection_reason FROM clips WHERE clip_id LIKE 'stale-%' ORDER BY clip_id"
        )
        stale_rows = await cursor.fetchall()
        statuses_cursor = await db.execute(
            "SELECT status FROM clips WHERE clip_id LIKE 'stale-%'"
        )
        stale_statuses = {row[0] for row in await statuses_cursor.fetchall()}

    assert stale_rows == [("stale-a", "expired"), ("stale-b", "expired")]
    assert stale_statuses == {ClipStatus.REJECTED.value}


@pytest.mark.asyncio
async def test_expire_candidates_returns_card_reference_and_validates_arguments(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)
    await repository.create_clip("clip-1")
    await repository.mark_sent_to_admin(
        "clip-1",
        chat_id=77,
        message_id=4321,
        caption="<b>Card</b>",
    )
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "UPDATE clips SET sent_to_admin_at = '2000-01-01T00:00:00.000Z' WHERE clip_id = 'clip-1'"
        )
        await db.commit()

    candidate = (await repository.expire_candidates(1))[0]
    assert candidate.clip_id == "clip-1"
    assert candidate.chat_id == 77
    assert candidate.message_id == 4321
    assert candidate.caption == "<b>Card</b>"

    with pytest.raises(ValueError):
        await repository.expire_candidates(0)
    with pytest.raises(ValueError):
        await repository.expire_candidates(1, limit=0)


@pytest.mark.asyncio
async def test_expired_rejects_are_counted_apart_from_manual_rejects(
    tmp_path: Path,
) -> None:
    from shorteditor.bot.handlers import count_expired, count_statuses

    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)
    await repository.create_clip("manual")
    await repository.create_clip("expired")
    await repository.transition("manual", ClipStatus.SENT_TO_ADMIN)
    await repository.transition("manual", ClipStatus.REJECTED, rejection_reason="admin")
    await repository.transition("expired", ClipStatus.SENT_TO_ADMIN)
    await repository.transition("expired", ClipStatus.REJECTED, rejection_reason="expired")

    async with aiosqlite.connect(db_path) as db:
        counts = await count_statuses(db)
        expired = await count_expired(db)

    assert counts[ClipStatus.REJECTED.value] == 1
    assert expired == 1
    assert sum(counts.values()) + expired == 2


@pytest.mark.asyncio
async def test_repository_does_not_double_process_claim(tmp_path: Path) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)
    await repository.create_clip("clip-1")
    await repository.transition("clip-1", ClipStatus.SENT_TO_ADMIN)
    await repository.transition("clip-1", ClipStatus.APPROVED)

    first, second = await asyncio.gather(
        repository.claim_next("worker-a", (ClipStatus.APPROVED,)),
        repository.claim_next("worker-b", (ClipStatus.APPROVED,)),
    )

    assert {first, second} == {"clip-1", None}


@pytest.mark.asyncio
async def test_repository_release_claim_allows_claim_again(tmp_path: Path) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)
    await repository.create_clip("clip-1")
    await repository.transition("clip-1", ClipStatus.SENT_TO_ADMIN)
    await repository.transition("clip-1", ClipStatus.APPROVED)

    assert await repository.claim_next("worker-a", (ClipStatus.APPROVED,))
    assert await repository.release_claim("clip-1", "worker-a")
    assert await repository.claim_next("worker-b", (ClipStatus.APPROVED,))


@pytest.mark.asyncio
async def test_expired_claim_is_released_and_reclaimed_with_new_attempt(tmp_path: Path) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)
    await repository.create_clip("clip-1")
    await repository.transition("clip-1", ClipStatus.SENT_TO_ADMIN)
    await repository.transition("clip-1", ClipStatus.APPROVED)
    assert await repository.claim_next("worker-a", (ClipStatus.APPROVED,))

    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "UPDATE clips SET claimed_at = '2000-01-01T00:00:00.000Z' WHERE clip_id = 'clip-1'"
        )
        await db.commit()

    assert await repository.release_expired_claims(15) == 1
    assert await repository.claim_next("worker-b", (ClipStatus.APPROVED,)) == "clip-1"
    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute(
            "SELECT attempt_count FROM clips WHERE clip_id = 'clip-1'"
        )
        assert (await cursor.fetchone())[0] == 2


@pytest.mark.asyncio
async def test_fresh_claim_is_not_released(tmp_path: Path) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)
    await repository.create_clip("clip-1")
    await repository.transition("clip-1", ClipStatus.SENT_TO_ADMIN)
    await repository.transition("clip-1", ClipStatus.APPROVED)

    assert await repository.claim_next("worker-a", (ClipStatus.APPROVED,))
    assert await repository.release_expired_claims(15) == 0
    assert await repository.claim_next("worker-b", (ClipStatus.APPROVED,)) is None


@pytest.mark.asyncio
async def test_claim_poll_persists_expired_release_even_without_matching_clip(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "shorteditor.db"
    await initialize_database(db_path)
    repository = ClipRepository(db_path)
    await repository.create_clip("clip-1")
    await repository.transition("clip-1", ClipStatus.SENT_TO_ADMIN)
    await repository.transition("clip-1", ClipStatus.APPROVED)
    assert await repository.claim_next("worker-a", (ClipStatus.APPROVED,))
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "UPDATE clips SET claimed_at = '2000-01-01T00:00:00.000Z' WHERE clip_id = 'clip-1'"
        )
        await db.commit()

    assert await repository.claim_next("worker-b", (ClipStatus.TRANSCRIBING,)) is None
    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute(
            "SELECT worker_claim, claimed_at FROM clips WHERE clip_id = 'clip-1'"
        )
        assert await cursor.fetchone() == (None, None)


async def _clip_under_review(tmp_path: Path, clip_id: str = "clip-1") -> ClipRepository:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip(clip_id)
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
        ClipStatus.RENDERING,
    ):
        await repository.transition(clip_id, target)
    record = await repository.begin_render(clip_id)
    await repository.complete_render(
        clip_id,
        record.version,
        file_path="/tmp/render.mp4",
        width=1080,
        height=1920,
        fps="30",
        duration_sec=10.0,
        size_bytes=1000,
        crf=20,
        subtitles_mode="karaoke",
        hook_text=None,
    )
    await repository.mark_render_delivered(clip_id, record.version)
    await repository.transition(clip_id, ClipStatus.SENT_FOR_REVIEW)
    return repository


@pytest.mark.asyncio
async def test_render_options_roundtrip_and_clear(tmp_path: Path) -> None:
    from shorteditor.storage.repository import RenderOptions

    repository = await _clip_under_review(tmp_path)
    assert await repository.load_render_options("clip-1") is None

    await repository.save_render_options(
        "clip-1",
        RenderOptions(text_override="новый текст", subtitles_mode="lines", hook_text="ХУК"),
    )
    loaded = await repository.load_render_options("clip-1")
    assert loaded == RenderOptions(
        text_override="новый текст", subtitles_mode="lines", hook_text="ХУК"
    )

    await repository.save_render_options(
        "clip-1", RenderOptions(text_override="новый текст")
    )
    assert (await repository.load_render_options("clip-1")).hook_text is None

    assert await repository.clear_render_options("clip-1") is True
    assert await repository.load_render_options("clip-1") is None


@pytest.mark.asyncio
async def test_begin_render_increments_version_and_complete_records_metadata(
    tmp_path: Path,
) -> None:
    repository = await _clip_under_review(tmp_path)

    second = await repository.begin_render("clip-1")
    await repository.complete_render(
        "clip-1",
        second.version,
        file_path="/tmp/v2.mp4",
        width=1080,
        height=1920,
        fps="60",
        duration_sec=12.5,
        size_bytes=2048,
        crf=24,
        subtitles_mode="lines",
        hook_text="ХУК",
    )

    assert second.version == 2
    records = await repository.list_renders("clip-1")
    assert [record.version for record in records] == [1, 2]
    latest = records[-1]
    assert latest.file_path == "/tmp/v2.mp4"
    assert latest.fps == "60"
    assert latest.size_bytes == 2048
    assert latest.crf == 24
    assert latest.hook_text == "ХУК"
    assert latest.duration_sec == 12.5


@pytest.mark.asyncio
async def test_finish_review_accepts_only_sent_for_review(tmp_path: Path) -> None:
    repository = await _clip_under_review(tmp_path)

    assert await repository.finish_review("clip-1", ClipStatus.PUBLISHED) is True
    assert await repository.get_status("clip-1") == ClipStatus.PUBLISHED
    # a second, different decision on a closed clip changes nothing
    assert await repository.finish_review("clip-1", ClipStatus.REJECTED) is False
    assert await repository.get_status("clip-1") == ClipStatus.PUBLISHED
    assert await repository.finish_review("missing", ClipStatus.PUBLISHED) is False


@pytest.mark.asyncio
async def test_finish_review_rejects_unsupported_target(tmp_path: Path) -> None:
    repository = await _clip_under_review(tmp_path)

    with pytest.raises(ValueError, match="unsupported review target"):
        await repository.finish_review("clip-1", ClipStatus.APPROVED)


@pytest.mark.asyncio
async def test_request_revision_moves_to_rendering_and_marks_version(
    tmp_path: Path,
) -> None:
    from shorteditor.core.statuses import RenderStatus
    from shorteditor.storage.repository import RenderOptions

    repository = await _clip_under_review(tmp_path)

    changed = await repository.request_revision(
        "clip-1",
        options=RenderOptions(subtitles_mode="lines"),
        comment="поправь",
    )

    assert changed is True
    assert await repository.get_status("clip-1") == ClipStatus.RENDERING
    latest = await repository.latest_render("clip-1")
    assert latest is not None
    assert latest.status is RenderStatus.REVISION
    assert latest.comment == "поправь"
    # only `revision -> rendering` is queued: the worker never owns `revision`
    async with aiosqlite.connect(repository.database_path) as db:
        cursor = await db.execute(
            "SELECT status FROM events WHERE clip_id = ? AND event_type = 'status_transition'",
            ("clip-1",),
        )
        statuses = [row[0] for row in await cursor.fetchall()]
    assert statuses[-2:] == [ClipStatus.REVISION.value, ClipStatus.RENDERING.value]


@pytest.mark.asyncio
async def test_request_revision_refuses_when_not_under_review(tmp_path: Path) -> None:
    from shorteditor.storage.repository import RenderOptions

    repository = await _clip_under_review(tmp_path)
    await repository.finish_review("clip-1", ClipStatus.PUBLISHED)

    assert (
        await repository.request_revision("clip-1", options=RenderOptions()) is False
    )
