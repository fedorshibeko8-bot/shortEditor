from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import pytest

from shorteditor.bot import review
from shorteditor.bot.cards import CandidateCard, NoFreeAdmins, send_candidate_to_admins
from shorteditor.bot.expiry import expire_admin_claims
from shorteditor.core.statuses import ClipStatus
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClaimStatus, ClipRepository


def _card(clip_id: str) -> CandidateCard:
    return CandidateCard(
        clip_id=clip_id,
        title=f"Title {clip_id}",
        channel_name="Streamer",
        category_name="Game",
        duration_sec=30.0,
        views=100,
        clip_url=f"https://clips.twitch.tv/{clip_id}",
        thumbnail_url="https://example.test/thumbnail.jpg",
    )


async def _repository(tmp_path: Path) -> ClipRepository:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    return ClipRepository(database_path)


async def _awaiting_card(repository: ClipRepository, clip_id: str) -> None:
    await repository.create_clip(clip_id, title=f"Title {clip_id}")
    assert await repository.transition(clip_id, ClipStatus.SENT_TO_ADMIN)


class FakeBot:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str]] = []
        self.captions: list[dict[str, object]] = []
        self.markups: list[dict[str, object]] = []

    async def send_message(self, chat_id: int, text: str) -> SimpleNamespace:
        self.messages.append((chat_id, text))
        return SimpleNamespace(message_id=1)

    async def edit_message_caption(self, **kwargs: object) -> None:
        self.captions.append(kwargs)

    async def edit_message_reply_markup(self, **kwargs: object) -> None:
        self.markups.append(kwargs)

    async def send_photo(self, **kwargs: object) -> SimpleNamespace:
        self.markups.append(kwargs)
        return SimpleNamespace(message_id=777)


@pytest.mark.asyncio
async def test_first_claim_wins_and_second_admin_is_told_who_owns_it(
    tmp_path: Path,
) -> None:
    repository = await _repository(tmp_path)
    await _awaiting_card(repository, "clip-1")

    first = await repository.claim_clip("clip-1", 111, "Анна", ttl_minutes=10)
    second = await repository.claim_clip("clip-1", 222, "Борис", ttl_minutes=10)

    assert first.status is ClaimStatus.TAKEN
    assert second.status is ClaimStatus.ALREADY_TAKEN
    assert second.owner_name == "Анна"
    clip = await repository.get_clip("clip-1")
    assert clip is not None
    assert clip.owner_id == 111
    assert clip.claim_deadline is not None


@pytest.mark.asyncio
async def test_admin_cannot_hold_two_active_cards(tmp_path: Path) -> None:
    repository = await _repository(tmp_path)
    await _awaiting_card(repository, "clip-1")
    await _awaiting_card(repository, "clip-2")

    assert (
        await repository.claim_clip("clip-1", 111, "Анна", ttl_minutes=10)
    ).status is ClaimStatus.TAKEN
    busy = await repository.claim_clip("clip-2", 111, "Анна", ttl_minutes=10)

    assert busy.status is ClaimStatus.BUSY
    assert busy.title == "Title clip-1"
    assert await repository.get_status("clip-2") == ClipStatus.SENT_TO_ADMIN


@pytest.mark.asyncio
async def test_foreign_admin_cannot_decide_a_claimed_clip(tmp_path: Path) -> None:
    repository = await _repository(tmp_path)
    await _awaiting_card(repository, "clip-1")
    await repository.claim_clip("clip-1", 111, "Анна", ttl_minutes=10)

    foreign = await repository.decide_clip(
        "clip-1",
        ClipStatus.APPROVED,
        actor_id=222,
        actor_name="Борис",
    )
    assert foreign.outcome == "not_owner"
    assert foreign.owner_name == "Анна"
    assert await repository.get_status("clip-1") == ClipStatus.SENT_TO_ADMIN

    owner = await repository.decide_clip(
        "clip-1",
        ClipStatus.APPROVED,
        actor_id=111,
        actor_name="Анна",
    )
    assert owner.outcome == "applied"
    assert await repository.get_status("clip-1") == ClipStatus.APPROVED
    clip = await repository.get_clip("clip-1")
    assert clip is not None
    assert clip.claim_deadline is None


@pytest.mark.asyncio
async def test_expired_claim_returns_to_the_queue_and_can_be_reclaimed(
    tmp_path: Path,
) -> None:
    repository = await _repository(tmp_path)
    await _awaiting_card(repository, "clip-1")
    await repository.claim_clip("clip-1", 111, "Анна", ttl_minutes=10)

    async with aiosqlite.connect(repository.database_path) as db:
        await db.execute(
            "UPDATE clips SET claim_deadline = '2000-01-01T00:00:00.000Z' "
            "WHERE clip_id = 'clip-1'"
        )
        await db.commit()

    released = await repository.expire_admin_claims()

    assert [item.clip_id for item in released] == ["clip-1"]
    clip = await repository.get_clip("clip-1")
    assert clip is not None
    assert clip.owner_id is None
    assert clip.claim_deadline is None
    assert await repository.get_status("clip-1") == ClipStatus.SENT_TO_ADMIN

    second = await repository.claim_clip("clip-1", 222, "Борис", ttl_minutes=10)
    assert second.status is ClaimStatus.TAKEN
    assert second.owner_name == "Борис"


