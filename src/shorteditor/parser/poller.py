from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Collection, Container
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from aiogram import Bot

from shorteditor.bot.cards import (
    CandidateAlreadySent,
    CandidateCard,
    NoFreeAdmins,
    send_candidate_to_admins,
)
from shorteditor.core.config import ParserConfig
from shorteditor.core.statuses import ClipStatus
from shorteditor.parser.filters import (
    FilterResult,
    FilterSettings,
    RejectedClip,
    SexualContentChecker,
    build_settings,
    select_candidates,
)
from shorteditor.parser.language import LanguageDetector
from shorteditor.parser.twitch import TwitchClip
from shorteditor.storage.repository import ClipRepository

logger = logging.getLogger(__name__)


class ClipClient(Protocol):
    """Both Helix and web clients satisfy this subset."""

    def iter_clips(self, **kwargs: Any) -> AsyncIterator[TwitchClip]: ...

    async def get_games(self, names: list[str]) -> dict[str, Any]: ...

    async def get_users(self, logins: list[str]) -> dict[str, Any]: ...


ClientFactory = Callable[[ParserConfig], ClipClient]
ConfigProvider = Callable[[], ParserConfig]


def language_breakdown(result: FilterResult) -> dict[str, int]:
    """Разбивка тика на ru/en/other по языку, подтверждённому по аудио."""

    counts = {"ru": 0, "en": 0, "other": 0}
    languages: dict[str, str] = dict(result.languages)
    for rejected in result.rejected:
        for reason in rejected.reasons:
            if reason.startswith("language_audio:"):
                languages[rejected.clip.id] = reason.split(":", 2)[1]
                break
    clips = [*result.accepted, *(item.clip for item in result.rejected)]
    for clip in clips:
        language = languages.get(clip.id) or clip.language or "unknown"
        counts[language if language in counts else "other"] += 1
    return counts


