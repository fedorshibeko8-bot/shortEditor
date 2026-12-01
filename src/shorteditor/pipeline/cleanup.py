from __future__ import annotations

import logging
import shutil
from collections.abc import Iterable
from pathlib import Path

_FORBIDDEN_SEPARATORS = ("/", "\\", "\0")


class CleanupError(RuntimeError):
    """A clip id tried to escape its working root."""


def clip_directory(root: str | Path, clip_id: str) -> Path:
    """`<root>/<clip_id>` with a guard against path traversal."""
    if not clip_id or clip_id in {".", ".."}:
        raise CleanupError(f"unsafe clip id: {clip_id!r}")
    if any(separator in clip_id for separator in _FORBIDDEN_SEPARATORS):
        raise CleanupError(f"unsafe clip id: {clip_id!r}")
    return Path(root) / clip_id


class ClipCleaner:
    """Removes per-clip working directories (TEMP) after `published`/`rejected`.

    Only `<root>/<clip_id>` inside the configured roots is touched, so the
    database and other clips are never at risk. S4-02 extends this into the
    periodic disk guard.
    """

    def __init__(self, directories: Iterable[str | Path]) -> None:
        self.directories = tuple(Path(directory) for directory in directories)
        self._logger = logging.getLogger(__name__)

    def __call__(self, clip_id: str) -> list[Path]:
        removed: list[Path] = []
        for root in self.directories:
            target = clip_directory(root, clip_id)
            try:
                if target.is_symlink():
                    target.unlink()
                elif target.is_dir():
                    shutil.rmtree(target)
                else:
                    continue
            except OSError as exc:
                self._logger.error(
                    "clip_cleanup_failed",
                    extra={
                        "event": "clip_cleanup_failed",
                        "stage": "cleanup",
                        "clip_id": clip_id,
                        "error": str(exc),
                        "path": str(target),
                    },
                )
                continue
            removed.append(target)
        if removed:
            self._logger.info(
                "clip_cleanup_done",
                extra={
                    "event": "clip_cleanup_done",
                    "stage": "cleanup",
                    "clip_id": clip_id,
                    "removed": len(removed),
                },
            )
        return removed
