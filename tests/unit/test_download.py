from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import aiosqlite
import pytest

from shorteditor.core.config import DownloadConfig
from shorteditor.core.statuses import ClipStatus
from shorteditor.core.worker import Worker
from shorteditor.pipeline import download as download_module
from shorteditor.pipeline.download import (
    CommandResult,
    DownloadError,
    DownloadStep,
    FfprobeProbe,
    YtDlpFetcher,
    run_command,
)
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository

CLIP_ID = "clip-1"
CLIP_URL = "https://clips.twitch.tv/clip-1"


class FakeFetcher:
    def __init__(self, payload: bytes = b"fake-mp4", error: Exception | None = None) -> None:
        self.payload = payload
        self.error = error
        self.calls: list[tuple[str, Path]] = []

    async def fetch(self, url: str, destination: Path) -> None:
        self.calls.append((url, destination))
        destination.parent.mkdir(parents=True, exist_ok=True)
        if self.error is not None:
            # Мусор от прерванной загрузки: должен исчезнуть вместе с каталогом.
            (destination.parent / "source.mp4.part").write_bytes(b"partial")
            raise self.error
        destination.write_bytes(self.payload)


class FakeProbe:
    def __init__(self, duration: float = 42.0, error: Exception | None = None) -> None:
        self.duration = duration
        self.error = error
        self.calls: list[Path] = []

    async def probe(self, path: Path) -> float:
        self.calls.append(path)
        if self.error is not None:
            raise self.error
        return self.duration


class FakeNotifier:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def send(self, text: str) -> None:
        self.messages.append(text)


async def make_repository(tmp_path: Path) -> ClipRepository:
    database = tmp_path / "shorteditor.db"
    await initialize_database(database)
    return ClipRepository(database)


async def add_approved_clip(repository: ClipRepository, clip_id: str = CLIP_ID) -> None:
    await repository.create_clip(clip_id, clip_url=CLIP_URL)
    await repository.transition(clip_id, ClipStatus.SENT_TO_ADMIN)
    await repository.transition(clip_id, ClipStatus.APPROVED)


def make_step(
    repository: ClipRepository,
    tmp_path: Path,
    *,
    fetcher: FakeFetcher | None = None,
    probe: FakeProbe | None = None,
) -> DownloadStep:
    return DownloadStep(
        repository,
        fetcher or FakeFetcher(),
        probe or FakeProbe(),
        DownloadConfig(directory=str(tmp_path / "downloads")),
    )


def workdir(tmp_path: Path, clip_id: str = CLIP_ID) -> Path:
    return tmp_path / "downloads" / clip_id


async def wait_for_status(
    repository: ClipRepository,
    clip_id: str,
    expected: ClipStatus,
) -> None:
    for _ in range(200):
        if await repository.get_status(clip_id) == expected:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{clip_id} did not reach status {expected.value}")