class ClipPoller:
    """One scheduler tick: fetch, filter, store and send candidate cards."""

    def __init__(
        self,
        repository: ClipRepository,
        client_factory: ClientFactory,
        config_provider: ConfigProvider,
        bot: Bot,
        admin_ids: Collection[int],
        *,
        sexual_checker: SexualContentChecker | None = None,
        language_detector: LanguageDetector | None = None,
        skip_ids: Container[int] = frozenset(),
    ) -> None:
        self.repository = repository
        self._client_factory = client_factory
        self._config_provider = config_provider
        self._bot = bot
        self._admin_ids = (admin_ids,) if isinstance(admin_ids, int) else tuple(admin_ids)
        self._sexual_checker = sexual_checker
        self._language_detector = language_detector
        # Админы без чата с ботом: карточку им всё равно не доставить.
        self._skip_ids = skip_ids

    async def __call__(self) -> None:
        started = time.monotonic()
        config = self._config_provider()
        if not config.categories:
            logger.warning(
                "parser_poll_no_categories",
                extra={"event": "parser_poll_no_categories", "stage": "parser"},
            )
            return

        try:
            clips, settings = await self._fetch(config)
        except Exception as exc:  # noqa: BLE001 - one tick must not kill the scheduler
            logger.error(
                "parser_poll_failed",
                extra={
                    "event": "parser_poll_failed",
                    "stage": "parser",
                    "error": str(exc),
                    "duration_ms": round((time.monotonic() - started) * 1000),
                },
            )
            return

        try:
            result = await select_candidates(
                clips,
                settings=settings,
                known_ids=self.repository,
                sexual_filter=self._sexual_checker,
            )
        except Exception as exc:  # noqa: BLE001 - filtering must not kill the scheduler
            logger.error(
                "parser_filter_failed",
                extra={"event": "parser_filter_failed", "stage": "parser", "error": str(exc)},
            )
            return

        try:
            result = await self._check_language(result, settings)
        except Exception as exc:  # noqa: BLE001 - language gate must not kill the tick
            logger.warning(
                "parser_language_check_failed",
                extra={
                    "event": "parser_language_check_failed",
                    "stage": "parser",
                    "error": str(exc),
                },
            )
        await self._remember_rejections(result)
        limit = config.max_candidates_per_poll
        candidates = result.accepted[:limit]
        flagged_ids = {clip.id for clip in result.flagged}
        sent = 0
        failed = 0
        skipped = 0
        for clip in candidates:
            created = await self._store(clip, result.languages.get(clip.id))
            if not created:
                # `existing_clip_ids(skip_new=True)` deliberately keeps clips
                # left in `new` by a failed card delivery. INSERT OR IGNORE also
                # returns False for them, so check the status before skipping.
                status = await self.repository.get_status(clip.id)
                if status is not ClipStatus.NEW:
                    skipped += 1
                    continue
            if await self._send(clip, clip.id in flagged_ids):
                failed += 1
            else:
                sent += 1

        rejection_reasons = Counter(
            reason
            for rejected in result.rejected
            for reason in rejected.reasons
        )
        logger.info(
            "parser_poll_succeeded",
            extra={
                "event": "parser_poll_succeeded",
                "stage": "parser",
                "source": config.source,
                "found": len(clips),
                "accepted": len(result.accepted),
                "rejected": len(result.rejected),
                "rejection_reasons": dict(rejection_reasons.most_common(8)),
                "languages": language_breakdown(result),
                "sent": sent,
                "failed": failed,
                "skipped": skipped,
                "duration_ms": round((time.monotonic() - started) * 1000),
            },
        )

    async def _check_language(
        self,
        result: FilterResult,
        settings: FilterSettings,
    ) -> FilterResult:
        if self._language_detector is None or not settings.languages:
            return result
        accepted: list[TwitchClip] = []
        rejected = list(result.rejected)
        detected: dict[str, str] = {}
        for clip in result.accepted:
            guess = await self._language_detector.detect(clip)
            if guess is None:
                accepted.append(clip)
                continue
            language = guess.language.casefold().split("-", 1)[0]
            if (
                language in settings.languages
                and guess.probability >= self._language_detector.config.min_probability
            ):
                detected[clip.id] = language
                accepted.append(clip)
            else:
                rejected.append(
                    RejectedClip(
                        clip=clip,
                        reasons=(f"language_audio:{language}:{guess.probability:.2f}",),
                    )
                )
        return FilterResult(
            accepted=tuple(accepted),
            rejected=tuple(rejected),
            flagged=result.flagged,
            languages=detected,
        )

    async def _fetch(self, config: ParserConfig) -> tuple[list[TwitchClip], FilterSettings]:
        started_at = datetime.now(UTC) - timedelta(hours=config.lookback_hours)
        clip_limit = max(config.max_candidates_per_poll * 5, 20)
        clips: list[TwitchClip] = []
        seen: set[str] = set()

        async with self._client_factory(config) as client:
            if config.source == "helix":
                games = await client.get_games(config.categories)
                logins = [
                    *config.channels_whitelist,
                    *config.channels_blacklist,
                ]
                users = await client.get_users(logins)
                settings = build_settings(config, games=games, users=users)
                for category in config.categories:
                    game = games.get(category.casefold())
                    if game is None:
                        continue
                    async for clip in client.iter_clips(
                        game_id=game.id,
                        started_at=started_at,
                        max_clips=clip_limit,
                    ):
                        if clip.id not in seen:
                            seen.add(clip.id)
                            clips.append(clip)
            else:
                settings = build_settings(config)
                async for clip in client.iter_clips(
                    started_at=started_at,
                    max_clips=clip_limit,
                ):
                    if clip.id not in seen:
                        seen.add(clip.id)
                        clips.append(clip)
        return clips, settings

    async def _remember_rejections(self, result: FilterResult) -> None:
        """Persist expensive pre-moderation rejects so the next poll skips them.

        Only language rejects are cached: they cost a download plus an ASR pass
        and stay stable for a given clip. Other rejects are cheap or depend on
        mutable config, so they remain ephemeral.
        """
        for rejected in result.rejected:
            reason = next(
                (item for item in rejected.reasons if item.startswith("language_audio:")),
                None,
            )
            if reason is None:
                continue
            try:
                await self._store_rejected(
                    rejected.clip, reason, result.languages.get(rejected.clip.id)
                )
            except Exception as exc:  # noqa: BLE001 - caching must not break the tick
                logger.warning(
                    "parser_reject_store_failed",
                    extra={
                        "event": "parser_reject_store_failed",
                        "stage": "parser",
                        "clip_id": rejected.clip.id,
                        "error": str(exc),
                    },
                )

    def _clip_fields(self, clip: TwitchClip, language: str | None = None) -> dict[str, Any]:
        return {
            "title": clip.title,
            "language": language,
            "channel_login": clip.broadcaster_login or clip.broadcaster_id,
            "channel_name": clip.broadcaster_name or clip.broadcaster_login,
            "category_id": clip.game_id,
            "category_name": clip.game_name or clip.game_id,
            "clip_url": clip.url,
            "duration_sec": clip.duration,
            "views": clip.view_count,
            "created_at": clip.created_at.isoformat().replace("+00:00", "Z"),
        }

    async def _store(self, clip: TwitchClip, language: str | None = None) -> bool:
        return await self.repository.create_clip(
            clip.id, **self._clip_fields(clip, language)
        )

    async def _store_rejected(
        self, clip: TwitchClip, reason: str, language: str | None = None
    ) -> bool:
        return await self.repository.create_clip(
            clip.id,
            status=ClipStatus.REJECTED,
            rejection_reason=reason,
            **self._clip_fields(clip, language),
        )

    async def _send(self, clip: TwitchClip, flagged: bool) -> int:
        card = CandidateCard(
            clip_id=clip.id,
            title=clip.title,
            channel_name=clip.broadcaster_name or clip.broadcaster_login,
            category_name=clip.game_name or clip.game_id,
            duration_sec=clip.duration,
            views=clip.view_count,
            clip_url=clip.url,
            thumbnail_url=clip.thumbnail_url,
            warning=(
                "возможен 18+ контент — проверьте превью" if flagged else None
            ),
        )
        try:
            targets = tuple(
                admin_id for admin_id in self._admin_ids if admin_id not in self._skip_ids
            )
            await send_candidate_to_admins(
                self._bot, targets or self._admin_ids, card, self.repository
            )
        except CandidateAlreadySent:
            return 0
        except NoFreeAdmins as exc:
            logger.info(
                "parser_candidate_deferred",
                extra={
                    "event": "parser_candidate_deferred",
                    "stage": "parser",
                    "clip_id": clip.id,
                    "reason": str(exc),
                },
            )
            return 0
        except Exception as exc:  # noqa: BLE001 - one bad card must not stop the tick
            logger.warning(
                "parser_candidate_send_failed",
                extra={
                    "event": "parser_candidate_send_failed",
                    "stage": "parser",
                    "clip_id": clip.id,
                    "error": str(exc),
                },
            )
            return 1
        return 0
