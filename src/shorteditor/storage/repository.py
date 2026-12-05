from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from itertools import islice
from pathlib import Path
from typing import Any

import aiosqlite

from shorteditor.core.statuses import ClipStatus, RenderStatus, assert_transition


async def begin_immediate(db: aiosqlite.Connection, *, attempts: int = 3) -> None:
    """`BEGIN IMMEDIATE` with a short retry for transient lock/readonly errors.

    The journal is a rollback journal, not WAL (D-061), but a second writer can
    still hold the lock for a few milliseconds: `SQLITE_BUSY` and the rarer
    `SQLITE_READONLY` after an interrupted connection are transient, so a short
    backoff is enough; anything else is re-raised immediately.
    """
    for attempt in range(1, attempts + 1):
        try:
            await db.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            transient = "readonly" in message or "locked" in message
            if not transient or attempt == attempts:
                raise
            await asyncio.sleep(0.05 * attempt)


@dataclass(frozen=True)
class AttemptResult:
    attempt_count: int
    failed: bool


@dataclass(frozen=True, slots=True)
class Publication:
    """Where a finished render is durably stored."""

    chat_id: int
    message_id: int
    file_id: str
    url: str


@dataclass(frozen=True)
class ExpiredCandidate:
    clip_id: str
    chat_id: int | None
    message_id: int | None
    caption: str | None


@dataclass(frozen=True, slots=True)
class DigestCounts:
    """Суточные числа для сводки админу (SPEC §3.9, S4-03)."""

    found: int
    approved: int
    published: int
    rejected: int
    expired: int
    failed: int

    def as_dict(self) -> dict[str, int]:
        return {
            "found": self.found,
            "approved": self.approved,
            "published": self.published,
            "rejected": self.rejected,
            "expired": self.expired,
            "failed": self.failed,
        }


class ClaimStatus(str, Enum):
    """Result of an admin trying to take a moderation card."""

    TAKEN = "taken"
    BUSY = "busy"
    ALREADY_TAKEN = "already_taken"
    NOT_AVAILABLE = "not_available"
    NOT_FOUND = "not_found"


@dataclass(frozen=True)
class ClaimResult:
    status: ClaimStatus
    clip_id: str
    owner_id: int | None = None
    owner_name: str | None = None
    title: str | None = None


@dataclass(frozen=True)
class ClaimedClip:
    """A clip whose claim expired and is free again."""

    clip_id: str
    status: ClipStatus
    owner_id: int | None
    owner_name: str | None
    title: str | None


@dataclass(frozen=True)
class CardRef:
    """A delivered copy of a moderation card."""

    chat_id: int
    message_id: int
    caption: str | None
    stage: str


@dataclass(frozen=True)
class DecisionResult:
    """Outcome of an owner-only moderation decision."""

    outcome: str
    owner_name: str | None = None


@dataclass(frozen=True)
class ClipRecord:
    clip_id: str
    status: ClipStatus
    clip_url: str | None
    duration_sec: float | None
    title: str | None
    channel_login: str | None
    owner_id: int | None = None
    owner_name: str | None = None
    claim_deadline: str | None = None
    # Поля сообщения в канале-хранилище после публикации (SPEC §3.8, S4-01/03).
    storage_chat_id: int | None = None
    storage_message_id: int | None = None
    storage_file_id: str | None = None
    storage_url: str | None = None
    # Язык, подтверждённый по речи до модерации (S6-01), не метка Twitch.
    language: str | None = None


@dataclass(frozen=True)
class RenderOptions:
    """Admin overrides for the next render (moderation #2 «На переделку»).

    ``None`` means "keep the configured default"; an empty ``hook_text`` means
    "remove the hook".
    """

    text_override: str | None = None
    subtitles_mode: str | None = None
    hook_text: str | None = None

    def is_empty(self) -> bool:
        return self.text_override is None and self.subtitles_mode is None and self.hook_text is None


@dataclass(frozen=True)
class DubRecord:
    """One version of the Russian dub track (S6-04, schema v8)."""

    clip_id: str
    version: int
    status: str
    source_language: str | None = None
    target_language: str | None = None
    tts_provider: str | None = None
    voice: str | None = None
    voice_gender: str | None = None
    translation_path: str | None = None
    audio_path: str | None = None
    metrics_json: str | None = None


