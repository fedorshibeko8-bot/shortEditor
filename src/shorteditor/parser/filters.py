from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from shorteditor.core.config import ParserConfig
from shorteditor.parser.twitch import TwitchClip, TwitchGame, TwitchUser


class FilterConfigError(ValueError):
    """The parser config references an unknown Twitch category or channel."""


@dataclass(frozen=True, slots=True)
class FilterSettings:
    game_ids: frozenset[str]
    allow_channel_ids: frozenset[str]
    deny_channel_ids: frozenset[str]
    min_views: int
    max_views: int | None
    min_duration_seconds: float
    max_duration_seconds: float
    lookback: timedelta
    keywords: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RejectedClip:
    clip: TwitchClip
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FilterResult:
    accepted: tuple[TwitchClip, ...]
    rejected: tuple[RejectedClip, ...]


class KnownClipIds(Protocol):
    async def existing_clip_ids(self, clip_ids: Iterable[str]) -> set[str]: ...


def build_settings(
    config: ParserConfig,
    *,
    games: Mapping[str, TwitchGame],
    users: Mapping[str, TwitchUser],
) -> FilterSettings:
    """Resolve configured category names and channel logins to Twitch IDs."""
    game_ids = frozenset(
        _resolve_game(name, games).id
        for name in config.categories
    )
    allow_channel_ids = frozenset(
        _resolve_user(login, users).id
        for login in config.channels_whitelist
    )
    deny_channel_ids = frozenset(
        _resolve_user(login, users).id
        for login in config.channels_blacklist
    )
    return FilterSettings(
        game_ids=game_ids,
        allow_channel_ids=allow_channel_ids,
        deny_channel_ids=deny_channel_ids,
        min_views=config.min_views,
        max_views=config.max_views,
        min_duration_seconds=config.min_duration_seconds,
        max_duration_seconds=config.max_duration_seconds,
        lookback=timedelta(hours=config.lookback_hours),
        keywords=tuple(keyword.casefold() for keyword in config.title_keywords),
    )


def evaluate_clip(
    clip: TwitchClip,
    settings: FilterSettings,
    *,
    now: datetime,
) -> tuple[str, ...]:
    """Return all reasons: matching game IDs; min/max views, duration, and age inclusive.

    Naive created_at values are UTC. Empty categories, whitelist, blacklist, or keywords
    disable those filters; a blacklist rejects even a whitelisted channel. Keywords are
    casefolded title substrings.
    """
    current_time = _as_utc(now)
    created_at = _as_utc(clip.created_at)
    reasons: list[str] = []
    if settings.game_ids and clip.game_id not in settings.game_ids:
        reasons.append("category")
    if clip.view_count < settings.min_views or (
        settings.max_views is not None and clip.view_count > settings.max_views
    ):
        reasons.append("views")
    if not settings.min_duration_seconds <= clip.duration <= settings.max_duration_seconds:
        reasons.append("duration")
    if created_at < current_time - settings.lookback:
        reasons.append("too_old")
    if clip.broadcaster_id in settings.deny_channel_ids:
        reasons.append("blacklist")
    if settings.allow_channel_ids and clip.broadcaster_id not in settings.allow_channel_ids:
        reasons.append("not_whitelisted")
    title = clip.title.casefold()
    if settings.keywords and not any(keyword.casefold() in title for keyword in settings.keywords):
        reasons.append("keyword")
    return tuple(reasons)


def filter_clips(
    clips: Iterable[TwitchClip],
    settings: FilterSettings,
    *,
    now: datetime | None = None,
) -> FilterResult:
    """Apply configured filters; duration, views, and freshness bounds are inclusive.

    Naive clip timestamps are UTC. Empty categories, whitelist, blacklist, or keywords are
    disabled; the blacklist rejects even whitelisted channels. Keywords match casefolded
    title substrings, and configured categories match clip game IDs.
    """
    current_time = now if now is not None else datetime.now(UTC)
    accepted: list[TwitchClip] = []
    rejected: list[RejectedClip] = []
    for clip in clips:
        reasons = evaluate_clip(clip, settings, now=current_time)
        if reasons:
            rejected.append(RejectedClip(clip=clip, reasons=reasons))
        else:
            accepted.append(clip)
    return FilterResult(accepted=tuple(accepted), rejected=tuple(rejected))


async def select_candidates(
    clips: Iterable[TwitchClip],
    *,
    settings: FilterSettings,
    known_ids: KnownClipIds,
    now: datetime | None = None,
) -> FilterResult:
    """Filter clips, then reject accepted clips whose IDs are already stored."""
    result = filter_clips(clips, settings, now=now)
    existing = await known_ids.existing_clip_ids(clip.id for clip in result.accepted)
    accepted: list[TwitchClip] = []
    rejected = list(result.rejected)
    for clip in result.accepted:
        if clip.id in existing:
            rejected.append(RejectedClip(clip=clip, reasons=("duplicate",)))
        else:
            accepted.append(clip)
    return FilterResult(accepted=tuple(accepted), rejected=tuple(rejected))


def _resolve_game(name: str, games: Mapping[str, TwitchGame]) -> TwitchGame:
    game = games.get(name.casefold())
    if game is None:
        raise FilterConfigError(f"Unknown Twitch category {name!r}; check parser.categories")
    return game


def _resolve_user(login: str, users: Mapping[str, TwitchUser]) -> TwitchUser:
    user = users.get(login.casefold())
    if user is None:
        raise FilterConfigError(
            f"Unknown Twitch channel login {login!r}; check parser.channels_whitelist/blacklist"
        )
    return user


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
