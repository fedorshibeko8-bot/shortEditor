from __future__ import annotations

from types import SimpleNamespace

import aiosqlite
import pytest

from shorteditor.bot.cards import (
    CandidateAlreadySent,
    CandidateCard,
    Decision,
    build_keyboard,
    format_card,
    parse_callback,
    send_candidate,
)
from shorteditor.bot.handlers import DecisionOutcome, apply_decision
from shorteditor.core.statuses import ClipStatus
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository


def _card(**overrides: object) -> CandidateCard:
    values: dict[str, object] = {
        "clip_id": "clip-1",
        "title": "Title",
        "channel_name": "Streamer",
        "category_name": "Game",
        "duration_sec": 32.5,
        "views": 1200,
        "clip_url": "https://clips.twitch.tv/clip-1",
        "thumbnail_url": "https://example.test/thumbnail.jpg",
    }
    values.update(overrides)
    return CandidateCard(**values)  # type: ignore[arg-type]


def test_format_card_escapes_all_user_text_and_includes_safe_link() -> None:
    caption = format_card(
        _card(
            title="<script>alert('x')</script>",
            channel_name="A & B",
            category_name='"Game"',
        )
    )

    assert "&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt;" in caption
    assert "A &amp; B" in caption
    assert "&quot;Game&quot;" in caption
    assert '<a href="https://clips.twitch.tv/clip-1">Ссылка на клип</a>' in caption


def test_format_card_omits_unsafe_link_and_formats_duration_and_views() -> None:
    caption = format_card(
        _card(
            clip_url="javascript:alert(1)",
            duration_sec=75.9,
            views=1234567,
        )
    )

    assert "Длительность: 60 сек" in caption
    assert "Просмотры: 1 234 567" in caption
    assert "javascript:" not in caption
    assert "Ссылка на клип" not in caption


def test_format_card_accepts_only_http_and_https_links() -> None:
    assert "http://example.test/clip" in format_card(
        _card(clip_url="http://example.test/clip")
    )
    assert "https://example.test/clip" in format_card(
        _card(clip_url="https://example.test/clip")
    )
    for url in (
        "file:///clip",
        "https://",
        "https://example.test/\nunsafe",
        "https://[malformed",
    ):
        assert "<a href=" not in format_card(_card(clip_url=url))


def test_build_keyboard_has_exact_callback_data() -> None:
    keyboard = build_keyboard("clip-1")

    assert [
        button.callback_data for button in keyboard.inline_keyboard[0]
    ] == ["clip:approve:clip-1", "clip:reject:clip-1"]
    assert [button.text for button in keyboard.inline_keyboard[0]] == [
        "✅ Одобрить",
        "❌ Отклонить",
    ]


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ("clip:approve:id-1", (Decision.APPROVE, "id-1")),
        ("clip:reject:id_2", (Decision.REJECT, "id_2")),
    ],
)
def test_parse_callback_accepts_known_actions(data, expected) -> None:
    assert parse_callback(data) == expected


@pytest.mark.parametrize(
    "data",
    (
        "",
        "approve:id",
        "clip:approve:",
        "clip:delete:id",
        "clip:APPROVE:id",
        "clip:approve:id:extra",
        "clip::id",
    ),
)
def test_parse_callback_rejects_malformed_data(data: str) -> None:
    assert parse_callback(data) is None


class FakeBot:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[dict[str, object]] = []

    async def send_photo(self, **kwargs: object) -> SimpleNamespace:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(message_id=4321)


@pytest.mark.asyncio
async def test_send_candidate_sends_card_then_marks_sent(tmp_path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("clip-1")
    bot = FakeBot()

    message_id = await send_candidate(bot, 77, _card(), repository)  # type: ignore[arg-type]

    assert message_id == 4321
    assert len(bot.calls) == 1
    assert bot.calls[0]["chat_id"] == 77
    assert bot.calls[0]["photo"] == "https://example.test/thumbnail.jpg"
    assert "Title" in bot.calls[0]["caption"]
    assert bot.calls[0]["parse_mode"] == "HTML"
    keyboard = bot.calls[0]["reply_markup"]
    assert [
        button.callback_data for button in keyboard.inline_keyboard[0]
    ] == ["clip:approve:clip-1", "clip:reject:clip-1"]
    assert await repository.get_status("clip-1") == ClipStatus.SENT_TO_ADMIN
    async with aiosqlite.connect(database_path) as db:
        cursor = await db.execute(
            "SELECT card_chat_id, card_message_id, card_caption FROM clips WHERE clip_id = 'clip-1'"
        )
        card_row = await cursor.fetchone()
    assert card_row == (77, 4321, bot.calls[0]["caption"])


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_status", [ClipStatus.SENT_TO_ADMIN, ClipStatus.APPROVED])
async def test_send_candidate_refuses_duplicate_or_approved_candidate(
    tmp_path,
    initial_status: ClipStatus,
) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("clip-1")
    if initial_status == ClipStatus.SENT_TO_ADMIN:
        await repository.transition("clip-1", ClipStatus.SENT_TO_ADMIN)
    else:
        await repository.transition("clip-1", ClipStatus.SENT_TO_ADMIN)
        await repository.transition("clip-1", ClipStatus.APPROVED)
    bot = FakeBot()

    with pytest.raises(CandidateAlreadySent):
        await send_candidate(bot, 77, _card(), repository)  # type: ignore[arg-type]

    assert bot.calls == []
    assert await repository.get_status("clip-1") == initial_status


@pytest.mark.asyncio
async def test_send_error_leaves_status_new(tmp_path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("clip-1")
    bot = FakeBot(error=RuntimeError("telegram unavailable"))

    with pytest.raises(RuntimeError, match="telegram unavailable"):
        await send_candidate(bot, 77, _card(), repository)  # type: ignore[arg-type]

    assert await repository.get_status("clip-1") == ClipStatus.NEW


@pytest.mark.asyncio
async def test_moderation_decisions_are_idempotent_and_never_start_download(
    tmp_path,
) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("approve-me")
    await repository.create_clip("reject-me")
    await repository.transition("approve-me", ClipStatus.SENT_TO_ADMIN)
    await repository.transition("reject-me", ClipStatus.SENT_TO_ADMIN)

    assert (
        await apply_decision(repository, "approve-me", Decision.APPROVE)
        is DecisionOutcome.APPLIED
    )
    assert await repository.get_status("approve-me") == ClipStatus.APPROVED
    assert (
        await apply_decision(repository, "approve-me", Decision.APPROVE)
        is DecisionOutcome.ALREADY_PROCESSED
    )
    assert (
        await apply_decision(repository, "approve-me", Decision.REJECT)
        is DecisionOutcome.INVALID_TRANSITION
    )
    assert (
        await apply_decision(repository, "reject-me", Decision.REJECT)
        is DecisionOutcome.APPLIED
    )
    assert await repository.get_status("reject-me") == ClipStatus.REJECTED
    assert (
        await apply_decision(repository, "missing", Decision.APPROVE)
        is DecisionOutcome.NOT_FOUND
    )

    assert await repository.get_status("approve-me") == ClipStatus.APPROVED
    assert await repository.get_status("reject-me") == ClipStatus.REJECTED
    async with aiosqlite.connect(database_path) as db:
        cursor = await db.execute(
            "SELECT status FROM clips WHERE status = ?",
            (ClipStatus.DOWNLOADING.value,),
        )
        assert await cursor.fetchall() == []
