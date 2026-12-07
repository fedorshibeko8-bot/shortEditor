"""S6-06: Russian subtitles for EN clips are the spoken TTS text, plain lines."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from shorteditor.core.config import SubtitlesConfig
from shorteditor.core.statuses import ClipStatus
from shorteditor.pipeline.dubbing import dub_subtitle_lines
from shorteditor.pipeline.render import ASS_FILENAME, RenderStep
from shorteditor.pipeline.subtitles import build_ass, lines_from_segments
from shorteditor.pipeline.transcribe import Word, words_to_json
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository


class FakeRenderer:
    def __init__(self, *, size: int = 4096) -> None:
        self.size = size

    async def probe(self, source: Path) -> object:
        from shorteditor.pipeline.render import SourceInfo

        return SourceInfo(fps=30.0, width=1920, height=1080)

    async def render(self, source: Path, output: Path, *, fps: int | None) -> Path:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"x" * self.size)
        return output


def block(segments: list[tuple[float, float, str]]) -> dict[str, object]:
    return {
        "source_language": "en",
        "target_language": "ru",
        "duck_mode": "sidechain",
        "segments": [
            {"start": start, "end": end, "text": text, "source_text": "source"}
            for start, end, text in segments
        ],
    }


def test_lines_keep_whisper_timecodes_and_lose_no_text() -> None:
    segments = [(0.0, 2.0, "привет мир"), (2.5, 4.25, "как дела друг")]
    lines = lines_from_segments(segments)

    assert lines[0].start == 0.0
    assert lines[-1].end == 4.25
    spoken = " ".join(line.text for line in lines).split()
    assert spoken == ["привет", "мир", "как", "дела", "друг"]
    for line in lines:
        assert 0.0 <= line.start <= line.end <= 4.25


def test_long_text_is_broken_not_stretched() -> None:
    text = "это очень длинная фраза которая никак не влезает в одну строку целиком"
    lines = lines_from_segments([(1.0, 2.0, text)], max_chars_per_line=25, max_words_per_line=6)

    assert len(lines) > 1
    for line in lines:
        assert len(line.text) <= 25
        assert len(line.words) <= 6
        assert 1.0 <= line.start <= line.end <= 2.0
    assert " ".join(line.text for line in lines).split() == text.split()


def test_spoken_text_wins_over_source_text() -> None:
    payload = block([(0.0, 1.5, "он сказал привет")])
    payload["segments"][0]["source_text"] = "he said hello there"  # type: ignore[index]

    lines = dub_subtitle_lines(payload, SubtitlesConfig())  # type: ignore[arg-type]

    assert " ".join(line.text for line in lines).split() == ["он", "сказал", "привет"]
    assert "hello" not in " ".join(line.text for line in lines)


def test_empty_block_yields_no_lines() -> None:
    assert dub_subtitle_lines(block([]), SubtitlesConfig()) == []


def test_plain_mode_has_no_karaoke_tags() -> None:
    lines = lines_from_segments([(0.0, 1.0, "привет мир")])
    ass = build_ass(lines, SubtitlesConfig(mode="lines"))
    assert "\\k" not in ass
    assert "ПРИВЕТ" not in ass  # uppercase is off by default
    assert "привет мир" in ass


async def prepare_clip(tmp_path: Path) -> ClipRepository:
    database_path = tmp_path / "shorteditor.db"
    await initialize_database(database_path)
    repository = ClipRepository(database_path)
    await repository.create_clip("clip-1")
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
        ClipStatus.TRANSCRIBING,
        ClipStatus.RENDERING,
    ):
        await repository.transition("clip-1", target)
    words = [Word(0.0, 0.5, "hello"), Word(0.5, 1.0, "world")]
    await repository.save_transcript("clip-1", words_to_json(words))
    source = tmp_path / "downloads" / "clip-1" / "source.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"fake video")
    return repository


def write_sidecar(tmp_path: Path, payload: dict[str, object]) -> Path:
    root = tmp_path / "dubbing"
    target = root / "clip-1"
    target.mkdir(parents=True, exist_ok=True)
    (target / "dubbing.json").write_text(json.dumps(payload), encoding="utf-8")
    return root


def make_step(repository: ClipRepository, tmp_path: Path, cache_root: Path) -> RenderStep:
    from shorteditor.core.config import RenderConfig

    return RenderStep(
        repository,
        FakeRenderer(),  # type: ignore[arg-type]
        RenderConfig(directory=str(tmp_path / "rendered")),
        SubtitlesConfig(mode="karaoke"),
        downloads_directory=tmp_path / "downloads",
        dubbing_cache_root=cache_root,
    )


@pytest.mark.asyncio
async def test_dubbed_clip_renders_plain_lines_from_spoken_text(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path)
    cache_root = write_sidecar(
        tmp_path,
        block([(0.0, 1.0, "привет мир"), (1.0, 2.0, "как дела")]),
    )

    await make_step(repository, tmp_path, cache_root)("clip-1")

    ass = (tmp_path / "rendered" / "clip-1" / "v1" / ASS_FILENAME).read_text(encoding="utf-8")
    assert "\\k" not in ass  # karaoke is off for dubbing even though config asks for it
    assert "привет мир" in ass
    assert "как дела" in ass
    assert "hello" not in ass
    # D-069: dubbed text is larger, boxed and sits inside the picture.
    assert "Style: Default,Roboto Medium,56" in ass
    assert ",3,12,0,5," in ass
    assert "\\pos(540,1362)" not in ass
    assert await repository.get_status("clip-1") is ClipStatus.SENT_FOR_REVIEW


def test_dubbed_lines_do_not_leave_an_orphan_tail() -> None:
    lines = dub_subtitle_lines(
        block([(0.0, 5.0, "Пойдемте, я не буду отвлекаться и я не найду копов.")]),
        SubtitlesConfig(max_chars_per_line=32, max_words_per_line=8),
    )

    assert [line.text for line in lines] == [
        "Пойдемте, я не буду",
        "отвлекаться и я не найду копов.",
    ]
    assert all(len(line.text) >= 8 for line in lines)


def test_line_break_does_not_strand_a_pronoun() -> None:
    """«…да пошёл | ты» reads as two thoughts; the DP must break after «ты»."""
    lines = dub_subtitle_lines(
        block(
            [
                (
                    0.0,
                    8.0,
                    (
                        "Я надеру тебе задницу, сука, я же по-хорошему, да пошёл ты, "
                        "и снова пошёл ты, и снова пошёл ты, дай мне мои деньги!"
                    ),
                )
            ]
        ),
        SubtitlesConfig(max_chars_per_line=35, max_words_per_line=9),
    )

    texts = [line.text for line in lines]
    assert not any(text.startswith("ты") for text in texts[1:]), texts
    assert "да пошёл ты," in texts[1]


@pytest.mark.asyncio
async def test_russian_clip_keeps_karaoke(tmp_path: Path) -> None:
    repository = await prepare_clip(tmp_path)

    await make_step(repository, tmp_path, tmp_path / "empty-dubbing")("clip-1")

    ass = (tmp_path / "rendered" / "clip-1" / "v1" / ASS_FILENAME).read_text(encoding="utf-8")
    assert "\\k" in ass
    assert "hello" in ass.lower()
