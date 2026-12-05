from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol

from shorteditor.core.config import ParserConfig
from shorteditor.parser.nsfw import SexualVerdict
from shorteditor.parser.twitch import TwitchClip, TwitchGame, TwitchUser

_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")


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
    blocked_keywords: tuple[str, ...] = ()
    languages: frozenset[str] = field(default_factory=frozenset)
    # При включённой аудиодетекции метка Twitch не решаёт: язык клипа
    # определяется по речи и позже пишется в `clips.language`.
    use_audio_language: bool = False
    require_cyrillic_title: bool = False


@dataclass(frozen=True, slots=True)
class RejectedClip:
    clip: TwitchClip
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FilterResult:
    accepted: tuple[TwitchClip, ...]
    rejected: tuple[RejectedClip, ...]
    # Принятые клипы, которые стоит показать админу с пометкой «проверь»:
    # превью попало в серую зону проверки на сексуальный контент.
    flagged: tuple[TwitchClip, ...] = ()
    # Подтверждённый по аудио язык для принятых клипов: clip_id → ru|en|...
    languages: Mapping[str, str] = field(default_factory=dict)


class KnownClipIds(Protocol):
    async def existing_clip_ids(
        self, clip_ids: Iterable[str], *, skip_new: bool = False
    ) -> set[str]: ...


class SexualContentChecker(Protocol):
    """Scores a clip thumbnail; `None` means «проверка недоступна»."""

    async def check(self, image_url: str) -> SexualVerdict | None: ...


def build_settings(
    config: ParserConfig,
    *,
    games: Mapping[str, TwitchGame] | None = None,
    users: Mapping[str, TwitchUser] | None = None,
) -> FilterSettings:
    """Resolve filter targets to comparable clip fields.

    With Helix lookups (`games`/`users` supplied) names are resolved to numeric
    IDs. The HTML source passes no lookups and compares category names and
    channel logins directly, since that is what the public page exposes.
    Passing empty mappings still means "resolve" so unknown names keep raising.
    """
    if games is None:
        game_ids = frozenset(name.casefold() for name in config.categories)
    else:
        game_ids = frozenset(_resolve_game(name, games).id for name in config.categories)
    if users is None:
        allow_channel_ids = frozenset(
            login.casefold() for login in config.channels_whitelist
        )
        deny_channel_ids = frozenset(
            login.casefold() for login in config.channels_blacklist
        )
    else:
        allow_channel_ids = frozenset(
            _resolve_user(login, users).id for login in config.channels_whitelist
        )
        deny_channel_ids = frozenset(
            _resolve_user(login, users).id for login in config.channels_blacklist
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
        blocked_keywords=tuple(
            keyword.casefold() for keyword in config.title_blocklist if keyword.strip()
        ),
        languages=frozenset(language.casefold() for language in config.languages if language.strip()),
        use_audio_language=config.language_detection.enabled,
        # With audio detection on, speech decides. The title heuristic is only
        # a fallback for the case where the detector is explicitly disabled.
        require_cyrillic_title=(
            "ru" in config.languages and not config.language_detection.enabled
        ),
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
    if (
        settings.languages
        and not settings.use_audio_language
        and clip.language.casefold() not in settings.languages
    ):
        reasons.append("language")
    title = clip.title.casefold()
    # Fallback only: when speech detection is enabled the audio decides, since
    # most Russian-speaking GTA VI clips still have English titles on Twitch.
    if settings.require_cyrillic_title and not _CYRILLIC_RE.search(clip.title):
        reasons.append("language_title")
    if settings.keywords and not any(keyword.casefold() in title for keyword in settings.keywords):
        reasons.append("keyword")
    if any(blocked in title for blocked in settings.blocked_keywords):
        reasons.append("blocked_keyword")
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
    sexual_filter: SexualContentChecker | None = None,
) -> FilterResult:
    """Filter clips, drop known IDs, then score thumbnails for sexual content.

    Without `sexual_filter` the pipeline behaves as before. A checker that cannot
    reach its model returns `None`, which keeps the clip: the filter must never
    silently drop content just because the model is missing.
    """
    result = filter_clips(clips, settings, now=now)
    # `skip_new=True`: a clip whose card could not be delivered stays in `new`.
    # Treating it as a duplicate would drop it forever, so it must be retried.
    existing = await known_ids.existing_clip_ids(
        (clip.id for clip in result.accepted), skip_new=True
    )
    accepted: list[TwitchClip] = []
    flagged: list[TwitchClip] = []
    rejected = list(result.rejected)
    for clip in result.accepted:
        if clip.id in existing:
            rejected.append(RejectedClip(clip=clip, reasons=("duplicate",)))
            continue
        if sexual_filter is not None:
            verdict = await sexual_filter.check(clip.thumbnail_url)
            if verdict is SexualVerdict.BLOCKED:
                rejected.append(RejectedClip(clip=clip, reasons=("sexual",)))
                continue
            if verdict is SexualVerdict.REVIEW:
                flagged.append(clip)
        accepted.append(clip)
    return FilterResult(
        accepted=tuple(accepted),
        rejected=tuple(rejected),
        flagged=tuple(flagged),
    )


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
