from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from shorteditor.core.config import DownloadConfig
from shorteditor.core.statuses import ClipStatus
from shorteditor.storage.repository import ClipRecord, ClipRepository

SOURCE_FILENAME = "source.mp4"


class DownloadError(RuntimeError):
    """The clip could not be fetched or the resulting file is not a valid video."""


@dataclass(frozen=True, slots=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[Sequence[str], float], Awaitable[CommandResult]]


def _resolve_executable(command: str) -> str:
    """Find a binary in PATH or next to the running interpreter.

    A bot started as `.venv312/Scripts/python.exe -m shorteditor.bot` does not
    have `.venv312/Scripts` in PATH, so bare `yt-dlp`/`ffmpeg` would fail with
    WinError 2 on Windows even though the package is installed.
    """
    if os.sep in command or (os.altsep and os.altsep in command):
        return command
    found = shutil.which(command)
    if found:
        return found
    interpreter_dir = Path(sys.executable).parent
    candidates = (
        f"{command}.exe",
        command,
    ) if os.name == "nt" else (
        command,
        f"{command}.exe",
    )
    for candidate in candidates:
        path = interpreter_dir / candidate
        if path.is_file():
            return str(path)
    return command


async def run_command(
    args: Sequence[str],
    timeout: float,
    *,
    cwd: str | Path | None = None,
) -> CommandResult:
    """Run an external command and capture its output, killing it on timeout."""
    if timeout <= 0:
        raise ValueError("timeout must be greater than 0")
    executable = _resolve_executable(str(args[0]))
    try:
        process = await asyncio.create_subprocess_exec(
            executable,
            *args[1:],
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd) if cwd is not None else None,
        )
    except OSError as exc:
        raise DownloadError(f"cannot run {Path(args[0]).name}: {exc}") from exc
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise DownloadError(
            f"{Path(args[0]).name} timed out after {timeout:g}s"
        ) from None
    return CommandResult(
        returncode=process.returncode if process.returncode is not None else -1,
        stdout=stdout.decode(errors="replace"),
        stderr=stderr.decode(errors="replace"),
    )


class ClipFetcher(Protocol):
    """External downloader; a stub replaces yt-dlp in tests."""

    async def fetch(self, url: str, destination: Path) -> None: ...


class VideoProbe(Protocol):
    """Validator for the downloaded file; a stub replaces ffprobe in tests."""

    async def probe(self, path: Path) -> float: ...


