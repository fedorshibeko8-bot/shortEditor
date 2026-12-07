from __future__ import annotations

import asyncio
from dataclasses import asdict
from pathlib import Path

import pytest

from shorteditor.core.config import AppConfig, DubbingConfig
from shorteditor.pipeline.translation import (
    Ct2TextTranslator,
    TranscriptSegment,
    TranslatedSegment,
    TranslationError,
    TranslationService,
    apply_glossary,
    ct2_model_path,
    glossary_version,
    source_pieces,
)

SEGMENTS = [
    TranscriptSegment(0.0, 1.2, "what a clutch, no scope"),
    TranscriptSegment(1.2, 2.4, "GG guys, that was insane"),
]


class StubBackend:
    def __init__(self, *, replies: list[str] | None = None, fail: int = 0) -> None:
        self.replies = replies
        self.fail = fail
        self.calls = 0
        self.received: list[str] = []

    @property
    def model_name(self) -> str:
        return "stub-model"

    async def translate_batch(
        self,
        texts: list[str],
        *,
        source_language: str,
        target_language: str,
    ) -> list[str]:
        self.calls += 1
        self.received = list(texts)
        if self.calls <= self.fail:
            raise RuntimeError("backend is down")
        if self.replies is not None:
            return list(self.replies)
        return [f"ПЕРЕВОД:{text}" for text in texts]


def config(**overrides: object) -> DubbingConfig:
    return AppConfig().dubbing.model_copy(update=overrides)


@pytest.mark.asyncio
async def test_translation_keeps_timecodes_and_segment_count(tmp_path: Path) -> None:
    service = TranslationService(config(), StubBackend(), cache_dir=tmp_path)

    result = await service.translate(
        SEGMENTS, source_language="en", target_language="ru", clip_id="clip-1"
    )

    assert len(result) == len(SEGMENTS)
    assert [(item.start, item.end) for item in result] == [
        (item.start, item.end) for item in SEGMENTS
    ]
    assert [item.source_text for item in result] == [item.text for item in SEGMENTS]
    assert result[0].text.startswith("ПЕРЕВОД:")


@pytest.mark.asyncio
async def test_cache_hit_does_not_call_the_backend(tmp_path: Path) -> None:
    backend = StubBackend()
    service = TranslationService(config(), backend, cache_dir=tmp_path)

    first = await service.translate(SEGMENTS, source_language="en", clip_id="clip-1")
    second = await service.translate(SEGMENTS, source_language="en", clip_id="clip-1")

    assert backend.calls == 1
    assert first == second
    assert (tmp_path / "clip-1" / "translation.json").is_file()


@pytest.mark.asyncio
async def test_glossary_version_changes_the_cache_key(tmp_path: Path) -> None:
    backend = StubBackend()
    service = TranslationService(config(), backend, cache_dir=tmp_path)

    await service.translate(
        SEGMENTS, source_language="en", clip_id="clip-1", glossary={"GTA": "ГТА"}
    )
    await service.translate(
        SEGMENTS, source_language="en", clip_id="clip-1", glossary={"GTA": "GTA 6"}
    )

    assert backend.calls == 2
    assert glossary_version({"GTA": "ГТА"}) != glossary_version({"GTA": "GTA 6"})


def test_glossary_keeps_profanity_and_matches_longest_terms_first() -> None:
    glossary = {"no scope": "без прицела", "GG": "ГГ", "clutch": "клатч"}

    text = apply_glossary("NO SCOPE, clutch, GG and bullshit", glossary)

    assert "без прицела" in text
    assert "клатч" in text
    assert "ГГ" in text
    # Мата в глоссарии нет — переводчик его не смягчает и не вырезает.
    assert "bullshit" in text


@pytest.mark.asyncio
async def test_glossary_applied_before_and_after_translation(tmp_path: Path) -> None:
    # Модель вернула термин как есть — постобработка обязана привести его к глоссарию.
    backend = StubBackend(replies=["opus-mt оставил GTA как есть"])
    service = TranslationService(config(), backend, cache_dir=tmp_path)

    result = await service.translate(
        [TranscriptSegment(0.0, 1.0, "GTA and GG")],
        source_language="en",
        glossary={"GTA": "ГТА", "GG": "ГГ"},
    )

    assert backend.received == ["ГТА and ГГ"]
    assert "ГТА" in result[0].text
    assert result[0].source_text == "GTA and GG"


def test_attempts_default_comes_from_config() -> None:
    assert TranslationService(config(retries=5), StubBackend()).attempts == 5


@pytest.mark.asyncio
async def test_retries_then_succeeds(tmp_path: Path) -> None:
    async def no_sleep(_: float) -> None:
        return None

    backend = StubBackend(fail=2)
    service = TranslationService(config(), backend, cache_dir=tmp_path, sleep=no_sleep)

    result = await service.translate(SEGMENTS, source_language="en")

    assert len(result) == len(SEGMENTS)
    assert backend.calls == 3


@pytest.mark.asyncio
async def test_three_failures_raise_a_clear_error(tmp_path: Path) -> None:
    async def no_sleep(_: float) -> None:
        return None

    backend = StubBackend(fail=3)
    service = TranslationService(config(), backend, cache_dir=tmp_path, sleep=no_sleep)

    with pytest.raises(TranslationError, match="after 3 attempts"):
        await service.translate(SEGMENTS, source_language="en")


@pytest.mark.asyncio
async def test_timeout_is_counted_as_a_failed_attempt(tmp_path: Path) -> None:
    class SlowBackend(StubBackend):
        async def translate_batch(self, texts, **kwargs: object) -> list[str]:
            self.calls += 1
            await asyncio.sleep(1)
            return []

    cfg = config().model_copy(
        update={"translation": config().translation.model_copy(update={"timeout_seconds": 1})}
    )
    service = TranslationService(cfg, SlowBackend(), cache_dir=tmp_path)

    with pytest.raises(TranslationError, match="after 3 attempts"):
        await service.translate(SEGMENTS, source_language="en")


def test_ct2_backend_loads_the_model_lazily() -> None:
    backend = Ct2TextTranslator(AppConfig().dubbing.translation)

    assert backend._translator is None  # no ctranslate2 import in the constructor
    assert backend.model_name == "Helsinki-NLP/opus-mt-en-ru"


def test_translated_segment_shape() -> None:
    item = TranslatedSegment(0.0, 1.0, "Привет", "hello")
    assert asdict(item) == {
        "start": 0.0,
        "end": 1.0,
        "text": "Привет",
        "source_text": "hello",
    }


def test_source_pieces_append_marian_eos() -> None:
    class FakeSentencePiece:
        def encode(self, text: str, *, out_type: type) -> list[str]:
            assert out_type is str
            return ["▁Hello", "there"]

    # Without </s> CT2 loops: «Ал здрав Ал Ал Ал...» instead of «Привет, это тест.»
    assert source_pieces(FakeSentencePiece(), "Hello there") == ["▁Hello", "there", "</s>"]


def test_ct2_model_path_accepts_a_converted_directory(tmp_path: Path) -> None:
    model = tmp_path / "model"
    model.mkdir()
    (model / "model.bin").write_bytes(b"x")
    (model / "source.spm").write_bytes(b"x")

    assert ct2_model_path(str(model)) == model


def test_ct2_model_path_points_to_the_preparation_script(
    tmp_path: Path, monkeypatch: object
) -> None:
    monkeypatch.chdir(tmp_path)  # type: ignore[attr-defined]
    with pytest.raises(TranslationError, match="prepare_translation_model"):
        ct2_model_path("Helsinki-NLP/opus-mt-en-ru")
