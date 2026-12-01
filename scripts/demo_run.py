"""Offline demo: run one clip end-to-end without Telegram, Twitch or R2.

Usage:
    python scripts/demo_run.py                      # генерирует тестовый клип и спрашивает решение
    python scripts/demo_run.py --input clip.mp4     # свой файл
    python scripts/demo_run.py --decision publish   # без вопросов, сразу опубликовать
    python scripts/demo_run.py --mode lines --hook "СМОТРИ ДО КОНЦА"
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", default="data/demo/sample.mp4", help="видео для прогона")
    parser.add_argument("--text", default=None, help="текст субтитров (вместо заглушки ASR)")
    parser.add_argument("--mode", choices=["karaoke", "lines"], default=None)
    parser.add_argument("--hook", default=None, help="текст хука в верхней зоне")
    parser.add_argument(
        "--decision",
        choices=["ask", "publish", "reject"],
        default="ask",
        help="решение модерации №2; ask — спрашивать в консоли",
    )
    parser.add_argument(
        "--asr",
        choices=["scripted", "real"],
        default="scripted",
        help="scripted — текст-заглушка; real — faster-whisper (нужен extra [asr])",
    )
    parser.add_argument("--seconds", type=float, default=12.0, help="длина тестового клипа")
    parser.add_argument("--db", default="data/shorteditor.db")
    parser.add_argument("--workdir", default="data/demo")
    return parser


def main(argv: list[str] | None = None) -> int:
    from shorteditor.demo.runner import DemoOptions, run_demo

    args = build_parser().parse_args(argv)
    options = DemoOptions(
        input_video=Path(args.input),
        workdir=Path(args.workdir),
        database_path=Path(args.db),
        decision=args.decision,
        asr=args.asr,
        seconds=args.seconds,
        mode=args.mode,
        hook=args.hook,
        **({"text": args.text} if args.text else {}),
    )
    result = asyncio.run(run_demo(options))

    print()
    print("=== Итог ===")
    print(f"Клип: {result.clip_id}")
    print(f"Статус: {result.status.value}")
    print(f"Версий рендера: {result.versions}")
    print(f"Видео: {result.video or '—'}")
    print(f"БД: {options.database_path}")
    return 0 if result.video is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
