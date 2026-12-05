from __future__ import annotations

import logging
from enum import Enum

from shorteditor.core.config import DubbingConfig, SubtitlesConfig
from shorteditor.core.statuses import ClipStatus
from shorteditor.pipeline.cleanup import ClipCleaner
from shorteditor.pipeline.render import build_lines
from shorteditor.pipeline.text import TextOverrideError, validate_text_override
from shorteditor.pipeline.transcribe import words_from_json
from shorteditor.storage.repository import ClipRepository, Publication, RenderOptions
from shorteditor.storage.telegram_publisher import ClipPublisher

logger = logging.getLogger(__name__)

SUPPORTED_MODES = ("karaoke", "lines")


class ReviewOutcome(str, Enum):
    APPLIED = "applied"
    ALREADY_PROCESSED = "already_processed"
    NOT_FOUND = "not_found"
    INVALID_STATE = "invalid_state"
    PUBLISH_FAILED = "publish_failed"
    NOT_OWNER = "not_owner"


def effective_mode(options: RenderOptions | None, config: SubtitlesConfig) -> str:
    if options is not None and options.subtitles_mode in SUPPORTED_MODES:
        return str(options.subtitles_mode)
    return config.mode


def effective_hook_text(options: RenderOptions | None, config: SubtitlesConfig) -> str | None:
    """The hook that will actually be burned in, or `None` when there is none."""
    if options is not None and options.hook_text is not None:
        return options.hook_text.strip() or None
    if config.hook.enabled and config.hook.text.strip():
        return config.hook.text.strip()
    return None


async def load_options(repository: ClipRepository, clip_id: str) -> RenderOptions:
    return await repository.load_render_options(clip_id) or RenderOptions()


async def ensure_text_fits_transcript(
    repository: ClipRepository,
    clip_id: str,
    text: str,
    *,
    config: SubtitlesConfig,
    options: RenderOptions | None = None,
) -> str:
    """Validate an admin rewrite against the stored timings; returns the text.

    Raises :class:`TextOverrideError` when the word count does not match, so the
    bot can explain the problem before a render is queued (SPEC §3.7).
    """
    normalised = validate_text_override(text)
    payload = await repository.load_transcript(clip_id)
    if payload is None:
        raise TextOverrideError("У клипа нет сохранённого транскрипта.")
    words = words_from_json(payload)
    if not words:
        raise TextOverrideError("Транскрипт пуст, править нечего.")
    candidate = RenderOptions(
        text_override=normalised,
        subtitles_mode=(options.subtitles_mode if options else None),
        hook_text=(options.hook_text if options else None),
    )
    # Dry run: exactly the pipeline the worker will execute.
    build_lines(words, config, candidate)
    return normalised


async def save_text_override(
    repository: ClipRepository,
    clip_id: str,
    text: str,
    *,
    config: SubtitlesConfig,
) -> RenderOptions:
    options = await load_options(repository, clip_id)
    normalised = await ensure_text_fits_transcript(
        repository, clip_id, text, config=config, options=options
    )
    updated = RenderOptions(
        text_override=normalised,
        subtitles_mode=options.subtitles_mode,
        hook_text=options.hook_text,
    )
    await repository.save_render_options(clip_id, updated)
    return updated


async def toggle_karaoke(
    repository: ClipRepository,
    clip_id: str,
    *,
    config: SubtitlesConfig,
) -> RenderOptions:
    options = await load_options(repository, clip_id)
    current = effective_mode(options, config)
    updated = RenderOptions(
        text_override=options.text_override,
        subtitles_mode="lines" if current == "karaoke" else "karaoke",
        hook_text=options.hook_text,
    )
    await repository.save_render_options(clip_id, updated)
    return updated


async def save_hook(
    repository: ClipRepository,
    clip_id: str,
    hook_text: str | None,
) -> RenderOptions:
    """`None` or an empty string removes the hook."""
    options = await load_options(repository, clip_id)
    cleaned = " ".join((hook_text or "").split())
    updated = RenderOptions(
        text_override=options.text_override,
        subtitles_mode=options.subtitles_mode,
        hook_text=cleaned,
    )
    await repository.save_render_options(clip_id, updated)
    return updated