@pytest.mark.asyncio
async def test_step_downloads_validates_and_moves_to_transcribing(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")
    repository = await make_repository(tmp_path)
    await add_approved_clip(repository)
    fetcher = FakeFetcher(b"mp4-bytes")
    probe = FakeProbe(42.5)
    step = make_step(repository, tmp_path, fetcher=fetcher, probe=probe)

    await step(CLIP_ID)

    assert await repository.get_status(CLIP_ID) is ClipStatus.TRANSCRIBING
    source = workdir(tmp_path) / "source.mp4"
    assert source.read_bytes() == b"mp4-bytes"
    assert fetcher.calls == [(CLIP_URL, source)]
    assert probe.calls == [source]
    assert not (workdir(tmp_path) / "source.mp4.part").exists()
    assert "download_succeeded" in caplog.text


@pytest.mark.asyncio
async def test_step_cleans_workdir_and_stays_downloading_on_fetch_error(
    tmp_path: Path,
) -> None:
    repository = await make_repository(tmp_path)
    await add_approved_clip(repository)
    fetcher = FakeFetcher(error=DownloadError("network down"))
    step = make_step(repository, tmp_path, fetcher=fetcher)

    with pytest.raises(DownloadError, match="network down"):
        await step(CLIP_ID)

    assert await repository.get_status(CLIP_ID) is ClipStatus.DOWNLOADING
    assert not workdir(tmp_path).exists()


@pytest.mark.asyncio
async def test_step_discards_file_rejected_by_probe(tmp_path: Path) -> None:
    repository = await make_repository(tmp_path)
    await add_approved_clip(repository)
    probe = FakeProbe(error=DownloadError("ffprobe rejected source.mp4"))
    step = make_step(repository, tmp_path, probe=probe)

    with pytest.raises(DownloadError, match="ffprobe rejected"):
        await step(CLIP_ID)

    assert await repository.get_status(CLIP_ID) is ClipStatus.DOWNLOADING
    assert not workdir(tmp_path).exists()


@pytest.mark.asyncio
async def test_step_resumes_existing_file_without_refetching(tmp_path: Path) -> None:
    repository = await make_repository(tmp_path)
    await add_approved_clip(repository)
    await repository.transition(CLIP_ID, ClipStatus.DOWNLOADING)
    source = workdir(tmp_path) / "source.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"already-downloaded")
    fetcher = FakeFetcher()
    probe = FakeProbe(30.0)
    step = make_step(repository, tmp_path, fetcher=fetcher, probe=probe)

    await step(CLIP_ID)

    assert fetcher.calls == []
    assert probe.calls == [source]
    assert await repository.get_status(CLIP_ID) is ClipStatus.TRANSCRIBING


@pytest.mark.asyncio
async def test_step_rejects_clip_in_unexpected_status(tmp_path: Path) -> None:
    repository = await make_repository(tmp_path)
    await repository.create_clip(CLIP_ID, clip_url=CLIP_URL)
    fetcher = FakeFetcher()
    step = make_step(repository, tmp_path, fetcher=fetcher)

    with pytest.raises(DownloadError, match="expected approved or downloading"):
        await step(CLIP_ID)

    assert fetcher.calls == []
    assert await repository.get_status(CLIP_ID) is ClipStatus.NEW


@pytest.mark.asyncio
async def test_step_rejects_clip_without_url(tmp_path: Path) -> None:
    repository = await make_repository(tmp_path)
    await repository.create_clip(CLIP_ID)
    await repository.transition(CLIP_ID, ClipStatus.SENT_TO_ADMIN)
    await repository.transition(CLIP_ID, ClipStatus.APPROVED)
    fetcher = FakeFetcher()
    step = make_step(repository, tmp_path, fetcher=fetcher)

    with pytest.raises(DownloadError, match="has no clip_url"):
        await step(CLIP_ID)

    assert fetcher.calls == []
    assert not workdir(tmp_path).exists()


def test_yt_dlp_command_contains_url_mp4_format_and_output(tmp_path: Path) -> None:
    config = DownloadConfig()
    fetcher = YtDlpFetcher(config)
    destination = tmp_path / CLIP_ID / "source.mp4"

    command = fetcher.build_command(CLIP_URL, destination)

    assert command[0] == "yt-dlp"
    assert "--no-playlist" in command
    assert "--no-part" in command
    assert command[command.index("--format") + 1] == "best[ext=mp4]/best"
    assert command[command.index("--output") + 1] == str(destination)
    assert command[-1] == CLIP_URL


@pytest.mark.asyncio
async def test_yt_dlp_fetcher_reports_non_zero_exit_and_missing_file(tmp_path: Path) -> None:
    destination = tmp_path / "source.mp4"

    async def failing_runner(args: list[str], timeout: float) -> CommandResult:
        return CommandResult(1, "", "ERROR: Unable to download")

    fetcher = YtDlpFetcher(DownloadConfig(), runner=failing_runner)
    with pytest.raises(DownloadError, match="Unable to download"):
        await fetcher.fetch(CLIP_URL, destination)

    async def silent_runner(args: list[str], timeout: float) -> CommandResult:
        return CommandResult(0, "", "")

    fetcher = YtDlpFetcher(DownloadConfig(), runner=silent_runner)
    with pytest.raises(DownloadError, match="produced no file"):
        await fetcher.fetch(CLIP_URL, destination)


@pytest.mark.asyncio
async def test_yt_dlp_fetcher_passes_configured_timeout(tmp_path: Path) -> None:
    seen: list[float] = []

    async def runner(args: list[str], timeout: float) -> CommandResult:
        seen.append(timeout)
        Path(args[args.index("--output") + 1]).write_bytes(b"mp4")
        return CommandResult(0, "", "")

    fetcher = YtDlpFetcher(DownloadConfig(timeout_seconds=120), runner=runner)
    await fetcher.fetch(CLIP_URL, tmp_path / "source.mp4")

    assert seen == [120]


def test_ffprobe_command_asks_for_video_stream_and_duration() -> None:
    probe = FfprobeProbe(DownloadConfig())
    command = probe.build_command(Path("source.mp4"))

    assert command[0] == "ffprobe"
    assert "v:0" in command
    assert "stream=codec_name:format=duration" in command
    assert "json" in command
    assert command[-1] == "source.mp4"


@pytest.mark.asyncio
async def test_ffprobe_probe_parses_duration(tmp_path: Path) -> None:
    async def runner(args: list[str], timeout: float) -> CommandResult:
        payload = {"streams": [{"codec_name": "h264"}], "format": {"duration": "42.75"}}
        return CommandResult(0, json.dumps(payload), "")

    probe = FfprobeProbe(DownloadConfig(), runner=runner)
    assert await probe.probe(tmp_path / "source.mp4") == pytest.approx(42.75)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "match"),
    [
        (CommandResult(1, "", "Invalid data found"), "ffprobe rejected"),
        (CommandResult(0, "{}", ""), "no video stream"),
        (CommandResult(0, '{"streams": [{"codec_name": "h264"}], "format": {}}', ""), "no positive duration"),
        (CommandResult(0, "not-json", ""), "invalid JSON"),
    ],
)
async def test_ffprobe_probe_rejects_invalid_video(
    tmp_path: Path,
    result: CommandResult,
    match: str,
) -> None:
    async def runner(args: list[str], timeout: float) -> CommandResult:
        return result

    probe = FfprobeProbe(DownloadConfig(), runner=runner)
    with pytest.raises(DownloadError, match=match):
        await probe.probe(tmp_path / "source.mp4")