@dataclass(frozen=True)
class RenderRecord:
    clip_id: str
    version: int
    status: RenderStatus
    file_path: str | None
    width: int | None
    height: int | None
    fps: str | None
    duration_sec: float | None
    size_bytes: int | None
    crf: int | None
    subtitles_mode: str | None
    hook_text: str | None
    comment: str | None
    video_codec: str | None = None
    audio_codec: str | None = None


_RENDER_COLUMNS = (
    "clip_id, version, status, file_path, width, height, fps, duration_sec, "
    "size_bytes, crf, subtitles_mode, hook_text, comment, video_codec, audio_codec"
)


def _render_record(row: tuple[Any, ...]) -> RenderRecord:
    return RenderRecord(
        clip_id=str(row[0]),
        version=int(row[1]),
        status=RenderStatus(row[2]),
        file_path=row[3],
        width=row[4],
        height=row[5],
        fps=row[6],
        duration_sec=row[7],
        size_bytes=row[8],
        crf=row[9],
        subtitles_mode=row[10],
        hook_text=row[11],
        comment=row[12],
        video_codec=row[13],
        audio_codec=row[14],
    )


class ClipRepository:
    def __init__(self, database_path: str | Path) -> None:
        self.database_path = str(database_path)

    async def create_clip(
        self,
        clip_id: str,
        *,
        status: ClipStatus | str = ClipStatus.NEW,
        rejection_reason: str | None = None,
        **fields: Any,
    ) -> bool:
        """Insert a clip row once; ``False`` means it already existed.

        ``status`` and ``rejection_reason`` let the parser persist rejects that
        happen before moderation (for example a foreign-language clip), so the
        next poll treats them as duplicates instead of downloading the audio
        again.
        """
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
            "language",
        }
        extra = set(fields) - allowed
        if extra:
            raise ValueError(f"Unknown clip fields: {sorted(extra)}")

        columns = ["clip_id", "status", *fields]
        values = [clip_id, ClipStatus(status).value, *(fields[key] for key in fields)]
        if rejection_reason is not None:
            columns.append("rejection_reason")
            values.append(rejection_reason)
        placeholders = ", ".join("?" for _ in columns)
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                f"INSERT OR IGNORE INTO clips ({', '.join(columns)}) VALUES ({placeholders})",
                values,
            )
            await db.commit()
            return cursor.rowcount > 0

    async def existing_clip_ids(
        self,
        clip_ids: Iterable[str],
        *,
        skip_new: bool = False,
    ) -> set[str]:
        """Return the subset of `clip_ids` already stored.

        `skip_new=True` ignores rows that never got a moderation card (for
        example because every admin chat was unreachable). Such clips are
        retried on the next poll instead of being lost as duplicates.
        """
        existing: set[str] = set()
        ids = iter(clip_ids)
        status_clause = " AND status <> 'new'" if skip_new else ""
        async with aiosqlite.connect(self.database_path) as db:
            while chunk := list(islice(ids, 500)):
                placeholders = ", ".join("?" for _ in chunk)
                cursor = await db.execute(
                    f"SELECT clip_id FROM clips WHERE clip_id IN ({placeholders}){status_clause}",
                    chunk,
                )
                existing.update(row[0] for row in await cursor.fetchall())
        return existing

    async def cleanup_old_records(self, days: int) -> tuple[int, int]:
        """Delete clip rows and events older than `days`.

        Returns ``(deleted_clips, deleted_events)``. Events are removed first
        so no transition log keeps a dangling reference to a deleted clip.
        """
        if days < 1:
            raise ValueError("days must be at least 1")
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                "DELETE FROM events WHERE created_at < strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?)",
                (f"-{days} days",),
            )
            deleted_events = cursor.rowcount
            cursor = await db.execute(
                "DELETE FROM clips WHERE created_record_at < "
                "strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?)",
                (f"-{days} days",),
            )
            deleted_clips = cursor.rowcount
            await db.commit()
        return deleted_clips, deleted_events

    async def digest_counts(self, *, hours: int = 24) -> DigestCounts:
        """Counts for the daily digest: found/approved/published + rejected split.

        `expired` is kept apart from admin rejections: a candidate nobody looked
        at is not a decision (SPEC §3.9).
        """
        if hours < 1:
            raise ValueError("hours must be at least 1")
        window = f"-{hours} hours"
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                """
                SELECT
                  (SELECT COUNT(*) FROM clips
                    WHERE created_record_at >= strftime('%Y-%m-%dT%H:%M:%fZ', 'now', :window)),
                  (SELECT COUNT(*) FROM events
                    WHERE event_type = 'status_transition'
                      AND status = :approved
                      AND created_at >= strftime('%Y-%m-%dT%H:%M:%fZ', 'now', :window)),
                  (SELECT COUNT(*) FROM clips
                    WHERE status = :published
                      AND published_at >= strftime('%Y-%m-%dT%H:%M:%fZ', 'now', :window)),
                  (SELECT COUNT(*) FROM clips
                    WHERE status = :rejected
                      AND COALESCE(rejection_reason, '') <> 'expired'
                      AND updated_at >= strftime('%Y-%m-%dT%H:%M:%fZ', 'now', :window)),
                  (SELECT COUNT(*) FROM clips
                    WHERE status = :rejected
                      AND rejection_reason = 'expired'
                      AND updated_at >= strftime('%Y-%m-%dT%H:%M:%fZ', 'now', :window)),
                  (SELECT COUNT(*) FROM clips
                    WHERE status = :failed
                      AND updated_at >= strftime('%Y-%m-%dT%H:%M:%fZ', 'now', :window))
                """,
                {
                    "window": window,
                    "approved": ClipStatus.APPROVED.value,
                    "published": ClipStatus.PUBLISHED.value,
                    "rejected": ClipStatus.REJECTED.value,
                    "failed": ClipStatus.FAILED.value,
                },
            )
            row = await cursor.fetchone()
        found, approved, published, rejected, expired, failed = (int(value) for value in row)
        return DigestCounts(
            found=found,
            approved=approved,
            published=published,
            rejected=rejected,
            expired=expired,
            failed=failed,
        )

    async def get_clip(self, clip_id: str) -> ClipRecord | None:
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                """
                SELECT clip_id, status, clip_url, duration_sec, title, channel_login,
                       owner_id, owner_name, claim_deadline,
                       storage_chat_id, storage_message_id, storage_file_id, storage_url,
                       language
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
            owner_id=row[6],
            owner_name=row[7],
            claim_deadline=row[8],
            storage_chat_id=row[9],
            storage_message_id=row[10],
            storage_file_id=row[11],
            storage_url=row[12],
            language=row[13],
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
            await begin_immediate(db)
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
                    claim_deadline = NULL,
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
            await begin_immediate(db)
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

    async def record_cards(
        self,
        clip_id: str,
        stage: str,
        cards: Iterable[tuple[int, int, str | None]],
    ) -> None:
        """Remember every delivered copy so later updates reach all admins."""
        rows = [
            (clip_id, stage, chat_id, message_id, caption) for chat_id, message_id, caption in cards
        ]
        if not rows:
            return
        async with aiosqlite.connect(self.database_path) as db:
            await db.executemany(
                """
                INSERT INTO clip_cards(clip_id, stage, chat_id, message_id, caption)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(clip_id, stage, chat_id) DO UPDATE SET
                    message_id = excluded.message_id,
                    caption = excluded.caption
                """,
                rows,
            )
            await db.commit()

    async def card_refs(self, clip_id: str, stage: str | None = None) -> list[CardRef]:
        async with aiosqlite.connect(self.database_path) as db:
            if stage is None:
                cursor = await db.execute(
                    """
                    SELECT chat_id, message_id, caption, stage
                    FROM clip_cards
                    WHERE clip_id = ?
                    ORDER BY created_at, chat_id
                    """,
                    (clip_id,),
                )
            else:
                cursor = await db.execute(
                    """
                    SELECT chat_id, message_id, caption, stage
                    FROM clip_cards
                    WHERE clip_id = ? AND stage = ?
                    ORDER BY created_at, chat_id
                    """,
                    (clip_id, stage),
                )
            rows = await cursor.fetchall()
        return [
            CardRef(
                chat_id=int(row[0]),
                message_id=int(row[1]),
                caption=row[2],
                stage=str(row[3]),
            )
            for row in rows
        ]

    async def claim_clip(
        self,
        clip_id: str,
        admin_id: int,
        admin_name: str,
        *,
        ttl_minutes: int,
    ) -> ClaimResult:
        """Atomically make ``admin_id`` the owner of a moderation card.

        Only the first admin wins: the partial unique index
        ``idx_clips_active_owner`` rejects a second active claim by the same
        admin, and the status check rejects a card that is already processed.
        """
        if ttl_minutes < 1:
            raise ValueError("ttl_minutes must be at least 1")
        async with aiosqlite.connect(self.database_path) as db:
            await begin_immediate(db)
            # Просроченный claim этого админа не должен блокировать новый:
            # фоновый скан может ещё не успеть его снять.
            await db.execute(
                """
                UPDATE clips
                SET owner_id = NULL,
                    owner_name = NULL,
                    admin_claimed_at = NULL,
                    claim_deadline = NULL,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE owner_id = ?
                  AND claim_deadline IS NOT NULL
                  AND claim_deadline <= strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                """,
                (admin_id,),
            )
            cursor = await db.execute(
                """
                SELECT status, owner_id, owner_name, title,
                       claim_deadline IS NOT NULL
                       AND claim_deadline > strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                       AS active
                FROM clips
                WHERE clip_id = ?
                """,
                (clip_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                await db.rollback()
                return ClaimResult(ClaimStatus.NOT_FOUND, clip_id)
            status = ClipStatus(row[0])
            owner_id = row[1]
            owner_name = row[2]
            title = row[3]
            active = bool(row[4])
            if status is not ClipStatus.SENT_TO_ADMIN:
                await db.rollback()
                return ClaimResult(
                    ClaimStatus.NOT_AVAILABLE,
                    clip_id,
                    owner_id=owner_id,
                    owner_name=owner_name,
                    title=title,
                )
            if active and owner_id is not None and int(owner_id) != admin_id:
                await db.rollback()
                return ClaimResult(
                    ClaimStatus.ALREADY_TAKEN,
                    clip_id,
                    owner_id=int(owner_id),
                    owner_name=owner_name,
                    title=title,
                )
            busy_cursor = await db.execute(
                """
                SELECT title FROM clips
                WHERE owner_id = ?
                  AND clip_id <> ?
                  AND claim_deadline IS NOT NULL
                  AND claim_deadline > strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                LIMIT 1
                """,
                (admin_id, clip_id),
            )
            busy_row = await busy_cursor.fetchone()
            if busy_row is not None:
                await db.rollback()
                return ClaimResult(
                    ClaimStatus.BUSY,
                    clip_id,
                    owner_id=admin_id,
                    owner_name=admin_name,
                    title=busy_row[0],
                )
            try:
                await db.execute(
                    """
                    UPDATE clips
                    SET owner_id = ?,
                        owner_name = ?,
                        admin_claimed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                        claim_deadline = strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?),
                        updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    WHERE clip_id = ?
                    """,
                    (admin_id, admin_name, f"+{ttl_minutes} minutes", clip_id),
                )
            except sqlite3.IntegrityError:
                await db.rollback()
                busy = await self.find_active_claim(admin_id)
                return ClaimResult(
                    ClaimStatus.BUSY,
                    clip_id,
                    owner_id=admin_id,
                    owner_name=admin_name,
                    title=busy.title if busy is not None else None,
                )
            await db.execute(
                """
                INSERT INTO events(clip_id, status, stage, event_type, payload_json)
                VALUES (?, ?, ?, 'admin_claim', ?)
                """,
                (
                    clip_id,
                    status.value,
                    "moderation",
                    json.dumps({"admin_id": admin_id, "admin_name": admin_name}),
                ),
            )
            await db.commit()
        return ClaimResult(
            ClaimStatus.TAKEN,
            clip_id,
            owner_id=admin_id,
            owner_name=admin_name,
            title=title,
        )

    async def touch_claim(self, clip_id: str, admin_id: int, *, ttl_minutes: int) -> bool:
        """Extend the claim after an owner action; ``False`` means not the owner."""
        if ttl_minutes < 1:
            raise ValueError("ttl_minutes must be at least 1")
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                """
                UPDATE clips
                SET claim_deadline = strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?),
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE clip_id = ?
                  AND owner_id = ?
                  AND claim_deadline IS NOT NULL
                """,
                (f"+{ttl_minutes} minutes", clip_id, admin_id),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def release_admin_claim(self, clip_id: str) -> bool:
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                """
                UPDATE clips
                SET owner_id = NULL,
                    owner_name = NULL,
                    admin_claimed_at = NULL,
                    claim_deadline = NULL,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE clip_id = ?
                """,
                (clip_id,),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def expire_admin_claims(self, *, limit: int = 50) -> list[ClaimedClip]:
        """Free cards whose owner did not act within the claim timeout."""
        if limit < 1:
            raise ValueError("limit must be at least 1")
        expired: list[ClaimedClip] = []
        async with aiosqlite.connect(self.database_path) as db:
            await begin_immediate(db)
            cursor = await db.execute(
                """
                SELECT clip_id, status, owner_id, owner_name, title
                FROM clips
                WHERE claim_deadline IS NOT NULL
                  AND claim_deadline <= strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                  AND status = ?
                ORDER BY claim_deadline
                LIMIT ?
                """,
                (
                    ClipStatus.SENT_TO_ADMIN.value,
                    limit,
                ),
            )
            rows = await cursor.fetchall()
            for clip_id, status, owner_id, owner_name, title in rows:
                await db.execute(
                    """
                    UPDATE clips
                    SET owner_id = NULL,
                        owner_name = NULL,
                        admin_claimed_at = NULL,
                        claim_deadline = NULL,
                        updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    WHERE clip_id = ?
                    """,
                    (clip_id,),
                )
                await db.execute(
                    """
                    INSERT INTO events(clip_id, status, stage, event_type, payload_json)
                    VALUES (?, ?, 'moderation', 'admin_claim_expired', ?)
                    """,
                    (
                        clip_id,
                        status,
                        json.dumps({"admin_id": owner_id, "admin_name": owner_name}),
                    ),
                )
                expired.append(
                    ClaimedClip(
                        clip_id=str(clip_id),
                        status=ClipStatus(status),
                        owner_id=owner_id,
                        owner_name=owner_name,
                        title=title,
                    )
                )
            await db.commit()
        return expired

    async def find_active_claim(self, admin_id: int) -> ClipRecord | None:
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                """
                SELECT clip_id, status, clip_url, duration_sec, title, channel_login,
                       owner_id, owner_name, claim_deadline
                FROM clips
                WHERE owner_id = ?
                  AND claim_deadline IS NOT NULL
                  AND claim_deadline > strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                LIMIT 1
                """,
                (admin_id,),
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
            owner_id=row[6],
            owner_name=row[7],
            claim_deadline=row[8],
        )

    async def busy_admin_ids(self, admin_ids: Iterable[int]) -> set[int]:
        ids = tuple(int(value) for value in admin_ids)
        if not ids:
            return set()
        placeholders = ", ".join("?" for _ in ids)
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                f"""
                SELECT DISTINCT owner_id
                FROM clips
                WHERE owner_id IN ({placeholders})
                  AND claim_deadline IS NOT NULL
                  AND claim_deadline > strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                """,
                ids,
            )
            rows = await cursor.fetchall()
        return {int(row[0]) for row in rows if row[0] is not None}

    async def is_owner(self, clip_id: str, admin_id: int) -> bool:
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                """
                SELECT 1 FROM clips
                WHERE clip_id = ?
                  AND owner_id = ?
                  AND status IN (?, ?)
                """,
                (
                    clip_id,
                    admin_id,
                    ClipStatus.SENT_TO_ADMIN.value,
                    ClipStatus.SENT_FOR_REVIEW.value,
                ),
            )
            row = await cursor.fetchone()
        return row is not None

    async def decide_clip(
        self,
        clip_id: str,
        target: ClipStatus | str,
        *,
        actor_id: int,
        actor_name: str,
        rejection_reason: str | None = None,
    ) -> DecisionResult:
        """Owner-only approve/reject, atomically with clearing the claim."""
        target_status = ClipStatus(target)
        if target_status not in {ClipStatus.APPROVED, ClipStatus.REJECTED}:
            raise ValueError(f"unsupported decision target: {target_status.value}")
        async with aiosqlite.connect(self.database_path) as db:
            await begin_immediate(db)
            cursor = await db.execute(
                """
                SELECT status, owner_id, owner_name
                FROM clips
                WHERE clip_id = ?
                """,
                (clip_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                await db.rollback()
                return DecisionResult("not_found")
            current = ClipStatus(row[0])
            owner_id = row[1]
            owner_name = row[2]
            if current is target_status:
                await db.rollback()
                return DecisionResult("already", owner_name=owner_name)
            if current is not ClipStatus.SENT_TO_ADMIN:
                await db.rollback()
                return DecisionResult("invalid", owner_name=owner_name)
            if owner_id is not None and int(owner_id) != actor_id:
                await db.rollback()
                return DecisionResult("not_owner", owner_name=owner_name)

            assert_transition(current, target_status)
            await db.execute(
                """
                UPDATE clips
                SET status = ?,
                    owner_id = ?,
                    owner_name = ?,
                    rejection_reason = CASE WHEN ? IS NULL THEN rejection_reason ELSE ? END,
                    admin_claimed_at = NULL,
                    claim_deadline = NULL,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE clip_id = ?
                """,
                (
                    target_status.value,
                    actor_id,
                    actor_name,
                    rejection_reason,
                    rejection_reason,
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
                    json.dumps(
                        {
                            "from": current.value,
                            "to": target_status.value,
                            "actor_id": actor_id,
                            "actor_name": actor_name,
                        }
                    ),
                ),
            )
            await db.commit()
        return DecisionResult("applied", owner_name=actor_name)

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
            await begin_immediate(db)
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
                        owner_id = NULL,
                        owner_name = NULL,
                        admin_claimed_at = NULL,
                        claim_deadline = NULL,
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
            await begin_immediate(db)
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
            await begin_immediate(db)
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
            await begin_immediate(db)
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
                        json.dumps({"attempt": attempt_count, "max_attempts": max_attempts}),
                        error,
                    ),
                )
            await db.commit()
        return AttemptResult(attempt_count=attempt_count, failed=failed)

    async def release_claim(self, clip_id: str, worker_claim: str) -> bool:
        async with aiosqlite.connect(self.database_path) as db:
            await begin_immediate(db)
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

    async def save_render_options(self, clip_id: str, options: RenderOptions) -> None:
        """Store moderation #2 overrides applied by the next render."""
        async with aiosqlite.connect(self.database_path) as db:
            await db.execute(
                """
                INSERT INTO render_options(clip_id, text_override, subtitles_mode, hook_text)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(clip_id) DO UPDATE SET
                    text_override = excluded.text_override,
                    subtitles_mode = excluded.subtitles_mode,
                    hook_text = excluded.hook_text,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                """,
                (clip_id, options.text_override, options.subtitles_mode, options.hook_text),
            )
            await db.commit()

    async def load_render_options(self, clip_id: str) -> RenderOptions | None:
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                "SELECT text_override, subtitles_mode, hook_text FROM render_options WHERE clip_id = ?",
                (clip_id,),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return RenderOptions(text_override=row[0], subtitles_mode=row[1], hook_text=row[2])

    async def clear_render_options(self, clip_id: str) -> bool:
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                "DELETE FROM render_options WHERE clip_id = ?",
                (clip_id,),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def begin_render(self, clip_id: str) -> RenderRecord:
        """Open a new render version for the clip."""
        async with aiosqlite.connect(self.database_path) as db:
            await begin_immediate(db)
            cursor = await db.execute(
                "SELECT COALESCE(MAX(version), 0) FROM renders WHERE clip_id = ?",
                (clip_id,),
            )
            row = await cursor.fetchone()
            version = int(row[0]) + 1 if row else 1
            await db.execute(
                "INSERT INTO renders(clip_id, version, status) VALUES (?, ?, ?)",
                (clip_id, version, RenderStatus.RENDERING.value),
            )
            await db.commit()
        return RenderRecord(
            clip_id=clip_id,
            version=version,
            status=RenderStatus.RENDERING,
            file_path=None,
            width=None,
            height=None,
            fps=None,
            duration_sec=None,
            size_bytes=None,
            crf=None,
            subtitles_mode=None,
            hook_text=None,
            comment=None,
        )

    async def complete_render(
        self,
        clip_id: str,
        version: int,
        *,
        file_path: str,
        width: int,
        height: int,
        fps: str,
        duration_sec: float | None,
        size_bytes: int,
        crf: int,
        subtitles_mode: str,
        hook_text: str | None,
        video_codec: str | None = None,
        audio_codec: str | None = None,
    ) -> bool:
        """Record a finished render version so it can be delivered or re-used."""
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                """
                UPDATE renders
                SET status = ?, file_path = ?, width = ?, height = ?, fps = ?,
                    duration_sec = ?, size_bytes = ?, crf = ?,
                    subtitles_mode = ?, hook_text = ?,
                    video_codec = COALESCE(?, video_codec),
                    audio_codec = COALESCE(?, audio_codec)
                WHERE clip_id = ? AND version = ?
                """,
                (
                    RenderStatus.RENDERED.value,
                    file_path,
                    width,
                    height,
                    fps,
                    duration_sec,
                    size_bytes,
                    crf,
                    subtitles_mode,
                    hook_text,
                    video_codec,
                    audio_codec,
                    clip_id,
                    version,
                ),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def fail_render(self, clip_id: str, version: int, comment: str) -> bool:
        """Mark a version as failed so it is never reused or delivered."""
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                "UPDATE renders SET status = ?, comment = ? WHERE clip_id = ? AND version = ?",
                (RenderStatus.FAILED.value, comment, clip_id, version),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def mark_render_delivered(self, clip_id: str, version: int) -> bool:
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                "UPDATE renders SET status = ? WHERE clip_id = ? AND version = ?",
                (RenderStatus.AWAITING_REVIEW.value, clip_id, version),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def latest_render(self, clip_id: str) -> RenderRecord | None:
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                f"SELECT {_RENDER_COLUMNS} FROM renders WHERE clip_id = ? "
                "ORDER BY version DESC LIMIT 1",
                (clip_id,),
            )
            row = await cursor.fetchone()
        return _render_record(row) if row is not None else None

    async def list_renders(self, clip_id: str) -> list[RenderRecord]:
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                f"SELECT {_RENDER_COLUMNS} FROM renders WHERE clip_id = ? ORDER BY version",
                (clip_id,),
            )
            rows = await cursor.fetchall()
        return [_render_record(row) for row in rows]

    async def finish_review(
        self,
        clip_id: str,
        target: ClipStatus | str,
        *,
        comment: str | None = None,
        publication: Publication | None = None,
    ) -> bool:
        """Apply a moderation #2 decision (`published`/`rejected`) to the clip."""
        target_status = ClipStatus(target)
        if target_status not in {ClipStatus.PUBLISHED, ClipStatus.REJECTED}:
            raise ValueError(f"unsupported review target: {target_status.value}")

        async with aiosqlite.connect(self.database_path) as db:
            await begin_immediate(db)
            cursor = await db.execute(
                "SELECT status FROM clips WHERE clip_id = ?",
                (clip_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                await db.rollback()
                return False

            current_status = ClipStatus(row[0])
            if current_status is target_status:
                await db.rollback()
                return True
            if current_status is not ClipStatus.SENT_FOR_REVIEW:
                await db.rollback()
                return False

            assert_transition(current_status, target_status)
            await db.execute(
                """
                UPDATE clips
                SET status = ?,
                    rejection_reason = CASE WHEN ? IS NULL THEN rejection_reason ELSE ? END,
                    claim_deadline = NULL,
                    storage_chat_id = COALESCE(?, storage_chat_id),
                    storage_message_id = COALESCE(?, storage_message_id),
                    storage_file_id = COALESCE(?, storage_file_id),
                    storage_url = COALESCE(?, storage_url),
                    published_at = CASE
                        WHEN ? IS NOT NULL AND published_at IS NULL
                        THEN strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                        ELSE published_at
                    END,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE clip_id = ?
                """,
                (
                    target_status.value,
                    comment,
                    comment,
                    publication.chat_id if publication else None,
                    publication.message_id if publication else None,
                    publication.file_id if publication else None,
                    publication.url if publication else None,
                    publication.url if publication else None,
                    clip_id,
                ),
            )
            await db.execute(
                """
                UPDATE renders
                SET status = ?, comment = ?
                WHERE clip_id = ?
                  AND version = (SELECT MAX(version) FROM renders WHERE clip_id = ?)
                """,
                (target_status.value, comment, clip_id, clip_id),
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
                    json.dumps(
                        {
                            "from": current_status.value,
                            "to": target_status.value,
                            "comment": comment,
                            "publication": (
                                {
                                    "chat_id": publication.chat_id,
                                    "message_id": publication.message_id,
                                    "file_id": publication.file_id,
                                    "url": publication.url,
                                }
                                if publication
                                else None
                            ),
                        }
                    ),
                ),
            )
            await db.commit()
            return True

    async def request_revision(
        self,
        clip_id: str,
        *,
        options: RenderOptions,
        comment: str | None = None,
        target: ClipStatus = ClipStatus.RENDERING,
    ) -> bool:
        """Store overrides and send the clip back to `rendering` without ASR.

        `sent_for_review -> revision -> rendering` happens in one transaction so a
        crash can never leave the clip in `revision`, which no worker step owns.
        """
        async with aiosqlite.connect(self.database_path) as db:
            await begin_immediate(db)
            cursor = await db.execute(
                "SELECT status FROM clips WHERE clip_id = ?",
                (clip_id,),
            )
            row = await cursor.fetchone()
            if row is None or ClipStatus(row[0]) is not ClipStatus.SENT_FOR_REVIEW:
                await db.rollback()
                return False

            assert_transition(ClipStatus.SENT_FOR_REVIEW, ClipStatus.REVISION)
            assert_transition(ClipStatus.REVISION, target)

            await db.execute(
                """
                INSERT INTO render_options(clip_id, text_override, subtitles_mode, hook_text)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(clip_id) DO UPDATE SET
                    text_override = excluded.text_override,
                    subtitles_mode = excluded.subtitles_mode,
                    hook_text = excluded.hook_text,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                """,
                (clip_id, options.text_override, options.subtitles_mode, options.hook_text),
            )
            await db.execute(
                """
                UPDATE clips
                SET status = ?, claim_deadline = NULL, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE clip_id = ?
                """,
                (target.value, clip_id),
            )
            await db.execute(
                """
                UPDATE renders
                SET status = ?, comment = ?
                WHERE clip_id = ?
                  AND version = (SELECT MAX(version) FROM renders WHERE clip_id = ?)
                """,
                (RenderStatus.REVISION.value, comment, clip_id, clip_id),
            )
            for source, next_status in (
                (ClipStatus.SENT_FOR_REVIEW, ClipStatus.REVISION),
                (ClipStatus.REVISION, target),
            ):
                await db.execute(
                    """
                    INSERT INTO events(clip_id, status, stage, event_type, payload_json)
                    VALUES (?, ?, ?, 'status_transition', ?)
                    """,
                    (
                        clip_id,
                        next_status.value,
                        next_status.value,
                        json.dumps(
                            {
                                "from": source.value,
                                "to": next_status.value,
                                "comment": comment,
                            }
                        ),
                    ),
                )
            await db.commit()
            return True

    async def save_dub(self, record: DubRecord) -> None:
        """Insert or update one dub version; earlier versions stay untouched."""
        async with aiosqlite.connect(self.database_path) as db:
            await db.execute(
                """
                INSERT INTO dubs(
                    clip_id, version, status, source_language, target_language,
                    tts_provider, voice, voice_gender, translation_path,
                    audio_path, metrics_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(clip_id, version) DO UPDATE SET
                    status = excluded.status,
                    tts_provider = excluded.tts_provider,
                    voice = excluded.voice,
                    voice_gender = excluded.voice_gender,
                    translation_path = excluded.translation_path,
                    audio_path = excluded.audio_path,
                    metrics_json = excluded.metrics_json,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                """,
                (
                    record.clip_id,
                    record.version,
                    record.status,
                    record.source_language,
                    record.target_language,
                    record.tts_provider,
                    record.voice,
                    record.voice_gender,
                    record.translation_path,
                    record.audio_path,
                    record.metrics_json,
                ),
            )
            await db.commit()

    async def get_dub(self, clip_id: str, version: int | None = None) -> DubRecord | None:
        """Latest dub version, or an explicit one."""
        columns = (
            "clip_id, version, status, source_language, target_language, "
            "tts_provider, voice, voice_gender, translation_path, audio_path, "
            "metrics_json"
        )
        async with aiosqlite.connect(self.database_path) as db:
            if version is None:
                cursor = await db.execute(
                    f"SELECT {columns} FROM dubs WHERE clip_id = ? ORDER BY version DESC LIMIT 1",
                    (clip_id,),
                )
            else:
                cursor = await db.execute(
                    f"SELECT {columns} FROM dubs WHERE clip_id = ? AND version = ?",
                    (clip_id, version),
                )
            row = await cursor.fetchone()
        if row is None:
            return None
        return DubRecord(*row)

    async def next_dub_version(self, clip_id: str) -> int:
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                "SELECT COALESCE(MAX(version), 0) FROM dubs WHERE clip_id = ?",
                (clip_id,),
            )
            row = await cursor.fetchone()
        return int(row[0]) + 1 if row else 1
