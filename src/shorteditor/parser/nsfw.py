from __future__ import annotations

import asyncio
import io
import logging
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import aiohttp

from shorteditor.core.config import SexualFilterConfig

logger = logging.getLogger(__name__)

INPUT_SIZE = 224
# Порядок классов самой распространённой открытой модели (nsfw_model, GantMan).
FIVE_CLASS_NAMES = ("drawings", "hentai", "neutral", "porn", "sexy")
SEXUAL_CLASSES = frozenset({"hentai", "porn", "sexy"})
_IMAGENET_MEAN = (0.485, 0.456, 0.406)
_IMAGENET_STD = (0.229, 0.224, 0.225)


class SexualVerdict(str, Enum):
    """Outcome of a thumbnail check; `None` means the check did not run."""

    SAFE = "safe"
    REVIEW = "review"
    BLOCKED = "blocked"


@dataclass(frozen=True, slots=True)
class _Classes:
    """Class layout of the model output."""

    size: int

    @property
    def sexual_indices(self) -> tuple[int, ...]:
        if self.size == len(FIVE_CLASS_NAMES):
            return tuple(
                index
                for index, name in enumerate(FIVE_CLASS_NAMES)
                if name in SEXUAL_CLASSES
            )
        # Бинарная голова: [safe, nsfw].
        return (self.size - 1,)


def verdict_from_score(score: float, config: SexualFilterConfig) -> SexualVerdict:
    if score >= config.block_threshold:
        return SexualVerdict.BLOCKED
    if score >= config.review_threshold:
        return SexualVerdict.REVIEW
    return SexualVerdict.SAFE


def sexual_score(probabilities: list[float]) -> float:
    """Sum of the sexual class probabilities (0..1)."""
    if not probabilities:
        return 0.0
    classes = _Classes(len(probabilities))
    return sum(probabilities[index] for index in classes.sexual_indices)


class OnnxSexualChecker:
    """Local NSFW classifier: one thumbnail, no API calls, no GPU.

    Expects an ONNX model with a single `float32` input `[1, 3, 224, 224]`
    (ImageNet normalisation) and one output of 2 or 5 class logits. When the
    model or `onnxruntime` is missing the checker reports `None` and the clip
    passes: a missing model must not silently drop content.
    """

    def __init__(self, config: SexualFilterConfig, *, session: object | None = None) -> None:
        self.config = config
        self._session = session
        self._disabled_reason: str | None = None
        if not config.enabled:
            self._disabled_reason = "disabled"
        elif self._session is None:
            self._session = self._load_session(config.model_path)
            if self._session is None:
                self._disabled_reason = "model_unavailable"

    @property
    def available(self) -> bool:
        return self._session is not None

    def _load_session(self, model_path: str) -> object | None:
        path = Path(model_path)
        if not path.is_file():
            logger.warning(
                "sexual_filter_model_missing",
                extra={"event": "sexual_filter_model_missing", "path": str(path)},
            )
            return None
        try:
            import onnxruntime
        except ImportError:
            logger.warning(
                "sexual_filter_runtime_missing",
                extra={"event": "sexual_filter_runtime_missing"},
            )
            return None
        return onnxruntime.InferenceSession(str(path), providers=["CPUExecutionProvider"])

    async def check(self, image_url: str) -> SexualVerdict | None:
        if self._disabled_reason is not None or self._session is None:
            return None
        payload = await self._download(image_url)
        if payload is None:
            return None
        try:
            score = await asyncio.to_thread(self._score, payload)
        except Exception as exc:  # noqa: BLE001 - любая ошибка модели = пропуск
            logger.warning(
                "sexual_filter_failed",
                extra={"event": "sexual_filter_failed", "error": str(exc)},
            )
            return None
        return verdict_from_score(score, self.config)

    async def _download(self, image_url: str) -> bytes | None:
        timeout = aiohttp.ClientTimeout(total=self.config.timeout_seconds)
        try:
            async with (
                aiohttp.ClientSession(timeout=timeout) as session,
                session.get(image_url) as response,
            ):
                if response.status != 200:
                    return None
                return await response.read()
        except (aiohttp.ClientError, TimeoutError) as exc:
            logger.warning(
                "sexual_filter_download_failed",
                extra={"event": "sexual_filter_download_failed", "error": str(exc)},
            )
            return None

    def _score(self, payload: bytes) -> float:
        tensor = prepare_tensor(payload)
        outputs = self._session.run(None, {"input": tensor})  # type: ignore[attr-defined]
        logits = [float(value) for value in outputs[0][0]]
        return sexual_score(softmax(logits))


def prepare_tensor(payload: bytes) -> object:
    """Decode an image into a normalised `[1, 3, 224, 224]` float32 tensor."""
    import numpy as np
    from PIL import Image

    image = Image.open(io.BytesIO(payload)).convert("RGB").resize((INPUT_SIZE, INPUT_SIZE))
    array = np.asarray(image, dtype=np.float32) / 255.0
    array = (array - _IMAGENET_MEAN) / _IMAGENET_STD
    return np.transpose(array, (2, 0, 1))[np.newaxis, ...].astype(np.float32)


def softmax(logits: list[float]) -> list[float]:
    if not logits:
        return []
    largest = max(logits)
    exponents = [pow(2.718281828459045, value - largest) for value in logits]
    total = sum(exponents)
    return [value / total for value in exponents]