@pytest.mark.asyncio
async def test_run_command_kills_process_on_timeout() -> None:
    with pytest.raises(DownloadError, match="timed out"):
        await run_command([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.2)


@pytest.mark.asyncio
async def test_run_command_reports_missing_binary() -> None:
    with pytest.raises(DownloadError, match="cannot run"):
        await run_command(["shorteditor-no-such-binary"], timeout=5)


def test_resolve_executable_falls_back_to_venv_scripts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts = tmp_path / "Scripts"
    scripts.mkdir()
    fake_python = scripts / "python.exe"
    fake_python.touch()
    fake_binary = scripts / "yt-dlp.exe"
    fake_binary.touch()

    monkeypatch.setattr(download_module.shutil, "which", lambda _: None)
    monkeypatch.setattr(download_module.sys, "executable", str(fake_python))

    assert download_module._resolve_executable("yt-dlp") == str(fake_binary)


@pytest.mark.asyncio
async def test_worker_retries_download_three_times_then_marks_failed(tmp_path: Path) -> None:
    repository = await make_repository(tmp_path)
    await add_approved_clip(repository)
    fetcher = FakeFetcher(error=DownloadError("network down"))
    step = make_step(repository, tmp_path, fetcher=fetcher)
    notifier = FakeNotifier()
    worker = Worker(
        repository,
        (ClipStatus.APPROVED, ClipStatus.DOWNLOADING),
        {ClipStatus.APPROVED: step, ClipStatus.DOWNLOADING: step},
        poll_interval_seconds=0.01,
        claim_ttl_minutes=15,
        max_attempts=3,
        notifier=notifier,
        worker_id="worker-download",
    )
    task = asyncio.create_task(worker.run())

    await wait_for_status(repository, CLIP_ID, ClipStatus.FAILED)
    worker.stop()
    await asyncio.wait_for(task, timeout=2)

    assert len(fetcher.calls) == 3
    assert not workdir(tmp_path).exists()
    async with aiosqlite.connect(repository.database_path) as db:
        cursor = await db.execute("SELECT attempt_count FROM clips WHERE clip_id = ?", (CLIP_ID,))
        row = await cursor.fetchone()
    assert row is not None and row[0] == 3
    assert len(notifier.messages) == 1
    assert "network down" in notifier.messages[0]
