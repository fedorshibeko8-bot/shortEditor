from __future__ import annotations

from pathlib import Path

import pytest

from shorteditor.bot import review
from shorteditor.core.config import SubtitlesConfig
from shorteditor.core.statuses import ClipStatus, RenderStatus
from shorteditor.pipeline.cleanup import ClipCleaner
from shorteditor.pipeline.text import TextOverrideError
from shorteditor.pipeline.transcribe import Word, words_to_json
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository, Publication, RenderOptions

TRANSCRIPT = [
    Word(0.0, 0.4, "Привет"),
    Word(0.4, 0.8, "мир"),
    Word(0.8, 1.2, "это"),
    Word(1.2, 1.6, "тестовый"),
    Word(1.6, 2.0, "ролик"),
    Word(2.0, 2.4, "клип"),
]


def config(**overrides: object) -> SubtitlesConfig:
    values: dict[str, object] = {"mode": "karaoke", "fillers": []}
    values.update(overrides)
    return SubtitlesConfig(**values)  # type: ignore[arg-type]


async def prepare_reviewed_clip(
    tmp_path: Path,
    *,
    clip_id: str = "clip-1",
    with_render: bool = True,
) -> ClipRepository:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip(
        clip_id, title="Клип", channel_login="streamer", duration_sec=10.0
    )
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
        ClipStatus.RENDERING,
    ):
        await repository.transition(clip_id, target)
    await repository.save_transcript(clip_id, words_to_json(TRANSCRIPT))

    if with_render:
        video = tmp_path / "rendered" / clip_id / "v1" / "render.mp4"
        video.parent.mkdir(parents=True)
        video.write_bytes(b"video")
        record = await repository.begin_render(clip_id)
        await repository.complete_render(
            clip_id,
            record.version,
            file_path=str(video),
            width=1080,
            height=1920,
            fps="30",
            duration_sec=10.0,
            size_bytes=video.stat().st_size,
            crf=20,
            subtitles_mode="karaoke",
            hook_text=None,
        )
        await repository.mark_render_delivered(clip_id, record.version)

    await repository.transition(clip_id, ClipStatus.SENT_FOR_REVIEW)
    return repository


class FakePublisher:
    """Records what was sent and returns a channel link, like the real publisher."""

    def __init__(self) -> None:
        self.published: list[str] = []

    async def publish(self, clip_id: str) -> Publication:
        self.published.append(clip_id)
        return Publication(
            chat_id=-100123,
            message_id=7,
            file_id="file-id",
            url="https://t.me/c/123/7",
        )


class FailingPublisher:
    async def publish(self, clip_id: str) -> Publication:
        raise RuntimeError("Telegram is unreachable")


@pytest.mark.asyncio
async def test_publish_marks_clip_and_version_published(tmp_path: Path) -> None:
    repository = await prepare_reviewed_clip(tmp_path)

    outcome = await review.publish_clip(repository, "clip-1", comment="ok")

    assert outcome is review.ReviewOutcome.APPLIED
    assert await repository.get_status("clip-1") == ClipStatus.PUBLISHED
    latest = await repository.latest_render("clip-1")
    assert latest is not None
    assert latest.status is RenderStatus.PUBLISHED
    assert latest.comment == "ok"


@pytest.mark.asyncio
async def test_publish_is_idempotent_and_rejects_foreign_status(tmp_path: Path) -> None:
    repository = await prepare_reviewed_clip(tmp_path)
    await review.publish_clip(repository, "clip-1")

    assert (
        await review.publish_clip(repository, "clip-1")
        is review.ReviewOutcome.ALREADY_PROCESSED
    )
    assert (
        await review.publish_clip(repository, "missing")
        is review.ReviewOutcome.NOT_FOUND
    )


@pytest.mark.asyncio
async def test_reject_removes_temp_directories_and_keeps_channel(tmp_path: Path) -> None:
    repository = await prepare_reviewed_clip(tmp_path)
    for name in ("downloads", "audio", "rendered"):
        (tmp_path / name / "clip-1").mkdir(parents=True, exist_ok=True)
        (tmp_path / name / "clip-1" / "file.bin").write_bytes(b"x")
        (tmp_path / name / "other-clip").mkdir(parents=True, exist_ok=True)
    cleaner = ClipCleaner(
        (tmp_path / "downloads", tmp_path / "audio", tmp_path / "rendered")
    )

    outcome = await review.reject_clip(
        repository, "clip-1", comment="не то", cleaner=cleaner
    )

    assert outcome is review.ReviewOutcome.APPLIED
    assert await repository.get_status("clip-1") == ClipStatus.REJECTED
    for name in ("downloads", "audio", "rendered"):
        assert not (tmp_path / name / "clip-1").exists()
        # other clips are untouched: rejection never bans the author either
        assert (tmp_path / name / "other-clip").is_dir()
    latest = await repository.latest_render("clip-1")
    assert latest is not None and latest.status is RenderStatus.REJECTED


@pytest.mark.asyncio
async def test_publish_removes_temp_directories_after_the_upload(tmp_path: Path) -> None:
    repository = await prepare_reviewed_clip(tmp_path)
    for name in ("downloads", "audio", "rendered"):
        (tmp_path / name / "other-clip").mkdir(parents=True, exist_ok=True)
        (tmp_path / name / "other-clip" / "file.bin").write_bytes(b"x")
    cleaner = ClipCleaner(
        (tmp_path / "downloads", tmp_path / "audio", tmp_path / "rendered")
    )
    publisher = FakePublisher()

    outcome = await review.publish_clip(
        repository, "clip-1", publisher=publisher, cleaner=cleaner
    )

    assert outcome is review.ReviewOutcome.APPLIED
    assert publisher.published == ["clip-1"]
    for name in ("downloads", "audio", "rendered"):
        # `rendered/clip-1` was created by the fixture and must be gone now
        assert not (tmp_path / name / "clip-1").exists()
        # a neighbour clip and the database are never touched
        assert (tmp_path / name / "other-clip" / "file.bin").is_file()
    assert (tmp_path / "shorteditor.db").is_file()
    clip = await repository.get_clip("clip-1")
    assert clip is not None and clip.storage_url == "https://t.me/c/123/7"


