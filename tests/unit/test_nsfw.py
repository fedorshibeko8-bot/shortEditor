from __future__ import annotations

import pytest

from shorteditor.core.config import SexualFilterConfig
from shorteditor.parser.nsfw import (
    OnnxSexualChecker,
    SexualVerdict,
    sexual_score,
    softmax,
    verdict_from_score,
)


def config(**overrides: object) -> SexualFilterConfig:
    values: dict[str, object] = {
        "enabled": True,
        "block_threshold": 0.6,
        "review_threshold": 0.3,
    }
    values.update(overrides)
    return SexualFilterConfig(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("score", "expected"),
    [
        (0.0, SexualVerdict.SAFE),
        (0.29, SexualVerdict.SAFE),
        (0.3, SexualVerdict.REVIEW),
        (0.59, SexualVerdict.REVIEW),
        (0.6, SexualVerdict.BLOCKED),
        (0.99, SexualVerdict.BLOCKED),
    ],
)
def test_verdict_thresholds_are_inclusive(score: float, expected: SexualVerdict) -> None:
    assert verdict_from_score(score, config()) is expected


def test_sexual_score_sums_five_class_head() -> None:
    # порядок nsfw_model: drawings, hentai, neutral, porn, sexy
    probabilities = [0.05, 0.10, 0.55, 0.20, 0.10]

    assert sexual_score(probabilities) == pytest.approx(0.40)


def test_sexual_score_uses_last_class_for_binary_head() -> None:
    assert sexual_score([0.9, 0.1]) == pytest.approx(0.1)
    assert sexual_score([0.2, 0.8]) == pytest.approx(0.8)
    assert sexual_score([]) == 0.0


def test_softmax_normalises_logits() -> None:
    probabilities = softmax([1.0, 2.0, 3.0])

    assert sum(probabilities) == pytest.approx(1.0)
    assert probabilities == sorted(probabilities)
    assert softmax([]) == []


def test_disabled_checker_reports_unavailable_and_skips() -> None:
    checker = OnnxSexualChecker(config(enabled=False))

    assert checker.available is False
    assert checker.check is not None


@pytest.mark.asyncio
async def test_disabled_checker_returns_none() -> None:
    checker = OnnxSexualChecker(config(enabled=False))

    assert await checker.check("https://example.test/thumb.jpg") is None


@pytest.mark.asyncio
async def test_missing_model_file_degrades_to_no_check(tmp_path) -> None:
    checker = OnnxSexualChecker(config(model_path=str(tmp_path / "absent.onnx")))

    assert checker.available is False
    assert await checker.check("https://example.test/thumb.jpg") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("score", "expected"),
    [
        (0.1, SexualVerdict.SAFE),
        (0.45, SexualVerdict.REVIEW),
        (0.85, SexualVerdict.BLOCKED),
    ],
)
async def test_checker_maps_model_score_to_verdict(
    monkeypatch: pytest.MonkeyPatch,
    score: float,
    expected: SexualVerdict,
) -> None:
    checker = OnnxSexualChecker(config(), session=object())

    async def fake_download(_url: str) -> bytes:
        return b"image-bytes"

    monkeypatch.setattr(checker, "_download", fake_download)
    monkeypatch.setattr(checker, "_score", lambda _payload: score)

    assert await checker.check("https://example.test/thumb.jpg") is expected


@pytest.mark.asyncio
async def test_checker_returns_none_when_thumbnail_cannot_be_fetched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checker = OnnxSexualChecker(config(), session=object())

    async def failing_download(_url: str) -> None:
        return None

    monkeypatch.setattr(checker, "_download", failing_download)

    assert await checker.check("https://example.test/thumb.jpg") is None


def test_thresholds_must_be_ordered() -> None:
    with pytest.raises(ValueError, match="review_threshold"):
        SexualFilterConfig(review_threshold=0.7, block_threshold=0.5)
