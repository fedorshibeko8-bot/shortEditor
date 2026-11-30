from __future__ import annotations

import aiosqlite
import pytest
from aiogram.exceptions import AiogramError

from shorteditor.bot.expiry import EXPIRED_MARK, expire_candidates
from shorteditor.core.statuses import ClipStatus
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository


class FakeBot:
    def __init__(self, *, fail_for: set[int] | None = None) -> None:
        self.fail_for = fail_for or set()
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def edit_message_caption(self, **kwargs: object) -> None:
        self.calls.append(("caption", kwargs))
        if kwargs["message_id"] in self.fail_for:
            raise AiogramError("telegram unavailable")

    async def edit_message_reply_markup(self, **kwargs: object) -> None:
        self.calls.append(("markup", kwargs))
        if kwargs["message_id"] in self.fail_for:
            raise AiogramError("telegram unavailable")


async def _prepare_database(tmp_path, clip_id: str, *, caption: str | None) -> ClipRepository:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip(clip_id)
    if caption is None:
        await repository.transition(clip_id, ClipStatus.SENT_TO_ADMIN)
    else:
        await repository.mark_sent_to_admin(
            clip_id,
            chat_id=10,
            message_id=555,
            caption=caption,
        )
    async with aiosqlite.connect(database_path) as db:
        await db.execute(
            "UPDATE clips SET sent_to_admin_at = '2000-01-01T00:00:00.000Z' WHERE clip_id = ?",
            (clip_id,),
        )
        await db.commit()
    return repository


@pytest.mark.asyncio
async def test_expire_candidates_marks_card_and_removes_buttons(tmp_path) -> None:
    repository = await _prepare_database(tmp_path, "clip-1", caption="<b>Card</b>")
    bot = FakeBot()

    expired = await expire_candidates(repository, bot, 24)  # type: ignore[arg-type]

    assert expired == 1
    assert await repository.get_status("clip-1") == ClipStatus.REJECTED
    assert len(bot.calls) == 1
    kind, kwargs = bot.calls[0]
    assert kind == "caption"
    assert kwargs["chat_id"] == 10
    assert kwargs["message_id"] == 555
    assert kwargs["caption"] == f"<b>Card</b>\n\n{EXPIRED_MARK}"
    assert kwargs["parse_mode"] == "HTML"
    assert kwargs["reply_markup"].inline_keyboard == []


@pytest.mark.asyncio
async def test_expire_candidates_without_caption_only_removes_buttons(tmp_path) -> None:
    repository = await _prepare_database(tmp_path, "clip-1", caption="")
    bot = FakeBot()

    assert await expire_candidates(repository, bot, 24) == 1  # type: ignore[arg-type]

    kind, kwargs = bot.calls[0]
    assert kind == "markup"
    assert kwargs["reply_markup"].inline_keyboard == []


@pytest.mark.asyncio
async def test_expire_candidates_edit_failure_does_not_stop_other_cards(tmp_path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    for index in (1, 2):
        await repository.create_clip(f"clip-{index}")
        await repository.mark_sent_to_admin(
            f"clip-{index}",
            chat_id=10,
            message_id=index,
            caption=f"card {index}",
        )
    async with aiosqlite.connect(database_path) as db:
        await db.execute("UPDATE clips SET sent_to_admin_at = '2000-01-01T00:00:00.000Z'")
        await db.commit()
    bot = FakeBot(fail_for={1})

    expired = await expire_candidates(repository, bot, 24)  # type: ignore[arg-type]

    assert expired == 2
    assert [kind for kind, _ in bot.calls] == ["caption", "caption"]
    assert await repository.get_status("clip-1") == ClipStatus.REJECTED
    assert await repository.get_status("clip-2") == ClipStatus.REJECTED


@pytest.mark.asyncio
async def test_expire_candidates_skips_cards_without_message_reference(tmp_path) -> None:
    repository = await _prepare_database(tmp_path, "clip-1", caption=None)
    bot = FakeBot()

    assert await expire_candidates(repository, bot, 24) == 1  # type: ignore[arg-type]
    assert bot.calls == []
    assert await repository.get_status("clip-1") == ClipStatus.REJECTED


@pytest.mark.asyncio
async def test_expire_candidates_returns_zero_when_nothing_is_stale(tmp_path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("clip-1")
    await repository.mark_sent_to_admin("clip-1", chat_id=10, message_id=1, caption="card")
    bot = FakeBot()

    assert await expire_candidates(repository, bot, 24) == 0  # type: ignore[arg-type]
    assert bot.calls == []
    assert await repository.get_status("clip-1") == ClipStatus.SENT_TO_ADMIN
