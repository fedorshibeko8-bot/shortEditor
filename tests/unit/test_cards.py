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
    send_candidate_to_admins,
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
    assert (
        '<a href="https://clips.twitch.tv/clip-1">https://clips.twitch.tv/clip-1</a>'
        in caption
    )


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
    assert "Клип:" not in caption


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


def test_format_card_shows_warning_line() -> None:
    caption = format_card(_card(warning="возможен 18+ контент, проверь превью"))

    assert "⚠️ возможен 18+ контент, проверь превью" in caption


def test_format_card_omits_warning_by_default() -> None:
    assert "⚠️" not in format_card(_card())


def test_build_keyboard_has_exact_callback_data() -> None:
    keyboard = build_keyboard("clip-1")

    assert [
        button.callback_data for button in keyboard.inline_keyboard[0]
    ] == ["clip:approve:clip-1", "clip:reject:clip-1"]
    assert [button.text for button in keyboard.inline_keyboard[0]] == [
        "✅ Одобрить",
        "❌ Отклонить",
    ]
    assert len(keyboard.inline_keyboard) == 1


def test_build_keyboard_adds_twitch_link_button() -> None:
    keyboard = build_keyboard("clip-1", clip_url="https://clips.twitch.tv/clip-1")

    link_row = keyboard.inline_keyboard[1]
    assert [button.text for button in link_row] == ["🎬 Открыть на Twitch"]
    assert link_row[0].url == "https://clips.twitch.tv/clip-1"
    assert link_row[0].callback_data is None


def test_build_keyboard_skips_unsafe_link() -> None:
    keyboard = build_keyboard("clip-1", clip_url="javascript:alert(1)")

    assert len(keyboard.inline_keyboard) == 1


def test_build_keyboard_uses_compact_callbacks_for_long_clip_ids() -> None:
    clip_id = "x" * 54
    keyboard = build_keyboard(clip_id)

    datas = [button.callback_data for button in keyboard.inline_keyboard[0]]
    assert datas == [f"a:{clip_id}", f"r:{clip_id}"]
    assert all(len(data.encode("utf-8")) <= 64 for data in datas if data)


def test_build_keyboard_omits_actions_when_even_compact_form_is_too_long() -> None:
    keyboard = build_keyboard("x" * 63, clip_url="https://clips.twitch.tv/x")

    assert len(keyboard.inline_keyboard) == 1
    assert keyboard.inline_keyboard[0][0].url == "https://clips.twitch.tv/x"
    assert keyboard.inline_keyboard[0][0].callback_data is None


def test_compact_callback_roundtrip_for_long_clip_id() -> None:
    clip_id = "SucculentAdventurousRhinocerosGivePLZ-eCCjHd6niPAxcPw1"
    keyboard = build_keyboard(clip_id)

    datas = [button.callback_data for button in keyboard.inline_keyboard[0]]
    assert datas == [f"a:{clip_id}", f"r:{clip_id}"]
    assert parse_callback(datas[0]) == (Decision.APPROVE, clip_id)
    assert parse_callback(datas[1]) == (Decision.REJECT, clip_id)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ("clip:approve:id-1", (Decision.APPROVE, "id-1")),
        ("clip:reject:id_2", (Decision.REJECT, "id_2")),
        ("a:id-1", (Decision.APPROVE, "id-1")),
        ("r:id_2", (Decision.REJECT, "id_2")),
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
        "a:",
        "r:",
        "x:id",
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
    assert keyboard.inline_keyboard[1][0].url == "https://clips.twitch.tv/clip-1"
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


class FakeMultiAdminBot:
    """Sends successfully only to admins listed in `reachable`."""

    def __init__(self, reachable: set[int], *, next_message_id: int = 900) -> None:
        self.reachable = reachable
        self.next_message_id = next_message_id
        self.calls: list[int] = []

    async def send_photo(self, **kwargs: object) -> SimpleNamespace:
        chat_id = int(kwargs["chat_id"])  # type: ignore[arg-type]
        self.calls.append(chat_id)
        if chat_id not in self.reachable:
            raise RuntimeError("Telegram server says - Bad Request: chat not found")
        self.next_message_id += 1
        return SimpleNamespace(message_id=self.next_message_id)


