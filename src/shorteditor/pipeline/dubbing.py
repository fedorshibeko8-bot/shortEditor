"""DUBBING step: translate → synthesize → fit → assemble `dub.m4a` (SPEC-DUBBING §7).

Every segment keeps Whisper's `start`/`end`. TTS audio is sped up within
`atempo 0.85–1.15`, then the text is shortened (at most twice) when it still
does not fit; the resulting Russian text is stored in `dubbing.json` so S6-06
can render exactly the words that were spoken.
"""

from __future__ import annotations

import json
import logging
import shutil
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from itertools import pairwise
from pathlib import Path
from typing import Protocol

from shorteditor.core.config import DubbingConfig, SubtitlesConfig
from shorteditor.core.statuses import ClipStatus
from shorteditor.pipeline.download import CommandRunner, run_command
from shorteditor.pipeline.mixing import DubMixer
from shorteditor.pipeline.subtitles import lines_from_segments
from shorteditor.pipeline.text import SubtitleLine
from shorteditor.pipeline.transcribe import Word, words_from_json
from shorteditor.pipeline.translation import TranscriptSegment, TranslatedSegment, Translator
from shorteditor.pipeline.tts import SynthesizedAudio, probe_duration
from shorteditor.storage.repository import ClipRepository, DubRecord

logger = logging.getLogger(__name__)

DUBBING_CACHE_ROOT = "data/dubbing"
DUB_FILENAME = "dub.m4a"
DUBBING_META_FILENAME = "dubbing.json"
DUBBING_SIDECAR_FILENAME = "dubbing_meta.json"
FILLERS = frozenset({"ну", "типа", "значит", "как бы"})


class DubError(RuntimeError):
    """The Russian dub track could not be assembled."""


@dataclass(frozen=True, slots=True)
class DubbedSegment:
    start: float
    end: float
    text: str
    source_text: str
    path: str
    duration_sec: float
    atempo: float
    provider: str
    voice: str

    def as_meta(self) -> dict[str, object]:
        return asdict(self)


class _TtsLike(Protocol):
    async def synthesize(
        self,
        text: str,
        *,
        gender: str = "male",
        language: str | None = None,
        speed: float | None = None,
        voice: str | None = None,
    ) -> tuple[SynthesizedAudio, str, str]: ...

    def detect_gender(self, channel_login: str, audio_paths: Sequence[Path]) -> object: ...


def segments_from_words(
    words: Sequence[Word],
    *,
    max_chars: int = 80,
    max_seconds: float = 6.0,
) -> list[TranscriptSegment]:
    """Group Whisper words into translation slots, splitting on original pauses."""
    result: list[TranscriptSegment] = []
    current: list[Word] = []
    for word in words:
        text = word.text.strip()
        if not text:
            continue
        if current:
            too_long = len(" ".join(item.text for item in current)) + len(text) > max_chars
            too_wide = word.end - current[0].start > max_seconds
            gap = word.start - current[-1].end > 0.35
            if word.pause_before or gap or too_long or too_wide:
                result.append(
                    TranscriptSegment(
                        current[0].start,
                        current[-1].end,
                        " ".join(item.text for item in current),
                    )
                )
                current = []
        current.append(Word(word.start, word.end, text, word.pause_before))
    if current:
        result.append(
            TranscriptSegment(
                current[0].start,
                current[-1].end,
                " ".join(item.text for item in current),
            )
        )
    return result


def shorten_text(text: str, max_chars: int) -> str:
    """Remove fillers first, then cut on a word boundary; never invent text."""
    tokens = text.split()
    kept: list[str] = []
    index = 0
    while index < len(tokens):
        pair = " ".join(tokens[index : index + 2])
        if pair in FILLERS:
            index += 2
            continue
        if tokens[index] in FILLERS:
            index += 1
            continue
        kept.append(tokens[index])
        index += 1
    normalized = " ".join(kept)
    if len(normalized) <= max_chars:
        return normalized
    words = normalized.split()
    shortened: list[str] = []
    for word in words:
        if shortened and len(" ".join([*shortened, word])) > max_chars - 1:
            break
        shortened.append(word)
    return " ".join(shortened) + "…"


