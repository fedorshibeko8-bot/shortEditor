from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Self

import pytest

from shorteditor.core.config import LanguageDetectionConfig, ParserConfig
from shorteditor.core.statuses import ClipStatus
from shorteditor.parser.language import LanguageGuess
from shorteditor.parser.poller import ClipPoller
from shorteditor.parser.twitch import TwitchClip, TwitchGame, TwitchUser
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository


def make_clip(
    clip_id: str,
    *,
    game_id: str = "dota 2",
    broadcaster_id: str = "streamer",
    title: str | None = None,
) -> TwitchClip:
    return TwitchClip(
        id=clip_id,
        url=f"https://www.twitch.tv/{broadcaster_id}/clip/{clip_id}",
        embed_url=f"https://clips.twitch.tv/embed?clip={clip_id}",
        title=title or f"Clip {clip_id}",
        broadcaster_id=broadcaster_id,
        broadcaster_name=broadcaster_id,
        creator_name="clipper",
        game_id=game_id,
        view_count=500,
        created_at=datetime.now(UTC),
        duration=20,
        thumbnail_url="https://static-cdn.jtvnw.net/thumb.jpg",
        language="ru",
        game_name="Dota 2",
        broadcaster_login=broadcaster_id,
        creator_login="clipper",
    )


class FakeClient:
    def __init__(self, clips: list[TwitchClip], *, fail: bool = False) -> None:
        self.clips = clips
        self.fail = fail
        self.calls: list[dict[str, object]] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def get_games(self, names: list[str]) -> dict[str, TwitchGame]:
        return {name.casefold(): TwitchGame("dota-2", name) for name in names}

    async def get_users(self, logins: list[str]) -> dict[str, TwitchUser]:
        return {login.casefold(): TwitchUser(login, login, login) for login in logins}

    async def iter_clips(self, **kwargs: object):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("twitch is down")
        for clip in self.clips:
            yield clip


class FakeBot:
    def __init__(self) -> None:
        self.photos: list[str] = []
        self.chats: list[int] = []
        self._message_id = 0

    async def send_photo(self, chat_id: int, photo: str, caption: str, **kwargs: object):
        self.photos.append(photo)
        self.chats.append(chat_id)
        self._message_id += 1
        return SimpleNamespace(message_id=self._message_id)


