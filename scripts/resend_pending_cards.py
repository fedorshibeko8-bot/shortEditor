"""Re-send pending moderation cards to admins who never got them.

Usage:
    python scripts/resend_pending_cards.py --dry-run     # показать, кому чего не хватает
    python scripts/resend_pending_cards.py               # доотправить
    python scripts/resend_pending_cards.py --clip-id <id>

Зачем: карточка уходит только тем админам, чей чат доступен. Если админ ещё
не нажал Start, его копия теряется навсегда — клип остаётся `sent_to_admin`,
а он не видит ничего. Скрипт копирует уже доставленную карточку (то же фото и
подпись) остальным админам и регистрирует копии в `clip_cards`, чтобы перехват
и истечение TTL обновляли все сообщения.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import aiosqlite

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--db", default="data/shorteditor.db", help="путь к SQLite")
    parser.add_argument(
        "--clip-id",
        action="append",
        default=None,
        help="только эти клипы (можно несколько раз)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="ничего не отправлять, только показать план"
    )
    return parser


async def fetch_pending(db_path: Path, clip_ids: list[str] | None) -> list[dict[str, object]]:
    """Cards that were delivered somewhere but may be missing for other admins."""
    query = """
        SELECT clip_id, clip_url, title, card_chat_id, card_message_id, card_caption
        FROM clips
        WHERE status = 'sent_to_admin'
          AND card_chat_id IS NOT NULL
          AND card_message_id IS NOT NULL
    """
    params: list[object] = []
    if clip_ids:
        placeholders = ",".join("?" for _ in clip_ids)
        query += f" AND clip_id IN ({placeholders})"
        params.extend(clip_ids)
    query += " ORDER BY created_record_at"
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(query, params) as cursor:
            return [dict(row) for row in await cursor.fetchall()]


async def resend(args: argparse.Namespace) -> int:
    from aiogram import Bot

    from shorteditor.bot.cards import build_claim_keyboard
    from shorteditor.core.config import ConfigManager
    from shorteditor.storage.repository import ClipRepository

    settings = ConfigManager().load_settings()
    admins = list(settings.telegram_admin_ids)
    repository = ClipRepository(Path(args.db))
    pending = await fetch_pending(Path(args.db), args.clip_id)
    if not pending:
        print("Нет карточек в статусе sent_to_admin — отправлять нечего.")
        return 0

    bot = Bot(settings.telegram_bot_token)
    delivered_total = 0
    failed_total = 0
    try:
        for row in pending:
            clip_id = str(row["clip_id"])
            source_chat = int(row["card_chat_id"])  # type: ignore[arg-type]
            source_message = int(row["card_message_id"])  # type: ignore[arg-type]
            caption = row["card_caption"] or None
            refs = await repository.card_refs(clip_id, "candidate")
            holders = {source_chat} | {ref.chat_id for ref in refs}
            targets = [admin_id for admin_id in admins if admin_id not in holders]
            print(f"\n{clip_id} · «{row['title']}»")
            print(f"  карточка уже у: {sorted(holders)}")
            if not targets:
                print("  все админы уже получили — пропуск")
                continue
            print(f"  доотправить: {targets}")
            if args.dry_run:
                continue
            keyboard = build_claim_keyboard(clip_id, clip_url=row["clip_url"])  # type: ignore[arg-type]
            delivered: list[tuple[int, int, str | None]] = []
            for admin_id in targets:
                try:
                    message = await bot.copy_message(
                        chat_id=admin_id,
                        from_chat_id=source_chat,
                        message_id=source_message,
                        reply_markup=keyboard,
                    )
                except Exception as exc:  # noqa: BLE001 - один админ не блокирует остальных
                    failed_total += 1
                    print(f"  ✗ {admin_id}: {exc}")
                    continue
                delivered.append((admin_id, message.message_id, caption))
                delivered_total += 1
                print(f"  ✓ {admin_id}: message_id={message.message_id}")
            if delivered:
                # Исходную карточку тоже регистрируем: иначе перехват и TTL
                # обновят только новые копии, а у первого админа останутся
                # живые кнопки на уже занятый клип.
                delivered.append((source_chat, source_message, caption))
                await repository.record_cards(clip_id, "candidate", delivered)
    finally:
        await bot.session.close()

    if args.dry_run:
        print("\nDry-run: ничего не отправлено.")
    else:
        print(f"\nДоставлено копий: {delivered_total}, ошибок: {failed_total}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(resend(args))


if __name__ == "__main__":
    raise SystemExit(main())