async def publish_clip(
    repository: ClipRepository,
    clip_id: str,
    *,
    comment: str | None = None,
    publisher: ClipPublisher | None = None,
    cleaner: ClipCleaner | None = None,
    actor_id: int | None = None,
) -> ReviewOutcome:
    """«Опубликовать»: store the render, then close moderation #2.

    Without a publisher the status still becomes `published` for backward
    compatibility with existing tests; production wiring always passes one.
    `cleaner` runs only after the master is safely in the channel: the file in
    TEMP is a copy of what was just uploaded (SPEC §3.8, S4-02).
    """
    clip = await repository.get_clip(clip_id)
    if clip is None:
        return ReviewOutcome.NOT_FOUND
    if actor_id is not None and clip.owner_id is not None and clip.owner_id != actor_id:
        return ReviewOutcome.NOT_OWNER
    status = clip.status
    if status is ClipStatus.PUBLISHED:
        return ReviewOutcome.ALREADY_PROCESSED
    if status is not ClipStatus.SENT_FOR_REVIEW:
        return ReviewOutcome.INVALID_STATE

    publication: Publication | None = None
    if publisher is not None:
        try:
            publication = await publisher.publish(clip_id)
        except Exception as exc:  # noqa: BLE001 - upload failure must not close review
            logger.error(
                "publication_failed",
                extra={
                    "event": "publication_failed",
                    "stage": "review",
                    "clip_id": clip_id,
                    "error": str(exc),
                },
            )
            return ReviewOutcome.PUBLISH_FAILED

    changed = await repository.finish_review(
        clip_id,
        ClipStatus.PUBLISHED,
        comment=comment,
        publication=publication,
    )
    if not changed:
        return ReviewOutcome.INVALID_STATE
    if publisher is None:
        logger.warning(
            "publish_without_upload",
            extra={
                "event": "publish_without_upload",
                "stage": "review",
                "clip_id": clip_id,
                "reason": "no publisher configured",
            },
        )
    else:
        logger.info(
            "publication_succeeded",
            extra={
                "event": "publication_succeeded",
                "stage": "review",
                "clip_id": clip_id,
                "url": publication.url if publication else None,
            },
        )
    if cleaner is not None:
        cleaner(clip_id)
    return ReviewOutcome.APPLIED


async def reject_clip(
    repository: ClipRepository,
    clip_id: str,
    *,
    comment: str | None = None,
    cleaner: ClipCleaner | None = None,
    actor_id: int | None = None,
) -> ReviewOutcome:
    """«Отказ»: reject this clip only, then drop its TEMP directories.

    The channel is never blacklisted in v1 (SPEC §3.7).
    """
    clip = await repository.get_clip(clip_id)
    if clip is None:
        return ReviewOutcome.NOT_FOUND
    if actor_id is not None and clip.owner_id is not None and clip.owner_id != actor_id:
        return ReviewOutcome.NOT_OWNER
    status = clip.status
    if status is ClipStatus.REJECTED:
        return ReviewOutcome.ALREADY_PROCESSED
    if status is not ClipStatus.SENT_FOR_REVIEW:
        return ReviewOutcome.INVALID_STATE

    changed = await repository.finish_review(
        clip_id,
        ClipStatus.REJECTED,
        comment=comment or "rejected_at_review",
    )
    if not changed:
        return ReviewOutcome.INVALID_STATE
    if cleaner is not None:
        cleaner(clip_id)
    return ReviewOutcome.APPLIED


async def request_revision(
    repository: ClipRepository,
    clip_id: str,
    *,
    comment: str | None = None,
    actor_id: int | None = None,
    dubbing: DubbingConfig | None = None,
) -> ReviewOutcome:
    """«Перерендерить»: queue `rendering` (or `dubbing`) with saved overrides."""
    clip = await repository.get_clip(clip_id)
    if clip is None:
        return ReviewOutcome.NOT_FOUND
    if actor_id is not None and clip.owner_id is not None and clip.owner_id != actor_id:
        return ReviewOutcome.NOT_OWNER
    status = clip.status
    if status in {ClipStatus.RENDERING, ClipStatus.DUBBING}:
        return ReviewOutcome.ALREADY_PROCESSED
    if status is not ClipStatus.SENT_FOR_REVIEW:
        return ReviewOutcome.INVALID_STATE

    options = await load_options(repository, clip_id)
    language = (clip.language or "").casefold().split("-", 1)[0]
    target = ClipStatus.RENDERING
    if (
        dubbing is not None
        and dubbing.enabled
        and language in dubbing.source_languages
        and language != dubbing.target_language
    ):
        target = ClipStatus.DUBBING
    changed = await repository.request_revision(
        clip_id, options=options, comment=comment, target=target
    )
    if not changed:
        return ReviewOutcome.INVALID_STATE
    return ReviewOutcome.APPLIED
