from __future__ import annotations

import re
import shutil
from pathlib import Path

from shorteditor.pipeline.download import SOURCE_FILENAME, run_command

_UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")
MAX_CLIP_ID_LENGTH = 40


def sanitize_clip_id(name: str, *, fallback: str = "demo-clip") -> str:
    """Turn a file name into a clip id safe for paths and Telegram callbacks."""
    cleaned = _UNSAFE.sub("-", name).strip("-_")
    cleaned = cleaned[:MAX_CLIP_ID_LENGTH].strip("-_")
    return cleaned or fallback


async def make_sample_clip(
    destination: str | Path,
    *,
    seconds: float = 12.0,
    ffmpeg_binary: str = "ffmpeg",
    timeout_seconds: float = 120,
) -> Path:
    """Synthesise a 16:9 test clip with an audio track (ffmpeg lavfi)."""
    if seconds <= 0:
        raise ValueError("seconds must be positive")
    output = Path(destination)
    output.parent.mkdir(parents=True, exist_ok=True)
    result = await run_command(
        [
            ffmpeg_binary,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440",
            "-t",
            str(seconds),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(output),
        ],
        timeout_seconds,
    )
    if result.returncode != 0 or not output.is_file():
        detail = (result.stderr or result.stdout).strip().splitlines()[-3:]
        raise RuntimeError(
            f"cannot build sample clip: {' | '.join(detail) or result.returncode}"
        )
    return output


def stage_clip(source: str | Path, downloads_directory: str | Path, clip_id: str) -> Path:
    """Copy a local file where the pipeline expects a downloaded clip."""
    origin = Path(source)
    if not origin.is_file():
        raise FileNotFoundError(f"input video not found: {origin}")
    destination = Path(downloads_directory) / clip_id / SOURCE_FILENAME
    destination.parent.mkdir(parents=True, exist_ok=True)
    if origin.resolve() != destination.resolve():
        shutil.copy2(origin, destination)
    return destination
