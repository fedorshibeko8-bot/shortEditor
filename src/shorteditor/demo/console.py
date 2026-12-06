from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ReviewCard:
    clip_id: str
    video: Path
    version: int
    size_mb: float


class ConsoleReviewer:
    """`ReviewNotifier` stub: prints the moderation card instead of Telegram."""

    def __init__(self, printer: Callable[[str], None] = print) -> None:
        self.printer = printer
        self.cards: list[ReviewCard] = []

    async def send_for_review(
        self,
        clip_id: str,
        video: Path,
        *,
        version: int,
        dubbing: dict[str, object] | None = None,
    ) -> None:
        path = Path(video)
        size_mb = path.stat().st_size / (1024 * 1024) if path.is_file() else 0.0
        card = ReviewCard(clip_id=clip_id, video=path, version=version, size_mb=size_mb)
        self.cards.append(card)
        self.printer("")
        self.printer("=== Модерация №2 (Telegram заменён консолью) ===")
        self.printer(f"Клип: {clip_id} · версия {version}")
        self.printer(f"Файл: {path}")
        self.printer(f"Размер: {size_mb:.2f} МБ")
        if dubbing:
            mode = str(dubbing.get("duck_mode") or "?")
            self.printer(f"Озвучка: {dubbing.get('target_language')} · ducking: {mode}")
            if mode != "sidechain":
                self.printer("ВНИМАНИЕ: ducking недоступен, игра приглушена постоянно")
        self.printer("Кнопки: [1] Опубликовать  [2] На переделку  [3] Отказ")

    @property
    def last(self) -> ReviewCard | None:
        return self.cards[-1] if self.cards else None