@pytest.mark.asyncio
async def test_expired_claim_does_not_block_a_new_one(tmp_path: Path) -> None:
    repository = await _repository(tmp_path)
    await _awaiting_card(repository, "clip-1")
    await _awaiting_card(repository, "clip-2")
    await repository.claim_clip("clip-1", 111, "Анна", ttl_minutes=10)
    async with aiosqlite.connect(repository.database_path) as db:
        await db.execute(
            "UPDATE clips SET claim_deadline = '2000-01-01T00:00:00.000Z' "
            "WHERE clip_id = 'clip-1'"
        )
        await db.commit()

    second = await repository.claim_clip("clip-2", 111, "Анна", ttl_minutes=10)

    assert second.status is ClaimStatus.TAKEN
    first = await repository.get_clip("clip-1")
    assert first is not None
    assert first.owner_id is None


@pytest.mark.asyncio
async def test_claim_expiry_updates_every_card_and_notifies_all_admins(
    tmp_path: Path,
) -> None:
    repository = await _repository(tmp_path)
    await _awaiting_card(repository, "clip-1")
    await repository.record_cards(
        "clip-1",
        "candidate",
        [(111, 11, "caption"), (222, 22, "caption")],
    )
    await repository.claim_clip("clip-1", 111, "Анна", ttl_minutes=10)
    async with aiosqlite.connect(repository.database_path) as db:
        await db.execute(
            "UPDATE clips SET claim_deadline = '2000-01-01T00:00:00.000Z' "
            "WHERE clip_id = 'clip-1'"
        )
        await db.commit()
    bot = FakeBot()

    released = await expire_admin_claims(repository, bot, [111, 222])  # type: ignore[arg-type]

    assert released == 1
    assert {call["chat_id"] for call in bot.captions} == {111, 222}
    assert all(call["reply_markup"] is not None for call in bot.captions)
    assert [chat_id for chat_id, _ in bot.messages] == [111, 222]


@pytest.mark.asyncio
async def test_busy_admin_does_not_receive_new_cards(tmp_path: Path) -> None:
    repository = await _repository(tmp_path)
    await _awaiting_card(repository, "clip-1")
    await repository.claim_clip("clip-1", 111, "Анна", ttl_minutes=10)
    await repository.create_clip("clip-2", title="Title clip-2")
    bot = FakeBot()

    await send_candidate_to_admins(bot, [111, 222], _card("clip-2"), repository)  # type: ignore[arg-type]

    assert [call["chat_id"] for call in bot.markups] == [222]
    assert await repository.get_status("clip-2") == ClipStatus.SENT_TO_ADMIN


@pytest.mark.asyncio
async def test_no_free_admins_keeps_the_candidate_in_the_queue(tmp_path: Path) -> None:
    repository = await _repository(tmp_path)
    await _awaiting_card(repository, "clip-1")
    await repository.claim_clip("clip-1", 111, "Анна", ttl_minutes=10)
    await repository.create_clip("clip-2", title="Title clip-2")
    bot = FakeBot()

    with pytest.raises(NoFreeAdmins):
        await send_candidate_to_admins(bot, [111], _card("clip-2"), repository)  # type: ignore[arg-type]

    assert bot.markups == []
    assert await repository.get_status("clip-2") == ClipStatus.NEW


@pytest.mark.asyncio
async def test_review_actions_are_owner_only(tmp_path: Path) -> None:
    repository = await _repository(tmp_path)
    await _awaiting_card(repository, "clip-1")
    await repository.claim_clip("clip-1", 111, "Анна", ttl_minutes=10)
    await repository.decide_clip(
        "clip-1",
        ClipStatus.APPROVED,
        actor_id=111,
        actor_name="Анна",
    )
    for target in (
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
        ClipStatus.RENDERING,
        ClipStatus.SENT_FOR_REVIEW,
    ):
        assert await repository.transition("clip-1", target)

    assert (
        await review.publish_clip(repository, "clip-1", actor_id=222)
        is review.ReviewOutcome.NOT_OWNER
    )
    assert await repository.get_status("clip-1") == ClipStatus.SENT_FOR_REVIEW

    assert (
        await review.request_revision(repository, "clip-1", actor_id=222)
        is review.ReviewOutcome.NOT_OWNER
    )
    assert (
        await review.request_revision(repository, "clip-1", actor_id=111)
        is review.ReviewOutcome.APPLIED
    )