@pytest.mark.asyncio
async def test_send_candidate_to_admins_records_chat_that_received_the_card(
    tmp_path,
) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("clip-1")
    # Первый админ недоступен — ссылка на карточку должна указывать на второго.
    bot = FakeMultiAdminBot(reachable={222}, next_message_id=900)

    await send_candidate_to_admins(bot, [111, 222], _card(), repository)  # type: ignore[arg-type]

    async with aiosqlite.connect(database_path) as db:
        cursor = await db.execute(
            "SELECT card_chat_id, card_message_id FROM clips WHERE clip_id = 'clip-1'"
        )
        assert await cursor.fetchone() == (222, 901)
    assert bot.calls == [111, 222]


@pytest.mark.asyncio
async def test_send_candidate_to_admins_logs_each_unreachable_admin(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("WARNING")
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("clip-1")
    bot = FakeMultiAdminBot(reachable={222})

    await send_candidate_to_admins(bot, [111, 333, 222], _card(), repository)  # type: ignore[arg-type]

    failed = [
        record for record in caplog.records if record.event == "candidate_card_delivery_failed"
    ]
    assert [record.chat_id for record in failed] == [111, 333]
    assert await repository.get_status("clip-1") == ClipStatus.SENT_TO_ADMIN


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


def test_review_keyboard_offers_publish_revise_reject() -> None:
    from shorteditor.bot.cards import build_review_keyboard

    markup = build_review_keyboard("clip-1")

    datas = [button.callback_data for row in markup.inline_keyboard for button in row]
    assert datas == [
        "review:publish:clip-1",
        "review:revise:clip-1",
        "review:reject:clip-1",
    ]


def test_review_callback_roundtrip_and_garbage() -> None:
    from shorteditor.bot.cards import ReviewAction, parse_review_callback

    assert parse_review_callback("review:apply:clip-1") == (
        ReviewAction.APPLY,
        "clip-1",
    )
    assert parse_review_callback("review:karaoke:abc") == (
        ReviewAction.TOGGLE_KARAOKE,
        "abc",
    )
    assert parse_review_callback("clip:approve:x") is None
    assert parse_review_callback("review:nope:x") is None
    assert parse_review_callback("review:publish:") is None
    assert parse_review_callback("review:publish:a:b") is None


def test_review_callback_rejects_clip_id_too_long_for_telegram() -> None:
    from shorteditor.bot.cards import build_review_keyboard

    with pytest.raises(ValueError, match="too long"):
        build_review_keyboard("x" * 60)


def test_revision_keyboard_reflects_current_state() -> None:
    from shorteditor.bot.cards import build_revision_keyboard

    markup = build_revision_keyboard(
        "clip-1", mode="lines", has_hook=True, has_text_override=True
    )

    labels = [button.text for row in markup.inline_keyboard for button in row]
    assert any("Karaoke: выкл" in label for label in labels)
    assert any("изменён" in label for label in labels)
    assert any("Заменить хук" in label for label in labels)
    assert any("Перерендерить" in label for label in labels)

    plain = build_revision_keyboard(
        "clip-1", mode="karaoke", has_hook=False, has_text_override=False
    )
    plain_labels = [button.text for row in plain.inline_keyboard for button in row]
    assert any("Karaoke: вкл" in label for label in plain_labels)
    assert any("Изменить текст" in label for label in plain_labels)
    assert any("Задать хук" in label for label in plain_labels)


def test_format_review_caption_escapes_html_and_reports_metadata() -> None:
    from shorteditor.bot.cards import format_review_caption

    caption = format_review_caption(
        title="<b>клип</b>",
        channel_name="streamer",
        version=2,
        mode="karaoke",
        hook_text="ХУК",
        size_bytes=2 * 1024 * 1024,
        comment="ок",
    )

    assert "&lt;b&gt;клип&lt;/b&gt;" in caption
    assert "Версия: 2" in caption
    assert "ХУК" in caption
    assert "2.0 МБ" in caption
    assert "Комментарий: ок" in caption