@pytest.mark.asyncio
async def test_poller_sends_candidates_and_skips_known_on_next_tick(tmp_path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    bot = FakeBot()
    client = FakeClient([make_clip("one"), make_clip("two")])
    config = ParserConfig(
        source="html",
        categories=["Dota 2"],
        min_views=0,
    )
    poller = ClipPoller(
        repository,
        lambda _: client,
        lambda: config,
        bot,  # type: ignore[arg-type]
        123,
    )

    await poller()
    await poller()

    assert len(bot.photos) == 2
    assert await repository.get_status("one") is not None
    assert await repository.get_status("two") is not None
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_poller_respects_max_candidates_per_poll(tmp_path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    bot = FakeBot()
    client = FakeClient([make_clip(f"clip-{index}") for index in range(5)])
    config = ParserConfig(
        source="html",
        categories=["Dota 2"],
        min_views=0,
        max_candidates_per_poll=2,
    )
    poller = ClipPoller(
        repository,
        lambda _: client,
        lambda: config,
        bot,  # type: ignore[arg-type]
        123,
    )

    await poller()

    assert len(bot.photos) == 2


@pytest.mark.asyncio
async def test_poller_survives_client_failure(tmp_path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    bot = FakeBot()
    config = ParserConfig(source="html", categories=["Dota 2"], min_views=0)
    poller = ClipPoller(
        repository,
        lambda _: FakeClient([], fail=True),
        lambda: config,
        bot,  # type: ignore[arg-type]
        123,
    )

    await poller()

    assert bot.photos == []


@pytest.mark.asyncio
async def test_poller_resolves_helix_names_when_source_is_helix(tmp_path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    bot = FakeBot()
    client = FakeClient([make_clip("helix-clip", game_id="dota-2")])
    config = ParserConfig(source="helix", categories=["Dota 2"], min_views=0)
    poller = ClipPoller(
        repository,
        lambda _: client,
        lambda: config,
        bot,  # type: ignore[arg-type]
        123,
    )

    await poller()

    assert len(bot.photos) == 1
    assert client.calls[0]["game_id"] == "dota-2"


class FakeLanguageDetector:
    def __init__(self, guesses: dict[str, LanguageGuess | None]) -> None:
        self.config = LanguageDetectionConfig()
        self.guesses = guesses
        self.checked: list[str] = []

    async def detect(self, clip: TwitchClip) -> LanguageGuess | None:
        self.checked.append(clip.id)
        return self.guesses[clip.id]


class RaisingLanguageDetector:
    config = LanguageDetectionConfig()

    async def detect(self, clip: TwitchClip) -> LanguageGuess | None:
        raise RuntimeError("language detector exploded")


@pytest.mark.asyncio
async def test_poller_rejects_clips_with_non_russian_audio_before_sending(tmp_path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    bot = FakeBot()
    detector = FakeLanguageDetector(
        {
            "ru-clip": LanguageGuess("ru", 0.91),
            "en-clip": LanguageGuess("en", 0.95),
            "unknown-clip": None,
        }
    )
    client = FakeClient(
        [
            make_clip("ru-clip", title="Русский клип"),
            make_clip("en-clip", title="Ещё один клип"),
            make_clip("unknown-clip", title="Клип без речи"),
        ]
    )
    config = ParserConfig(source="html", categories=["Dota 2"], languages=["ru"], min_views=0)
    poller = ClipPoller(
        repository,
        lambda _: client,
        lambda: config,
        bot,  # type: ignore[arg-type]
        123,
        language_detector=detector,
    )

    await poller()

    assert detector.checked == ["ru-clip", "en-clip", "unknown-clip"]
    assert len(bot.photos) == 2
    assert await repository.get_status("ru-clip") is not None
    assert await repository.get_status("unknown-clip") is not None
    assert await repository.get_status("en-clip") is ClipStatus.REJECTED


@pytest.mark.asyncio
async def test_poller_remembers_language_rejects_between_ticks(tmp_path) -> None:
    """Иноязычный клип не перекачивается и не проверяется заново каждый тик."""
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    bot = FakeBot()
    detector = FakeLanguageDetector({"en-clip": LanguageGuess("en", 0.95)})
    client = FakeClient([make_clip("en-clip")])
    config = ParserConfig(
        source="html", categories=["Dota 2"], languages=["ru"], min_views=0
    )
    poller = ClipPoller(
        repository,
        lambda _: client,
        lambda: config,
        bot,  # type: ignore[arg-type]
        123,
        language_detector=detector,
    )

    await poller()
    await poller()

    assert detector.checked == ["en-clip"]
    assert bot.photos == []
    assert await repository.get_status("en-clip") is ClipStatus.REJECTED


@pytest.mark.asyncio
async def test_poller_retries_a_new_clip_whose_card_was_not_delivered(tmp_path) -> None:
    """Клип, оставшийся в `new` после сбоя доставки, отправляется повторно."""
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("retry-me")
    bot = FakeBot()
    client = FakeClient([make_clip("retry-me")])
    config = ParserConfig(source="html", categories=["Dota 2"], min_views=0)
    poller = ClipPoller(
        repository,
        lambda _: client,
        lambda: config,
        bot,  # type: ignore[arg-type]
        123,
    )

    await poller()

    assert len(bot.photos) == 1
    assert await repository.get_status("retry-me") is ClipStatus.SENT_TO_ADMIN


@pytest.mark.asyncio
async def test_poller_logs_delivered_cards(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    bot = FakeBot()
    client = FakeClient([make_clip("one")])
    config = ParserConfig(source="html", categories=["Dota 2"], min_views=0)
    poller = ClipPoller(
        repository,
        lambda _: client,
        lambda: config,
        bot,  # type: ignore[arg-type]
        123,
    )

    await poller()

    record = next(
        item for item in caplog.records if item.event == "parser_poll_succeeded"
    )
    assert record.sent == 1
    assert record.failed == 0
    assert record.skipped == 0


@pytest.mark.asyncio
async def test_poller_survives_language_detector_failure(tmp_path) -> None:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    bot = FakeBot()
    client = FakeClient([make_clip("ru-clip", title="Русский клип")])
    config = ParserConfig(source="html", categories=["Dota 2"], languages=["ru"], min_views=0)
    poller = ClipPoller(
        repository,
        lambda _: client,
        lambda: config,
        bot,  # type: ignore[arg-type]
        123,
        language_detector=RaisingLanguageDetector(),
    )

    await poller()

    assert len(bot.photos) == 1
    assert await repository.get_status("ru-clip") is not None


@pytest.mark.asyncio
async def test_poller_skips_admins_without_a_chat(tmp_path) -> None:
    """Карточка не отправляется в чат, который Telegram уже отверг."""
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    bot = FakeBot()
    client = FakeClient([make_clip("one")])
    config = ParserConfig(source="html", categories=["Dota 2"], min_views=0)
    poller = ClipPoller(
        repository,
        lambda _: client,
        lambda: config,
        bot,  # type: ignore[arg-type]
        [111, 222],
        skip_ids={222},
    )

    await poller()

    assert bot.chats == [111]