async def fit_duration(
    path: Path,
    slot_sec: float,
    config: DubbingConfig,
    destination: Path,
    *,
    runner: CommandRunner = run_command,
) -> tuple[Path, float]:
    """Speed a segment into its slot with `atempo`; never exceed 1.15/0.85.

    A segment that already fits its slot is passed through untouched only when it
    is already PCM WAV: edge-tts writes MP3, and copying MP3 bytes into the
    documented `seg_0001.wav` name would make the extension lie. In that case the
    file is re-encoded once with no `atempo` at all.
    """
    current = await probe_duration(path, config.tts, runner)
    if slot_sec <= 0:
        raise DubError("segment slot must be positive")
    rate = min(config.tts.max_atempo, max(config.tts.min_atempo, current / slot_sec))
    fits = abs(rate - 1.0) < 0.01
    if fits and path.suffix.lower() == ".wav":
        return path, 1.0
    destination.parent.mkdir(parents=True, exist_ok=True)
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(path)]
    if not fits:
        args.extend(["-af", f"atempo={rate:.4f}"])
    args.extend(["-ar", str(config.tts.sample_rate), str(destination)])
    result = await runner(args, config.tts.timeout_seconds)
    if result.returncode != 0:
        raise DubError(f"atempo failed for {path.name}: {result.stderr.strip()[:200]}")
    return destination, rate


def assemble_command(
    segments: Sequence[DubbedSegment],
    clip_duration_sec: float,
    output: Path,
    sample_rate: int = 48000,
) -> list[str]:
    """Place each fitted segment at its Whisper start, padding the gaps."""
    if not segments:
        raise DubError("no segments to assemble")
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    for segment in segments:
        args.extend(["-i", segment.path])
    filters: list[str] = []
    labels: list[str] = []
    for index, segment in enumerate(segments):
        slot = max(0.0, min(segment.end, clip_duration_sec) - segment.start)
        delay = round(segment.start * 1000)
        filters.append(
            f"[{index}:a]aresample={sample_rate},apad=whole_dur={slot:.3f},"
            f"atrim=0:{slot:.3f},adelay={delay}|{delay}[s{index}]"
        )
        labels.append(f"[s{index}]")
    filters.append(
        f"{''.join(labels)}amix=inputs={len(segments)}:duration=longest:"
        "dropout_transition=0:normalize=0[out]"
    )
    args.extend(
        [
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[out]",
            "-t",
            f"{clip_duration_sec:.3f}",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            str(sample_rate),
            str(output),
        ]
    )
    return args


async def assemble_dub(
    segments: Sequence[DubbedSegment],
    clip_duration_sec: float,
    output: Path,
    config: DubbingConfig,
    *,
    runner: CommandRunner = run_command,
) -> Path:
    output.parent.mkdir(parents=True, exist_ok=True)
    result = await runner(
        assemble_command(segments, clip_duration_sec, output, config.tts.sample_rate),
        config.tts.timeout_seconds,
    )
    if result.returncode != 0:
        raise DubError(f"dub assembly failed: {result.stderr.strip()[:300]}")
    if not output.is_file() or output.stat().st_size <= 44:
        raise DubError(f"dub assembly produced no audio at {output}")
    return output


def load_dubbing_meta(
    clip_id: str, cache_root: str | Path = DUBBING_CACHE_ROOT
) -> dict[str, object] | None:
    """The block RenderStep merges into `meta.json` (schema_version 2).

    `dubbing_meta.json` is the sidecar; `dubbing.json` is the documented cache
    artifact with the same payload and is accepted as a fallback.
    """
    root = Path(cache_root) / clip_id
    payload: object = None
    for name in (DUBBING_SIDECAR_FILENAME, DUBBING_META_FILENAME):
        path = root / name
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        if isinstance(payload, dict):
            return payload
    return None


def dub_subtitle_lines(block: Mapping[str, object], config: SubtitlesConfig) -> list[SubtitleLine]:
    """Subtitle lines built from the *spoken* Russian text, never from Whisper.

    The invariant from D-059: subtitles and TTS must match word for word, so
    the text comes from `dubbing.json` (`segments[].text`), while the timings
    stay the Whisper ones stored next to it.
    """
    segments: list[tuple[float, float, str]] = []
    raw = block.get("segments")
    if isinstance(raw, Sequence):
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            try:
                start = float(item["start"])
                end = float(item["end"])
            except (KeyError, TypeError, ValueError):
                continue
            text = str(item.get("text") or "").strip()
            if text:
                segments.append((start, end, text))
    return lines_from_segments(
        segments,
        max_chars_per_line=config.max_chars_per_line,
        max_words_per_line=config.max_words_per_line,
        max_word_seconds=config.max_word_seconds,
        pause_gap_seconds=config.pause_gap_seconds,
    )


