from __future__ import annotations

from pathlib import Path

import pytest

from shorteditor.pipeline.cleanup import CleanupError, ClipCleaner, clip_directory


@pytest.mark.parametrize("clip_id", ["", ".", "..", "../etc", "a/b", "a\\b"])
def test_clip_directory_rejects_traversal(clip_id: str) -> None:
    with pytest.raises(CleanupError):
        clip_directory(Path("data"), clip_id)


def test_clip_directory_joins_valid_id() -> None:
    assert clip_directory(Path("data/downloads"), "clip-1") == Path("data/downloads/clip-1")


def test_cleaner_removes_only_the_clip_subdirectories(tmp_path: Path) -> None:
    roots = [tmp_path / "downloads", tmp_path / "audio", tmp_path / "rendered"]
    for root in roots:
        (root / "clip-1").mkdir(parents=True)
        (root / "clip-1" / "file.bin").write_bytes(b"x")
        (root / "keep").mkdir(parents=True)
        (root / "keep" / "file.bin").write_bytes(b"x")
    database = tmp_path / "shorteditor.db"
    database.write_bytes(b"db")

    removed = ClipCleaner(roots)("clip-1")

    assert len(removed) == 3
    for root in roots:
        assert not (root / "clip-1").exists()
        assert (root / "keep" / "file.bin").is_file()
    assert database.is_file()


def test_cleaner_ignores_missing_directories(tmp_path: Path) -> None:
    assert ClipCleaner((tmp_path / "downloads",))("clip-1") == []


def test_cleaner_continues_after_an_os_error(tmp_path: Path, monkeypatch) -> None:
    roots = [tmp_path / "broken", tmp_path / "fine"]
    for root in roots:
        (root / "clip-1").mkdir(parents=True)

    from shorteditor.pipeline import cleanup

    def explode(path: object) -> None:
        raise OSError("device busy")

    monkeypatch.setattr(cleanup.shutil, "rmtree", explode)
    removed = ClipCleaner(roots)("clip-1")

    assert removed == []
    assert all((root / "clip-1").is_dir() for root in roots)