class YtDlpFetcher:
    def __init__(
        self,
        config: DownloadConfig,
        *,
        runner: CommandRunner = run_command,
    ) -> None:
        self.config = config
        self._runner = runner

    def build_command(self, url: str, destination: Path) -> list[str]:
        return [
            self.config.yt_dlp_binary,
            "--no-playlist",
            "--no-progress",
            "--no-part",
            "--no-warnings",
            "--format",
            "best[ext=mp4]/best",
            "--output",
            str(destination),
            url,
        ]

    async def fetch(self, url: str, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        result = await self._runner(
            self.build_command(url, destination),
            self.config.timeout_seconds,
        )
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "no output"
            raise DownloadError(
                f"yt-dlp exited with code {result.returncode}: {detail[:500]}"
            )
        if not destination.is_file() or destination.stat().st_size == 0:
            raise DownloadError(f"yt-dlp produced no file at {destination}")


class FfprobeProbe:
    def __init__(
        self,
        config: DownloadConfig,
        *,
        runner: CommandRunner = run_command,
    ) -> None:
        self.config = config
        self._runner = runner

    def build_command(self, path: Path) -> list[str]:
        return [
            self.config.ffprobe_binary,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name:format=duration",
            "-of",
            "json",
            str(path),
        ]

    async def probe(self, path: Path) -> float:
        result = await self._runner(
            self.build_command(path),
            self.config.ffprobe_timeout_seconds,
        )
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "no output"
            raise DownloadError(f"ffprobe rejected {path.name}: {detail[:500]}")
        try:
            payload = json.loads(result.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise DownloadError(f"ffprobe returned invalid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise DownloadError("ffprobe output must be a JSON object")
        if not payload.get("streams"):
            raise DownloadError(f"{path.name} has no video stream")
        duration = _duration(payload.get("format"))
        if duration is None or duration <= 0:
            raise DownloadError(f"{path.name} has no positive duration")
        return duration


def _duration(container: object) -> float | None:
    if not isinstance(container, dict):
        return None
    try:
        return float(container.get("duration"))
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True, slots=True)
class DownloadedClip:
    clip_id: str
    path: Path
    size_bytes: int
    duration_sec: float


class DownloadStep:
    """Worker step: `approved`/`downloading` -> fetch, validate, `transcribing`.

    Retries are driven by the worker (`queue.max_attempts`): a failed attempt
    leaves the clip in `downloading` and removes the work directory, so the
    next claim starts from a clean slate.
    """

    def __init__(
        self,
        repository: ClipRepository,
        fetcher: ClipFetcher,
        probe: VideoProbe,
        config: DownloadConfig,
    ) -> None:
        self.repository = repository
        self.fetcher = fetcher
        self.probe = probe
        self.config = config
        self.root = Path(config.directory)
        self._logger = logging.getLogger(__name__)

    async def __call__(self, clip_id: str) -> None:
        started = time.monotonic()
        clip = await self.repository.get_clip(clip_id)
        if clip is None:
            raise DownloadError(f"clip {clip_id} not found")
        await self._ensure_downloading(clip)

        url = self._clip_url(clip)
        workdir = self.root / clip_id
        target = workdir / SOURCE_FILENAME
        try:
            downloaded = await self._obtain(clip_id, url, workdir, target)
        except Exception:
            shutil.rmtree(workdir, ignore_errors=True)
            self._log(clip_id, "download_failed", started, workdir, error="cleanup")
            raise

        await self.repository.transition(clip_id, ClipStatus.TRANSCRIBING)
        self._log(
            clip_id,
            "download_succeeded",
            started,
            workdir,
            size_bytes=downloaded.size_bytes,
            duration_sec=round(downloaded.duration_sec, 3),
        )

    async def _ensure_downloading(self, clip: ClipRecord) -> None:
        if clip.status is ClipStatus.APPROVED:
            await self.repository.transition(clip.clip_id, ClipStatus.DOWNLOADING)
            return
        if clip.status is not ClipStatus.DOWNLOADING:
            raise DownloadError(
                f"clip {clip.clip_id} is in {clip.status.value}, expected approved or downloading"
            )

    def _clip_url(self, clip: ClipRecord) -> str:
        if not clip.clip_url:
            raise DownloadError(f"clip {clip.clip_id} has no clip_url")
        return clip.clip_url

    async def _obtain(
        self,
        clip_id: str,
        url: str,
        workdir: Path,
        target: Path,
    ) -> DownloadedClip:
        if target.is_file() and target.stat().st_size > 0:
            duration = await self.probe.probe(target)
            self._logger.info(
                "download_resumed",
                extra={"event": "download_resumed", "clip_id": clip_id, "stage": "downloading"},
            )
        else:
            workdir.mkdir(parents=True, exist_ok=True)
            await self.fetcher.fetch(url, target)
            duration = await self.probe.probe(target)
        return DownloadedClip(
            clip_id=clip_id,
            path=target,
            size_bytes=target.stat().st_size,
            duration_sec=duration,
        )

    def _log(
        self,
        clip_id: str,
        event: str,
        started: float,
        workdir: Path,
        **extra: object,
    ) -> None:
        fields: dict[str, object] = {
            "event": event,
            "clip_id": clip_id,
            "stage": "downloading",
            "duration_ms": round((time.monotonic() - started) * 1000),
            "path": str(workdir),
            **extra,
        }
        log = self._logger.error if event == "download_failed" else self._logger.info
        log(event, extra=fields)