@pytest.mark.asyncio
async def test_publish_keeps_temp_when_no_cleaner_is_passed(tmp_path: Path) -> None:
    """`publish.cleanup_temp_after_publish: false` reaches here as cleaner=None."""

    repository = await prepare_reviewed_clip(tmp_path)

    await review.publish_clip(repository, "clip-1", publisher=FakePublisher())

    assert (tmp_path / "rendered" / "clip-1" / "v1" / "render.mp4").is_file()


@pytest.mark.asyncio
async def test_publish_does_not_clean_when_the_upload_failed(tmp_path: Path) -> None:
    repository = await prepare_reviewed_clip(tmp_path)
    cleaner = ClipCleaner((tmp_path / "rendered",))

    outcome = await review.publish_clip(
        repository, "clip-1", publisher=FailingPublisher(), cleaner=cleaner
    )

    assert outcome is review.ReviewOutcome.PUBLISH_FAILED
    # the local file is the only copy left — it must survive a failed upload
    assert (tmp_path / "rendered" / "clip-1" / "v1" / "render.mp4").is_file()


@pytest.mark.asyncio
async def test_reject_is_idempotent(tmp_path: Path) -> None:
    repository = await prepare_reviewed_clip(tmp_path)
    await review.reject_clip(repository, "clip-1")

    assert (
        await review.reject_clip(repository, "clip-1")
        is review.ReviewOutcome.ALREADY_PROCESSED
    )


@pytest.mark.asyncio
async def test_request_revision_returns_to_rendering_with_options(tmp_path: Path) -> None:
    repository = await prepare_reviewed_clip(tmp_path)
    await repository.save_render_options(
        "clip-1", RenderOptions(subtitles_mode="lines", hook_text="ХУК")
    )

    outcome = await review.request_revision(repository, "clip-1", comment="поправь")

    assert outcome is review.ReviewOutcome.APPLIED
    assert await repository.get_status("clip-1") == ClipStatus.RENDERING
    options = await repository.load_render_options("clip-1")
    assert options == RenderOptions(subtitles_mode="lines", hook_text="ХУК")
    latest = await repository.latest_render("clip-1")
    assert latest is not None and latest.status is RenderStatus.REVISION


@pytest.mark.asyncio
async def test_request_revision_rejects_clip_not_under_review(tmp_path: Path) -> None:
    repository = await prepare_reviewed_clip(tmp_path)
    await review.publish_clip(repository, "clip-1")

    assert (
        await review.request_revision(repository, "clip-1")
        is review.ReviewOutcome.INVALID_STATE
    )


@pytest.mark.asyncio
async def test_toggle_karaoke_switches_mode_both_ways(tmp_path: Path) -> None:
    repository = await prepare_reviewed_clip(tmp_path)
    subtitles = config()

    first = await review.toggle_karaoke(repository, "clip-1", config=subtitles)
    second = await review.toggle_karaoke(repository, "clip-1", config=subtitles)

    assert review.effective_mode(first, subtitles) == "lines"
    assert review.effective_mode(second, subtitles) == "karaoke"


@pytest.mark.asyncio
async def test_save_hook_sets_and_clears(tmp_path: Path) -> None:
    repository = await prepare_reviewed_clip(tmp_path)

    saved = await review.save_hook(repository, "clip-1", "  Смотри до конца  ")
    assert saved.hook_text == "Смотри до конца"
    assert review.effective_hook_text(saved, config()) == "Смотри до конца"

    cleared = await review.save_hook(repository, "clip-1", "")
    assert cleared.hook_text == ""
    assert review.effective_hook_text(cleared, config()) is None


@pytest.mark.asyncio
async def test_save_text_override_accepts_matching_word_count(tmp_path: Path) -> None:
    repository = await prepare_reviewed_clip(tmp_path)

    options = await review.save_text_override(
        repository, "clip-1", "Привет мир это новый ролик клип", config=config()
    )

    assert options.text_override == "Привет мир это новый ролик клип"
    stored = await repository.load_render_options("clip-1")
    assert stored == options


@pytest.mark.asyncio
async def test_save_text_override_rejects_word_count_mismatch(tmp_path: Path) -> None:
    repository = await prepare_reviewed_clip(tmp_path)

    with pytest.raises(TextOverrideError, match="слов"):
        await review.save_text_override(
            repository, "clip-1", "Привет мир", config=config()
        )

    assert await repository.load_render_options("clip-1") is None


@pytest.mark.asyncio
async def test_save_text_override_rejects_too_long_text(tmp_path: Path) -> None:
    repository = await prepare_reviewed_clip(tmp_path)
    long_text = " ".join(["слово"] * 6) + " " + "а" * 1200

    with pytest.raises(TextOverrideError, match="символов"):
        await review.save_text_override(
            repository, "clip-1", long_text, config=config()
        )


def test_effective_mode_and_hook_fall_back_to_config() -> None:
    subtitles = config(mode="lines", hook={"enabled": True, "text": "Из конфига"})

    assert review.effective_mode(None, subtitles) == "lines"
    assert review.effective_hook_text(None, subtitles) == "Из конфига"
    assert review.effective_mode(RenderOptions(subtitles_mode="karaoke"), subtitles) == (
        "karaoke"
    )
    assert review.effective_hook_text(RenderOptions(hook_text=""), subtitles) is None
