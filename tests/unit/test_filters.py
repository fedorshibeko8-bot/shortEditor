from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from shorteditor.core.config import ParserConfig
from shorteditor.parser.filters import (
    FilterConfigError,
    FilterSettings,
    build_settings,
    evaluate_clip,
    filter_clips,
    select_candidates,
)
from shorteditor.parser.twitch import TwitchClip, TwitchGame, TwitchUser

NOW = datetime(2026, 11, 28, 12, tzinfo=UTC)
DEFAULT_SETTINGS = build_settings(ParserConfig(min_views=0), games={}, users={})


def make_clip(
    *,
    clip_id: str = "clip-1",
    title: str = "A clip",
    broadcaster_id: str = "channel-1",
    game_id: str = "game-1",
    view_count: int = 100,
    created_at: datetime | None = None,
    duration: float = 30,
) -> TwitchClip:
    return TwitchClip(
        id=clip_id,
        url="https://clips.twitch.tv/clip",
        embed_url="https://clips.twitch.tv/embed",
        title=title,
        broadcaster_id=broadcaster_id,
        broadcaster_name="Channel",
        creator_name="Creator",
        game_id=game_id,
        view_count=view_count,
        created_at=created_at or NOW,
        duration=duration,
        thumbnail_url="https://example.test/thumbnail.jpg",
        language="en",
    )


def settings(**overrides: object) -> FilterSettings:
    return replace(DEFAULT_SETTINGS, **overrides)


@pytest.mark.parametrize("duration", [5, 60])
def test_duration_bounds_are_inclusive(duration: float) -> None:
    assert evaluate_clip(make_clip(duration=duration), DEFAULT_SETTINGS, now=NOW) == ()


def test_duration_above_sixty_seconds_is_rejected() -> None:
    assert evaluate_clip(make_clip(duration=60.1), DEFAULT_SETTINGS, now=NOW) == ("duration",)


@pytest.mark.parametrize(("views", "expected"), [(10, ()), (20, ()), (9, ("views",)), (21, ("views",))])
def test_view_bounds_are_inclusive(views: int, expected: tuple[str, ...]) -> None:
    configured = settings(min_views=10, max_views=20)

    assert evaluate_clip(make_clip(view_count=views), configured, now=NOW) == expected


def test_freshness_boundary_is_inclusive_and_naive_time_is_utc() -> None:
    boundary = NOW - timedelta(hours=24)
    configured = settings(lookback=timedelta(hours=24))

    assert evaluate_clip(make_clip(created_at=boundary), configured, now=NOW) == ()
    assert evaluate_clip(
        make_clip(created_at=boundary.replace(tzinfo=None)), configured, now=NOW
    ) == ()
    assert evaluate_clip(
        make_clip(created_at=boundary - timedelta(microseconds=1)), configured, now=NOW
    ) == ("too_old",)


def test_whitelist_and_blacklist_with_blacklist_taking_precedence() -> None:
    users = {
        "allowed": TwitchUser("allow-id", "allowed", "Allowed"),
        "banned": TwitchUser("deny-id", "banned", "Banned"),
    }
    configured = build_settings(
        ParserConfig(channels_whitelist=["allowed", "banned"], channels_blacklist=["banned"]),
        games={},
        users=users,
    )

    assert evaluate_clip(make_clip(broadcaster_id="allow-id"), configured, now=NOW) == ()
    assert evaluate_clip(make_clip(broadcaster_id="deny-id"), configured, now=NOW) == (
        "blacklist",
    )
    assert evaluate_clip(make_clip(broadcaster_id="outside-id"), configured, now=NOW) == (
        "not_whitelisted",
    )
    assert evaluate_clip(make_clip(), DEFAULT_SETTINGS, now=NOW) == ()


def test_keywords_match_casefolded_substrings_and_empty_list_disables_filter() -> None:
    configured = settings(keywords=("моменТ", "wow"))

    assert evaluate_clip(make_clip(title="Лучший МОМЕНТ"), configured, now=NOW) == ()
    assert evaluate_clip(make_clip(title="ordinary title"), configured, now=NOW) == ("keyword",)
    assert evaluate_clip(make_clip(title="ordinary title"), DEFAULT_SETTINGS, now=NOW) == ()


def test_categories_filter_by_resolved_game_id_and_empty_list_disables_filter() -> None:
    configured = build_settings(
        ParserConfig(categories=["Dota 2"]),
        games={"dota 2": TwitchGame("game-dota", "Dota 2")},
        users={},
    )

    assert evaluate_clip(make_clip(game_id="game-dota"), configured, now=NOW) == ()
    assert evaluate_clip(make_clip(game_id="other-game"), configured, now=NOW) == ("category",)
    assert evaluate_clip(make_clip(), DEFAULT_SETTINGS, now=NOW) == ()


def test_filter_clips_groups_accepted_and_rejected_results() -> None:
    result = filter_clips(
        [make_clip(clip_id="accepted"), make_clip(clip_id="rejected", duration=61)],
        DEFAULT_SETTINGS,
        now=NOW,
    )

    assert [clip.id for clip in result.accepted] == ["accepted"]
    assert [(item.clip.id, item.reasons) for item in result.rejected] == [
        ("rejected", ("duration",))
    ]


def test_evaluate_clip_returns_all_rejection_reasons_in_stable_order() -> None:
    configured = settings(
        game_ids=frozenset({"wanted-game"}),
        min_views=100,
        min_duration_seconds=5,
        lookback=timedelta(hours=24),
        allow_channel_ids=frozenset({"allowed"}),
        deny_channel_ids=frozenset({"denied"}),
        keywords=("wanted",),
    )
    old = NOW - timedelta(hours=25)

    reasons = evaluate_clip(
        make_clip(
            title="not matching",
            broadcaster_id="denied",
            game_id="other-game",
            view_count=1,
            created_at=old,
            duration=4,
        ),
        configured,
        now=NOW,
    )

    assert reasons == (
        "category",
        "views",
        "duration",
        "too_old",
        "blacklist",
        "not_whitelisted",
        "keyword",
    )


class FakeKnownIds:
    def __init__(self, existing: set[str]) -> None:
        self.existing = existing
        self.requested: tuple[str, ...] = ()

    async def existing_clip_ids(self, clip_ids: Iterable[str]) -> set[str]:
        self.requested = tuple(clip_ids)
        return self.existing & set(self.requested)


@pytest.mark.asyncio
async def test_select_candidates_rejects_known_clip_ids_as_duplicates() -> None:
    known_ids = FakeKnownIds({"known"})
    result = await select_candidates(
        [make_clip(clip_id="known"), make_clip(clip_id="new")],
        settings=DEFAULT_SETTINGS,
        known_ids=known_ids,
        now=NOW,
    )

    assert [clip.id for clip in result.accepted] == ["new"]
    assert [(item.clip.id, item.reasons) for item in result.rejected] == [
        ("known", ("duplicate",))
    ]
    assert known_ids.requested == ("known", "new")


def test_build_settings_raises_for_unknown_category_name() -> None:
    with pytest.raises(FilterConfigError, match="Unknown Twitch category.*Typo"):
        build_settings(
            ParserConfig(categories=["Typo"]),
            games={},
            users={},
        )


@pytest.mark.parametrize(
    "config",
    [
        ParserConfig(channels_whitelist=["typo"]),
        ParserConfig(channels_blacklist=["typo"]),
    ],
)
def test_build_settings_raises_for_unknown_channel_login(config: ParserConfig) -> None:
    with pytest.raises(FilterConfigError, match="Unknown Twitch channel login"):
        build_settings(config, games={}, users={})
