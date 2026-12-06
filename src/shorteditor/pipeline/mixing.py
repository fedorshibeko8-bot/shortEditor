"""Dub mix: sidechain ducking + two-pass loudnorm (SPEC-DUBBING §6.4).

The original track is kept: it is ducked only while the Russian voice speaks,
so game sound and music stay intact in the gaps. If ffmpeg cannot build the
sidechain graph, a constant gain cut is used; if even that fails, the dub track
is published alone. A clip is never lost because of mixing.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from shorteditor.core.config import DubbingAudioConfig
from shorteditor.pipeline.download import CommandRunner, run_command

logger = logging.getLogger(__name__)

SECOND_PASS_KEYS = (
    "measured_I",
    "measured_TP",
    "measured_LRA",
    "measured_thresh",
    "offset",
)
LOUDNORM_JSON = re.compile(r"\{\s*\"input_i\".*?\}", re.DOTALL)


class MixError(RuntimeError):
    """The audio mix could not be produced."""


@dataclass(frozen=True, slots=True)
class MixReport:
    duck_mode: str
    duck_db: float
    measured_duck_db: float | None
    original_gain_db: float
    tts_gain_db: float
    integrated_lufs: float | None
    true_peak_db: float | None
    fallback_used: bool

    def as_meta(self) -> dict[str, object]:
        return {
            "duck_mode": self.duck_mode,
            "duck_db": self.duck_db,
            "measured_duck_db": (
                None if self.measured_duck_db is None else round(self.measured_duck_db, 2)
            ),
            "original_gain_db": self.original_gain_db,
            "tts_gain_db": self.tts_gain_db,
            "integrated_lufs": (
                None if self.integrated_lufs is None else round(self.integrated_lufs, 2)
            ),
            "true_peak_db": (None if self.true_peak_db is None else round(self.true_peak_db, 2)),
            "fallback_used": self.fallback_used,
        }


class VocalSeparator(Protocol):
    """Extension point for Demucs; unsupported in v1 (SPEC-DUBBING §6.4)."""

    def separate(self, source: Path, destination: Path) -> Path: ...


class UnsupportedVocalSeparator:
    def separate(self, source: Path, destination: Path) -> Path:
        raise MixError("vocal separation is not supported in v1; use ducking")


def duck_only_filter(config: DubbingAudioConfig, *, sidechain: bool) -> str:
    """Graph ending at `[quiet]`: the original after ducking, before the mix.

    Kept separate so the real attenuation can be measured on exactly the signal
    that goes into `amix`.
    """
    if sidechain:
        return (
            "[0:a]aresample=48000[orig];"
            "[1:a]aresample=48000[dub];"
            "[orig][dub]sidechaincompress=threshold=0.05:ratio=8:attack=5:release=300[ducked];"
            "[ducked]aresample=48000[quiet]"
        )
    return (
        "[0:a]aresample=48000[orig];"
        "[1:a]aresample=48000[dub];"
        f"[orig]volume={abs(config.duck_db)}dB[quiet]"
    )


def duck_filter(config: DubbingAudioConfig, *, sidechain: bool) -> str:
    """Audio graph for original + dub, ending at the `[mixed]` label."""
    return (
        duck_only_filter(config, sidechain=sidechain)
        + ";[quiet][dub]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[mixed]"
    )


def _loudnorm(config: DubbingAudioConfig, measured: dict[str, str] | None = None) -> str:
    options = f"I={config.target_lufs}:TP={config.true_peak_db}:LRA=11:print_format=json"
    if measured:
        options += ":" + ":".join(f"{key}={measured[key]}" for key in SECOND_PASS_KEYS)
        options += ":linear=true"
    return f"loudnorm={options}"


MEAN_VOLUME = re.compile(r"mean_volume:\s*(-?\d+(?:\.\d+)?|-inf)\s*dB")


def parse_mean_volume(stderr: str) -> float | None:
    """`volumedetect` mean level; `-inf` (digital silence) becomes `None`."""
    match = MEAN_VOLUME.search(stderr or "")
    if match is None:
        return None
    value = match.group(1)
    return None if value == "-inf" else float(value)


def build_measure_command(path: Path, config: DubbingAudioConfig) -> list[str]:
    """Measure the finished mix: integrated LUFS and true peak of the output."""
    return [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-y",
        "-i",
        str(path),
        "-af",
        f"loudnorm=I={config.target_lufs}:TP={config.true_peak_db}:LRA=11:print_format=json",
        "-f",
        "null",
        "-",
    ]


def build_duck_measure_command(
    source: Path,
    dub: Path | None,
    config: DubbingAudioConfig,
    *,
    sidechain: bool = True,
) -> list[str]:
    """Mean level of the original, and of the same original after ducking.

    With `dub=None` only the untouched original is measured; the difference
    between the two runs is the attenuation actually applied over the clip.
    """
    if dub is None:
        graph = "[0:a]aresample=48000,volumedetect[measure]"
        inputs = ["-i", str(source)]
    else:
        graph = duck_only_filter(config, sidechain=sidechain) + ";[quiet]volumedetect[measure]"
        inputs = ["-i", str(source), "-i", str(dub)]
    return [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-y",
        *inputs,
        "-filter_complex",
        graph,
        "-map",
        "[measure]",
        "-f",
        "null",
        "-",
    ]


def parse_loudnorm_json(stderr: str) -> dict[str, str]:
    match = LOUDNORM_JSON.search(stderr or "")
    if match is None:
        raise MixError("loudnorm did not print its measurement")
    try:
        payload = json.loads(match.group(0))
    except ValueError as exc:
        raise MixError("loudnorm printed invalid JSON") from exc
    required = (
        "input_i",
        "input_tp",
        "input_lra",
        "input_thresh",
        "target_offset",
    )
    if any(key not in payload for key in required):
        raise MixError("loudnorm measurement is incomplete")
    return {
        "measured_I": str(payload["input_i"]),
        "measured_TP": str(payload["input_tp"]),
        "measured_LRA": str(payload["input_lra"]),
        "measured_thresh": str(payload["input_thresh"]),
        "offset": str(payload["target_offset"]),
    }


def build_mix_command(
    source: Path,
    dub: Path,
    output: Path | None,
    config: DubbingAudioConfig,
    *,
    sidechain: bool = True,
    measured: dict[str, str] | None = None,
) -> list[str]:
    # Each label closes a chain, so loudnorm must start a new one: without the
    # semicolon ffmpeg glues it to `[mixed]` and rejects the graph.
    graph = (
        duck_filter(config, sidechain=sidechain)
        + ";[mixed]"
        + _loudnorm(config, measured)
        + "[aout]"
    )
    args = [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-y",
        "-i",
        str(source),
        "-i",
        str(dub),
        "-filter_complex",
        graph,
        "-map",
        "[aout]",
        "-c:a",
        "pcm_s16le",
        "-ar",
        "48000",
    ]
    if output is None:
        args.extend(["-f", "null", "-"])
    else:
        args.append(str(output))
    return args


class DubMixer:
    """Two-pass loudnorm with sidechain → constant → dub-only fallback."""

    def __init__(
        self,
        config: DubbingAudioConfig,
        *,
        runner: CommandRunner = run_command,
        timeout: float = 120,
    ) -> None:
        self.config = config
        self._runner = runner
        self.timeout = timeout

    async def mix(self, source: Path, dub: Path, output: Path) -> tuple[Path, MixReport]:
        output.parent.mkdir(parents=True, exist_ok=True)
        last_error = ""
        for sidechain in (True, False):
            try:
                first = await self._runner(
                    build_mix_command(source, dub, None, self.config, sidechain=sidechain),
                    self.timeout,
                )
                if first.returncode != 0:
                    raise MixError(first.stderr.strip()[:200] or "ffmpeg first pass failed")
                measured = parse_loudnorm_json(first.stderr)
                second = await self._runner(
                    build_mix_command(
                        source, dub, output, self.config, sidechain=sidechain, measured=measured
                    ),
                    self.timeout,
                )
                if second.returncode != 0 or not output.is_file() or output.stat().st_size <= 44:
                    raise MixError("ffmpeg second pass produced no audio")
                loudness = await self._measure_loudness(output)
                if loudness is not None:
                    integrated, peak = loudness
                    if abs(integrated - self.config.target_lufs) > 1.0:
                        logger.warning(
                            "dubbing_loudnorm_out_of_range",
                            extra={
                                "event": "dubbing_loudnorm_out_of_range",
                                "stage": "dubbing",
                                "metric": "integrated_lufs",
                                "value": integrated,
                                "target": self.config.target_lufs,
                            },
                        )
                    if peak > self.config.true_peak_db + 0.1:
                        logger.warning(
                            "dubbing_loudnorm_out_of_range",
                            extra={
                                "event": "dubbing_loudnorm_out_of_range",
                                "stage": "dubbing",
                                "metric": "true_peak_db",
                                "value": peak,
                                "target": self.config.true_peak_db,
                            },
                        )
                else:
                    integrated, peak = (
                        _as_float(measured.get("measured_I")),
                        _as_float(measured.get("measured_TP")),
                    )
                ducked = await self._measure_ducking(source, dub, sidechain=sidechain)
                logger.info(
                    "dubbing_mix_done",
                    extra={
                        "event": "dubbing_mix_done",
                        "stage": "dubbing",
                        "duck_mode": "sidechain" if sidechain else "constant",
                        "fallback_used": not sidechain,
                        "integrated_lufs": None if integrated is None else round(integrated, 2),
                        "true_peak_db": None if peak is None else round(peak, 2),
                        "measured_duck_db": None if ducked is None else round(ducked, 2),
                    },
                )
                return output, MixReport(
                    duck_mode="sidechain" if sidechain else "constant",
                    duck_db=self.config.duck_db,
                    measured_duck_db=ducked,
                    original_gain_db=0.0,
                    tts_gain_db=0.0,
                    integrated_lufs=integrated,
                    true_peak_db=peak,
                    fallback_used=not sidechain,
                )
            except Exception as exc:  # noqa: BLE001 - try the next fallback on any failure
                last_error = str(exc)
                logger.warning(
                    "dubbing_mix_fallback",
                    extra={
                        "event": "dubbing_mix_fallback",
                        "stage": "dubbing",
                        "from": "sidechain" if sidechain else "constant",
                        "error": last_error,
                    },
                )
        logger.error(
            "dubbing_mix_dub_only",
            extra={"event": "dubbing_mix_dub_only", "stage": "dubbing", "error": last_error},
        )
        return dub, MixReport(
            duck_mode="dub_only",
            duck_db=self.config.duck_db,
            measured_duck_db=None,
            original_gain_db=0.0,
            tts_gain_db=0.0,
            integrated_lufs=None,
            true_peak_db=None,
            fallback_used=True,
        )

    async def _measure_loudness(self, path: Path) -> tuple[float, float] | None:
        """Final integrated LUFS and true peak of the produced file."""
        try:
            result = await self._runner(build_measure_command(path, self.config), self.timeout)
            if result.returncode != 0:
                return None
            measured = parse_loudnorm_json(result.stderr)
        except Exception as exc:  # noqa: BLE001 - metrics must never fail the mix
            logger.warning(
                "dubbing_loudness_measure_failed",
                extra={
                    "event": "dubbing_loudness_measure_failed",
                    "stage": "dubbing",
                    "error": str(exc),
                },
            )
            return None
        integrated = _as_float(measured.get("measured_I"))
        peak = _as_float(measured.get("measured_TP"))
        if integrated is None or peak is None:
            return None
        return integrated, peak

    async def _measure_ducking(self, source: Path, dub: Path, *, sidechain: bool) -> float | None:
        """Average attenuation over the clip: ducked level minus original level."""
        try:
            original = await self._runner(
                build_duck_measure_command(source, None, self.config), self.timeout
            )
            ducked = await self._runner(
                build_duck_measure_command(source, dub, self.config, sidechain=sidechain),
                self.timeout,
            )
        except Exception as exc:  # noqa: BLE001 - metrics must never fail the mix
            logger.warning(
                "dubbing_duck_measure_failed",
                extra={
                    "event": "dubbing_duck_measure_failed",
                    "stage": "dubbing",
                    "error": str(exc),
                },
            )
            return None
        if original.returncode != 0 or ducked.returncode != 0:
            return None
        before = parse_mean_volume(original.stderr)
        after = parse_mean_volume(ducked.stderr)
        if before is None or after is None:
            return None
        return after - before


def _as_float(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None
