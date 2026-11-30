from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any

import aiosqlite

from shorteditor.core.statuses import ClipStatus, assert_transition


@dataclass(frozen=True)
class AttemptResult:
    attempt_count: int
    failed: bool


@dataclass(frozen=True)
class ExpiredCandidate:
    clip_id: str
    chat_id: int | None
    message_id: int | None
    caption: str | None


@dataclass(frozen=True)
class ClipRecord:
    clip_id: str
    status: ClipStatus
    clip_url: str | None
    duration_sec: float | None
    title: str | None
    channel_login: str | None


class ClipRepository:
    def __init__(self, database_path: str | Path) -> None:
        self.database_path = str(database_path)

    async def create_clip(self, clip_id: str, **fields: Any) -> bool:
        allowed = {
            "title",
            "channel_login",
            "channel_name",
            "category_id",
            "category_name",
            "clip_url",
            "duration_sec",
            "views",
            "created_at",
        }
        extra = set(fields) - allowed
        if extra:
            raise ValueError(f"Unknown clip fields: {sorted(extra)}")

        columns = ["clip_id", "status", *fields]
        placeholders = ", ".join("?" for _ in columns)
        values = [clip_id, ClipStatus.NEW.value, *(fields[key] for key in fields)]
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                f"INSERT OR IGNORE INTO clips ({', '.join(columns)}) VALUES ({placeholders})",
                values,
            )
            await db.commit()
            return cursor.rowcount > 0

    async def existing_clip_ids(self, clip_ids: Iterable[str]) -> set[str]:
        existing: set[str] = set()
        ids = iter(clip_ids)
        async with aiosqlite.connect(self.database_path) as db:
            while chunk := list(islice(ids, 500)):
                placeholders = ", ".join("?" for _ in chunk)
                cursor = await db.execute(
                    f"SELECT clip_id FROM clips WHERE clip_id IN ({placeholders})",
                    chunk,
                )
                existing.update(row[0] for row in await cursor.fetchall())
        return existing

    async def get_clip(self, clip_id: str) -> ClipRecord | None:
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                """
                SELECT clip_id, status, clip_url, duration_sec, title, channel_login
                FROM clips
                WHERE clip_id = ?
                """,
                (clip_id,),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return ClipRecord(
            clip_id=str(row[0]),
            status=ClipStatus(row[1]),
            clip_url=row[2],
            duration_sec=row[3],
            title=row[4],
            channel_login=row[5],
        )

    async def save_transcript(self, clip_id: str, payload: str) -> bool:
        """Persist a finished transcript so a rerun does not repeat ASR."""
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                """
                UPDATE clips
                SET transcript_json = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE clip_id = ?
                """,
                (payload, clip_id),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def load_transcript(self, clip_id: str) -> str | None:
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                "SELECT transcript_json FROM clips WHERE clip_id = ?",
                (clip_id,),
            )
            row = await cursor.fetchone()
        if row is None or row[0] is None:
            return None
        return str(row[0])

    async def get_status(self, clip_id: str) -> ClipStatus | None:
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                "SELECT status FROM clips WHERE clip_id = ?",
                (clip_id,),
            )
            row = await cursor.fetchone()
        return ClipStatus(row[0]) if row else None

    async def transition(
        self,
        clip_id: str,
        target: ClipStatus | str,
        *,
        rejection_reason: str | None = None,
    ) -> bool:
        target_status = ClipStatus(target)
        async with aiosqlite.connect(self.database_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                "SELECT status FROM clips WHERE clip_id = ?",
                (clip_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                await db.rollback()
                return False

            current_status = ClipStatus(row[0])
            if current_status == target_status:
                await db.rollback()
                return True

            assert_transition(current_status, target_status)
            await db.execute(
                """
                UPDATE clips
                SET status = ?,
                    rejection_reason = CASE WHEN ? IS NULL THEN rejection_reason ELSE ? END,
                    sent_to_admin_at = CASE
                        WHEN ? = 'sent_to_admin' AND sent_to_admin_at IS NULL
                        THEN strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                        ELSE sent_to_admin_at
                    END,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE clip_id = ?
                """,
                (
                    target_status.value,
                    rejection_reason,
                    rejection_reason,
                    target_status.value,
                    clip_id,
                ),
            )
            await db.execute(
                """
                INSERT INTO events(clip_id, status, stage, event_type, payload_json)
                VALUES (?, ?, ?, 'status_transition', ?)
                """,
                (
                    clip_id,
                    target_status.value,
                    target_status.value,
                    json.dumps({"from": current_status.value, "to": target_status.value}),
                ),
            )
            await db.commit()
            return True

    async def mark_sent_to_admin(
        self,
        clip_id: str,
        *,
        chat_id: int,
        message_id: int,
        caption: str,
    ) -> bool:
        """Attach a sent moderation card to a new clip and mark it for review."""
        async with aiosqlite.connect(self.database_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                "SELECT status FROM clips WHERE clip_id = ?",
                (clip_id,),
            )
            row = await cursor.fetchone()
            if row is None or ClipStatus(row[0]) is not ClipStatus.NEW:
                await db.rollback()
                return False
            cursor = await db.execute(
                """
                UPDATE clips
                SET status = ?,
                    sent_to_admin_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                    card_chat_id = ?,
                    card_message_id = ?,
                    card_caption = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE clip_id = ? AND status = ?
                """,
                (
                    ClipStatus.SENT_TO_ADMIN.value,
                    chat_id,
                    message_id,
                    caption,
                    clip_id,
                    ClipStatus.NEW.value,
                ),
            )
            if cursor.rowcount != 1:
                await db.rollback()
                return False
            await db.execute(
                """
                INSERT INTO events(clip_id, status, stage, event_type, payload_json)
                VALUES (?, ?, ?, 'status_transition', ?)
                """,
                (
                    clip_id,
                    ClipStatus.SENT_TO_ADMIN.value,
                    ClipStatus.SENT_TO_ADMIN.value,
                    json.dumps(
                        {
                            "from": ClipStatus.NEW.value,
                            "to": ClipStatus.SENT_TO_ADMIN.value,
                        }
                    ),
                ),
            )
            await db.commit()
            return True

    async def expire_candidates(
        self,
        ttl_hours: int,
        limit: int = 50,
    ) -> list[ExpiredCandidate]:
        """Reject moderation cards left unanswered for longer than the TTL."""
        if ttl_hours < 1:
            raise ValueError("ttl_hours must be at least 1")
        if limit < 1:
            raise ValueError("limit must be at least 1")

        expired: list[ExpiredCandidate] = []
        async with aiosqlite.connect(self.database_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                """
                SELECT clip_id, card_chat_id, card_message_id, card_caption
                FROM clips
                WHERE status = ?
                  AND sent_to_admin_at IS NOT NULL
                  AND sent_to_admin_at <= strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?)
                ORDER BY sent_to_admin_at
                LIMIT ?
                """,
                (
                    ClipStatus.SENT_TO_ADMIN.value,
                    f"-{ttl_hours} hours",
                    limit,
                ),
            )
            rows = await cursor.fetchall()
            for clip_id, chat_id, message_id, caption in rows:
                cursor = await db.execute(
                    """
                    UPDATE clips
                    SET status = ?,
                        rejection_reason = 'expired',
                        updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    WHERE clip_id = ? AND status = ?
                    """,
                    (
                        ClipStatus.REJECTED.value,
                        clip_id,
                        ClipStatus.SENT_TO_ADMIN.value,
                    ),
                )
                if cursor.rowcount != 1:
                    continue
                await db.execute(
                    """
                    INSERT INTO events(clip_id, status, stage, event_type, payload_json)
                    VALUES (?, ?, ?, 'status_transition', ?)
                    """,
                    (
                        clip_id,
                        ClipStatus.REJECTED.value,
                        ClipStatus.REJECTED.value,
                        json.dumps(
                            {
                                "from": ClipStatus.SENT_TO_ADMIN.value,
                                "to": ClipStatus.REJECTED.value,
                                "reason": "expired",
                            }
                        ),
                    ),
                )
                expired.append(
                    ExpiredCandidate(
                        clip_id=str(clip_id),
                        chat_id=chat_id,
                        message_id=message_id,
                        caption=caption,
                    )
                )
            await db.commit()
        return expired

    async def release_expired_claims(self, claim_ttl_minutes: int) -> int:
        if claim_ttl_minutes < 1:
            raise ValueError("claim_ttl_minutes must be at least 1")
        async with aiosqlite.connect(self.database_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                """
                UPDATE clips
                SET worker_claim = NULL, claimed_at = NULL
                WHERE worker_claim IS NOT NULL
                  AND claimed_at < strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?)
                """,
                (f"-{claim_ttl_minutes} minutes",),
            )
            released = cursor.rowcount
            await db.commit()
        return released

    async def claim_next(
        self,
        worker_claim: str,
        statuses: tuple[ClipStatus, ...],
        claim_ttl_minutes: int = 15,
    ) -> str | None:
        if not statuses:
            return None
        if claim_ttl_minutes < 1:
            raise ValueError("claim_ttl_minutes must be at least 1")
        placeholders = ", ".join("?" for _ in statuses)
        values: tuple[Any, ...] = tuple(status.value for status in statuses)
        async with aiosqlite.connect(self.database_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(
                """
                UPDATE clips
                SET worker_claim = NULL, claimed_at = NULL
                WHERE worker_claim IS NOT NULL
                  AND claimed_at < strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?)
                """,
                (f"-{claim_ttl_minutes} minutes",),
            )
            cursor = await db.execute(
                f"""
                SELECT clip_id
                FROM clips
                WHERE status IN ({placeholders}) AND worker_claim IS NULL
                ORDER BY created_record_at
                LIMIT 1
                """,
                values,
            )
            row = await cursor.fetchone()
            if row is None:
                await db.commit()
                return None
            clip_id = row[0]
            cursor = await db.execute(
                """
                UPDATE clips
                SET worker_claim = ?,
                    claimed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                    attempt_count = attempt_count + 1
                WHERE clip_id = ? AND worker_claim IS NULL
                """,
                (worker_claim, clip_id),
            )
            if cursor.rowcount != 1:
                await db.rollback()
                return None
            await db.commit()
            return clip_id

    async def finish_attempt(
        self,
        clip_id: str,
        worker_claim: str,
        *,
        max_attempts: int,
        error: str | None = None,
    ) -> AttemptResult | None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        async with aiosqlite.connect(self.database_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                """
                SELECT status, attempt_count
                FROM clips
                WHERE clip_id = ? AND worker_claim = ?
                """,
                (clip_id, worker_claim),
            )
            row = await cursor.fetchone()
            if row is None:
                await db.rollback()
                return None

            status = ClipStatus(row[0])
            attempt_count = int(row[1])
            failed = error is not None and attempt_count >= max_attempts
            if failed:
                assert_transition(status, ClipStatus.FAILED)
                await db.execute(
                    """
                    UPDATE clips
                    SET status = ?, worker_claim = NULL, claimed_at = NULL,
                        updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    WHERE clip_id = ?
                    """,
                    (ClipStatus.FAILED.value, clip_id),
                )
            else:
                await db.execute(
                    """
                    UPDATE clips
                    SET worker_claim = NULL, claimed_at = NULL,
                        attempt_count = CASE WHEN ? IS NULL THEN 0 ELSE attempt_count END,
                        updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    WHERE clip_id = ?
                    """,
                    (error, clip_id),
                )

            if error is not None:
                await db.execute(
                    """
                    INSERT INTO events(clip_id, status, stage, event_type, payload_json, error)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clip_id,
                        ClipStatus.FAILED.value if failed else status.value,
                        status.value,
                        "worker_failed" if failed else "worker_attempt_failed",
                        json.dumps(
                            {"attempt": attempt_count, "max_attempts": max_attempts}
                        ),
                        error,
                    ),
                )
            await db.commit()
        return AttemptResult(attempt_count=attempt_count, failed=failed)

    async def release_claim(self, clip_id: str, worker_claim: str) -> bool:
        async with aiosqlite.connect(self.database_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                """
                UPDATE clips
                SET worker_claim = NULL, claimed_at = NULL
                WHERE clip_id = ? AND worker_claim = ?
                """,
                (clip_id, worker_claim),
            )
            changed = cursor.rowcount == 1
            await db.commit()
            return changed
