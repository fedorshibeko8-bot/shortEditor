"""EN→RU segment translation with glossary, cache and retries (SPEC-DUBBING §5).

Таймкоды приходят из Whisper и никогда не меняются переводчиком. Текст каждого
сегмента переводится отдельно: так сохраняются паузы исходника и порядок слов
внутри слота. Модель CTranslate2 грузится лениво — только при первом переводе.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

from shorteditor.core.config import DubbingConfig, DubbingTranslationConfig

logger = logging.getLogger(__name__)


class TranslationError(RuntimeError):
    """Translation failed after all attempts; S6-04 decides on the fallback."""


@dataclass(frozen=True, slots=True)
class TranscriptSegment:
    start: float
    end: float
    text: str


@dataclass(frozen=True, slots=True)
class TranslatedSegment:
    start: float
    end: float
    text: str
    source_text: str


class TextTranslationBackend(Protocol):
    """One batch of texts. Implementations may be local models or API clients."""

    @property
    def model_name(self) -> str: ...

    async def translate_batch(
        self,
        texts: Sequence[str],
        *,
        source_language: str,
        target_language: str,
    ) -> list[str]: ...


class Translator(Protocol):
    async def translate(
        self,
        segments: Sequence[TranscriptSegment],
        *,
        source_language: str,
        target_language: str = "ru",
        glossary: Mapping[str, str] | None = None,
        max_chars: int | None = None,
        clip_id: str | None = None,
    ) -> list[TranslatedSegment]: ...


def glossary_version(glossary: Mapping[str, str] | None) -> str:
    """Стабильная версия глоссария для ключа кэша (порядок ключей не важен)."""

    payload = json.dumps(dict(sorted((glossary or {}).items())), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def apply_glossary(text: str, glossary: Mapping[str, str] | None) -> str:
    """Меняем только явные термины, не трогая остальной текст.

    Ключи ищутся по границам слов и без учёта регистра; самый длинный
    термин применяется первым, чтобы `no scope` не съедалось как `scope`.
    Мат и сленг, которых нет в глоссарии, остаются как есть.
    """

    if not glossary:
        return text
    result = text
    for source, target in sorted(glossary.items(), key=lambda item: -len(item[0])):
        if not source.strip():
            continue
        pattern = re.compile(r"(?<!\w)" + re.escape(source) + r"(?!\w)", re.IGNORECASE)
        result = pattern.sub(target, result)
    return result


MODEL_EOS = "</s>"


def ct2_model_path(configured: str) -> Path:
    """Resolve the configured model to a local CTranslate2 directory.

    `ctranslate2.Translator` does not download Hugging Face repo IDs: the
    upstream `Helsinki-NLP/opus-mt-en-ru` repo contains PyTorch weights, not
    `model.bin`. ``scripts/prepare_translation_model.py`` converts it once into
    ``data/models/<repo-name>-ct2``.
    """
    direct = Path(configured)
    if (direct / "model.bin").is_file() and (direct / "source.spm").is_file():
        return direct
    candidate = Path("data/models") / f"{Path(configured).name}-ct2"
    if (candidate / "model.bin").is_file() and (candidate / "source.spm").is_file():
        return candidate
    raise TranslationError(
        f"CT2 model {configured!r} is not available locally; "
        "run scripts/prepare_translation_model.py first"
    )


def source_pieces(processor: object, text: str) -> list[str]:
    """SentencePiece tokens plus the EOS Marian was trained with.

    The previous `tokenizers.Tokenizer` added EOS via its post-processor.
    SentencePiece does not: without the trailing `</s>` CT2 falls into a
    repetition loop and emits things like «Ал здрав Ал Ал Ал...».
    """
    encoded = processor.encode(text, out_type=str)  # type: ignore[attr-defined]
    return list(encoded) + [MODEL_EOS]


class Ct2TextTranslator:
    """Helsinki-NLP/opus-mt-en-ru in CTranslate2 int8; imported only when used."""

    def __init__(self, config: DubbingTranslationConfig) -> None:
        self.config = config
        self._translator: object | None = None
        self._source: object | None = None
        self._target: object | None = None

    @property
    def model_name(self) -> str:
        return self.config.model

    def _load(self) -> None:
        if self._translator is not None:
            return
        try:
            import ctranslate2
            import sentencepiece
        except ImportError as exc:  # pragma: no cover - depends on optional extras
            raise TranslationError(
                "local translation needs ctranslate2 and sentencepiece (pip install .[dubbing])"
            ) from exc
        model_dir = ct2_model_path(self.config.model)
        self._translator = ctranslate2.Translator(
            str(model_dir), device="cpu", compute_type=self.config.compute_type
        )
        self._source = sentencepiece.SentencePieceProcessor(
            model_file=str(model_dir / "source.spm")
        )
        self._target = sentencepiece.SentencePieceProcessor(
            model_file=str(model_dir / "target.spm")
        )

    def _translate_sync(self, texts: Sequence[str]) -> list[str]:
        self._load()
        assert (
            self._source is not None and self._target is not None and self._translator is not None
        )
        tokenized = [source_pieces(self._source, text) for text in texts]
        results = self._translator.translate_batch(
            tokenized,
            max_batch_size=8,
            beam_size=1,
        )
        return [self._target.decode(result.hypotheses[0]) for result in results]

    async def translate_batch(
        self,
        texts: Sequence[str],
        *,
        source_language: str,
        target_language: str,
    ) -> list[str]:
        if source_language != "en" or target_language != "ru":
            raise TranslationError(
                f"unsupported translation pair {source_language}→{target_language}: "
                "only en→ru is bundled in v1"
            )
        return await asyncio.to_thread(self._translate_sync, texts)


class TranslationService:
    """Glossary + cache + retries around a replaceable text backend."""

    def __init__(
        self,
        config: DubbingConfig,
        backend: TextTranslationBackend | None = None,
        *,
        cache_dir: str | Path = "data/dubbing",
        attempts: int | None = None,
        sleep: object = asyncio.sleep,
    ) -> None:
        self.config = config
        self.backend = backend or Ct2TextTranslator(config.translation)
        self.cache_dir = Path(cache_dir)
        self.attempts = attempts if attempts is not None else config.retries
        self._sleep = sleep

    def _cache_path(self, clip_id: str) -> Path:
        return self.cache_dir / clip_id / "translation.json"

    def _cache_key(
        self,
        segments: Sequence[TranscriptSegment],
        *,
        clip_id: str,
        source_language: str,
        target_language: str,
        glossary: Mapping[str, str] | None,
    ) -> str:
        joined = "\x1f".join(segment.text for segment in segments)
        raw = "\x1e".join(
            (
                clip_id,
                source_language,
                target_language,
                joined,
                glossary_version(glossary),
                self.backend.model_name,
            )
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _read_cache(self, clip_id: str, key: str) -> list[TranslatedSegment] | None:
        path = self._cache_path(clip_id)
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload.get("key") != key:
                return None
            return [TranslatedSegment(**item) for item in payload["segments"]]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning(
                "translation_cache_invalid",
                extra={"event": "translation_cache_invalid", "clip_id": clip_id, "error": str(exc)},
            )
            return None

    def _write_cache(self, clip_id: str, key: str, segments: Sequence[TranslatedSegment]) -> None:
        path = self._cache_path(clip_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "key": key,
            "model": self.backend.model_name,
            "segments": [asdict(item) for item in segments],
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    async def translate(
        self,
        segments: Sequence[TranscriptSegment],
        *,
        source_language: str,
        target_language: str = "ru",
        glossary: Mapping[str, str] | None = None,
        max_chars: int | None = None,
        clip_id: str | None = None,
    ) -> list[TranslatedSegment]:
        started = time.monotonic()
        chars = sum(len(segment.text) for segment in segments)
        logger.info(
            "translation_started",
            extra={
                "event": "translation_started",
                "stage": "dubbing",
                "clip_id": clip_id,
                "segments": len(segments),
                "chars": chars,
            },
        )
        if not segments:
            return []

        key = (
            self._cache_key(
                segments,
                clip_id=clip_id,
                source_language=source_language,
                target_language=target_language,
                glossary=glossary,
            )
            if clip_id
            else ""
        )
        if clip_id:
            cached = self._read_cache(clip_id, key)
            if cached is not None:
                logger.info(
                    "translation_done",
                    extra={
                        "event": "translation_done",
                        "stage": "dubbing",
                        "clip_id": clip_id,
                        "segments": len(cached),
                        "chars": chars,
                        "cached": True,
                        "duration_ms": round((time.monotonic() - started) * 1000),
                    },
                )
                return cached

        prepared = [apply_glossary(segment.text, glossary) for segment in segments]
        translated: list[str] | None = None
        last_error: Exception | None = None
        for attempt in range(1, self.attempts + 1):
            try:
                translated = await asyncio.wait_for(
                    self.backend.translate_batch(
                        prepared,
                        source_language=source_language,
                        target_language=target_language,
                    ),
                    timeout=self.config.translation.timeout_seconds,
                )
                break
            except Exception as exc:  # noqa: BLE001 - retry any backend failure, including timeouts
                last_error = exc
                logger.warning(
                    "translation_failed_attempt",
                    extra={
                        "event": "translation_failed_attempt",
                        "stage": "dubbing",
                        "clip_id": clip_id,
                        "attempt": attempt,
                        "error": str(exc) or exc.__class__.__name__,
                    },
                )
                if attempt < self.attempts:
                    await self._sleep(0.1 * attempt)
        if translated is None or len(translated) != len(segments):
            error = TranslationError(
                f"translation failed after {self.attempts} attempts: "
                f"{last_error or 'wrong number of segments'}"
            )
            logger.error(
                "translation_failed",
                extra={
                    "event": "translation_failed",
                    "stage": "dubbing",
                    "clip_id": clip_id,
                    "segments": len(segments),
                    "chars": chars,
                    "error": str(error),
                    "duration_ms": round((time.monotonic() - started) * 1000),
                },
            )
            raise error

        # Постобработка глоссария: модель могла перевести термин не так.
        result = [
            TranslatedSegment(
                start=segment.start,
                end=segment.end,
                text=apply_glossary(text, glossary),
                source_text=segment.text,
            )
            for segment, text in zip(segments, translated, strict=True)
        ]
        if max_chars is not None:
            # Сокращение текста делается в S6-06 вместе с TTS: здесь только фиксируем,
            # что сегмент не влезает, чтобы не растягивать таймкоды молча.
            for index, segment in enumerate(result):
                if len(segment.text) > max_chars:
                    logger.warning(
                        "translation_segment_too_long",
                        extra={
                            "event": "translation_segment_too_long",
                            "stage": "dubbing",
                            "clip_id": clip_id,
                            "segment": index,
                            "chars": len(segment.text),
                            "max_chars": max_chars,
                        },
                    )
        if clip_id:
            self._write_cache(clip_id, key, result)
        logger.info(
            "translation_done",
            extra={
                "event": "translation_done",
                "stage": "dubbing",
                "clip_id": clip_id,
                "segments": len(result),
                "chars": chars,
                "cached": False,
                "duration_ms": round((time.monotonic() - started) * 1000),
            },
        )
        return result
