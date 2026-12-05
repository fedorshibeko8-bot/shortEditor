from enum import Enum


class ClipStatus(str, Enum):
    NEW = "new"
    SENT_TO_ADMIN = "sent_to_admin"
    APPROVED = "approved"
    DOWNLOADING = "downloading"
    TRANSCRIBING = "transcribing"
    DUBBING = "dubbing"
    RENDERING = "rendering"
    SENT_FOR_REVIEW = "sent_for_review"
    PUBLISHED = "published"
    REJECTED = "rejected"
    REVISION = "revision"
    FAILED = "failed"


class RenderStatus(str, Enum):
    """Lifecycle of a single render version (``renders.status``).

    Kept apart from :class:`ClipStatus`: a clip is rendered once per version, and
    moderation #2 decisions are recorded on the version, not on the clip.
    """

    RENDERING = "rendering"
    RENDERED = "rendered"
    FAILED = "failed"
    AWAITING_REVIEW = "awaiting_review"
    PUBLISHED = "published"
    REJECTED = "rejected"
    REVISION = "revision"


ALLOWED_TRANSITIONS: dict[ClipStatus, frozenset[ClipStatus]] = {
    ClipStatus.NEW: frozenset({ClipStatus.SENT_TO_ADMIN, ClipStatus.REJECTED}),
    ClipStatus.SENT_TO_ADMIN: frozenset({
        ClipStatus.APPROVED,
        ClipStatus.REJECTED,
    }),
    ClipStatus.APPROVED: frozenset({ClipStatus.DOWNLOADING, ClipStatus.FAILED, ClipStatus.REJECTED}),
    ClipStatus.DOWNLOADING: frozenset({ClipStatus.TRANSCRIBING, ClipStatus.FAILED}),
    # EN-клипы идут через DUBBING: перевод + TTS до рендера (SPEC-DUBBING §7.1).
    ClipStatus.TRANSCRIBING: frozenset({
        ClipStatus.RENDERING,
        ClipStatus.DUBBING,
        ClipStatus.FAILED,
    }),
    ClipStatus.DUBBING: frozenset({ClipStatus.RENDERING, ClipStatus.FAILED}),
    ClipStatus.RENDERING: frozenset({
        ClipStatus.SENT_FOR_REVIEW,
        ClipStatus.REVISION,
        ClipStatus.FAILED,
    }),
    ClipStatus.SENT_FOR_REVIEW: frozenset({
        ClipStatus.PUBLISHED,
        ClipStatus.REVISION,
        ClipStatus.REJECTED,
        ClipStatus.FAILED,
    }),
    ClipStatus.REVISION: frozenset({
        ClipStatus.RENDERING,
        ClipStatus.DUBBING,
        ClipStatus.FAILED,
    }),
    ClipStatus.PUBLISHED: frozenset(),
    ClipStatus.REJECTED: frozenset(),
    ClipStatus.FAILED: frozenset(),
}


class InvalidStatusTransitionError(ValueError):
    pass


def assert_transition(current: ClipStatus | str, target: ClipStatus | str) -> None:
    current_status = ClipStatus(current)
    target_status = ClipStatus(target)
    if target_status not in ALLOWED_TRANSITIONS[current_status]:
        raise InvalidStatusTransitionError(
            f"Invalid clip status transition: {current_status.value} -> {target_status.value}"
        )