def drift_ms(segments: Sequence[DubbedSegment]) -> int:
    """Overflow beyond each Whisper slot, in milliseconds.

    A segment shorter than its slot is padded with silence by design, so it is
    not drift; only audio that runs past `end` is (SPEC-DUBBING §6.3).
    """
    return round(
        max(
            (max(0.0, item.duration_sec - (item.end - item.start)) for item in segments),
            default=0.0,
        )
        * 1000
    )


class DubStep:
    """Worker step: `dubbing` → Russian audio track → `rendering`."""

    def __init__(
        self,
        repository: ClipRepository,
        translator: Translator,
        tts_factory: Callable[[str], _TtsLike],
        config: DubbingConfig,
        *,
        cache_root: str | Path = DUBBING_CACHE_ROOT,
        downloads_directory: str | Path = "data/downloads",
        audio_directory: str | Path = "data/audio",
        runner: CommandRunner = run_command,
    ) -> None:
        self.repository = repository
        self.translator = translator
        self.tts_factory = tts_factory
        self.config = config
        self.cache_root = Path(cache_root)
        self.downloads_directory = Path(downloads_directory)
        self.audio_directory = Path(audio_directory)
        self._runner = runner

    async def __call__(self, clip_id: str) -> None:
        started = time.monotonic()
        clip = await self.repository.get_clip(clip_id)
        if clip is None:
            raise DubError(f"clip {clip_id} not found")
        if clip.status is not ClipStatus.DUBBING:
            raise DubError(f"clip {clip_id} is in {clip.status.value}, expected dubbing")
        stored = await self.repository.load_transcript(clip_id)
        if stored is None:
            raise DubError(f"clip {clip_id} has no stored transcript")
        words = words_from_json(stored)
        segments = segments_from_words(words)
        if not segments:
            raise DubError(f"clip {clip_id} has an empty transcript")

        source_language = (clip.language or "").casefold().split("-", 1)[0]
        if source_language != self.config.target_language:
            translated = await self.translator.translate(
                segments,
                source_language=source_language or self.config.source_languages[0],
                target_language=self.config.target_language,
                glossary=self.config.glossary,
                clip_id=clip_id,
            )
        else:
            translated = [
                TranslatedSegment(item.start, item.end, item.text, item.text) for item in segments
            ]

        tts = self.tts_factory(clip_id)
        decision = tts.detect_gender(
            clip.channel_login or "",
            [self.audio_directory / clip_id / "audio.wav"],
        )
        workdir = self.cache_root / clip_id
        workdir.mkdir(parents=True, exist_ok=True)
        fitted: list[DubbedSegment] = []
        shortenings = 0
        for index, segment in enumerate(translated):
            audio, provider, voice = await tts.synthesize(segment.text, gender=decision.gender)
            slot = max(0.2, segment.end - segment.start)
            path, atempo = await fit_duration(
                audio.path,
                slot,
                self.config,
                workdir / f"seg_{index + 1:04d}_tempo.wav",
                runner=self._runner,
            )
            duration = await probe_duration(path, self.config.tts, self._runner)
            text = segment.text
            for _ in range(2):
                if duration <= slot:
                    break
                candidate = shorten_text(text, max(12, int(len(text) * 0.75)))
                if candidate == text:
                    break
                # Do not carry `voice` into the retry: if the first attempt fell
                # back to the other provider, its voice ID is invalid here and
                # that provider would be rejected too. Each provider resolves
                # its own canonical voice from config.
                audio, provider, voice = await tts.synthesize(candidate, gender=decision.gender)
                path, tempo = await fit_duration(
                    audio.path,
                    slot,
                    self.config,
                    workdir / f"seg_{index + 1:04d}_short_{shortenings}.wav",
                    runner=self._runner,
                )
                atempo = tempo
                duration = await probe_duration(path, self.config.tts, self._runner)
                text = candidate
                shortenings += 1
            # Spec cache layout: stable seg_0001.wav names; keep the hashed TTS
            # cache file intact so a revision can reuse the unchanged segment.
            segment_path = workdir / f"seg_{index + 1:04d}.wav"
            if path != segment_path:
                shutil.copyfile(path, segment_path)
            fitted.append(
                DubbedSegment(
                    start=segment.start,
                    end=segment.end,
                    text=text,
                    source_text=segment.source_text,
                    path=str(segment_path),
                    duration_sec=round(duration, 3),
                    atempo=round(atempo, 4),
                    provider=provider,
                    voice=voice,
                )
            )

        source = self.downloads_directory / clip_id / "source.mp4"
        clip_duration = await self._clip_duration(source, translated)
        audio_path = await assemble_dub(
            fitted, clip_duration, workdir / DUB_FILENAME, self.config, runner=self._runner
        )
        mixed_path, mix_report = await DubMixer(
            self.config.audio, runner=self._runner, timeout=self.config.tts.timeout_seconds
        ).mix(source, audio_path, workdir / "mixed.wav")
        gaps = [
            following.start - (item.start + min(item.duration_sec, item.end - item.start))
            for item, following in pairwise(fitted)
        ]
        if any(gap < -0.001 for gap in gaps):
            raise DubError("dub segments overlap; refusing to publish the track")
        # Drift is overflow only: a segment shorter than its slot is padded with
        # silence by design, so it must not count as drift (SPEC-DUBBING §6.3).
        max_drift_ms = drift_ms(fitted)
        if max_drift_ms > 300:
            logger.warning(
                "dubbing_drift_above_budget",
                extra={
                    "event": "dubbing_drift_above_budget",
                    "stage": "dubbing",
                    "clip_id": clip_id,
                    "max_drift_ms": max_drift_ms,
                },
            )
        block: dict[str, object] = {
            "source_language": source_language,
            "target_language": self.config.target_language,
            "provider": fitted[0].provider,
            "voice": fitted[0].voice,
            "voice_gender": decision.gender,
            "voice_f0_hz": None if decision.f0_hz is None else round(decision.f0_hz, 1),
            "duck_mode": mix_report.duck_mode,
            "duck_db": self.config.audio.duck_db,
            "mix": mix_report.as_meta(),
            "mix_path": str(mixed_path),
            "atempo_range": [self.config.tts.min_atempo, self.config.tts.max_atempo],
            "shortenings": shortenings,
            "max_drift_ms": max_drift_ms,
            "overlaps": False,
            "audio_path": str(audio_path),
            "segments": [item.as_meta() for item in fitted],
        }
        (workdir / DUBBING_META_FILENAME).write_text(
            json.dumps(block, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (workdir / DUBBING_SIDECAR_FILENAME).write_text(
            json.dumps(block, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        version = await self.repository.next_dub_version(clip_id)
        await self.repository.save_dub(
            DubRecord(
                clip_id=clip_id,
                version=version,
                status="done",
                source_language=source_language,
                target_language=self.config.target_language,
                tts_provider=fitted[0].provider,
                voice=fitted[0].voice,
                voice_gender=decision.gender,
                translation_path=str(workdir / "translation.json"),
                audio_path=str(audio_path),
                metrics_json=json.dumps(
                    {
                        "shortenings": shortenings,
                        "max_drift_ms": max_drift_ms,
                        "duck_mode": mix_report.duck_mode,
                        "segments": len(fitted),
                        "duration_ms": round((time.monotonic() - started) * 1000),
                    }
                ),
            )
        )
        await self.repository.transition(clip_id, ClipStatus.RENDERING)
        logger.info(
            "dubbing_done",
            extra={
                "event": "dubbing_done",
                "stage": "dubbing",
                "clip_id": clip_id,
                "segments": len(fitted),
                "shortenings": shortenings,
                "duration_ms": round((time.monotonic() - started) * 1000),
            },
        )

    async def _clip_duration(self, source: Path, segments: Sequence[TranslatedSegment]) -> float:
        if source.is_file():
            try:
                return await probe_duration(source, self.config.tts, self._runner)
            except DubError:
                logger.warning("dubbing_source_duration_failed", extra={"path": str(source)})
        # Last resort: the end of speech plus a short tail, never past the clip.
        return max((item.end for item in segments), default=0.0) + 0.5
