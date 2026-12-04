from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any

import aiosqlite

from shorteditor.core.statuses import ClipStatus, RenderStatus, assert_transition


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


@dataclass(frozen=True)
class ClipRecord:
    clip_id: str
    status: ClipStatus
    clip_url: str | None
    duration_sec: float | None
    title: str | None
    channel_login: str | None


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
        return (
            self.text_override is None
            and self.subtitles_mode is None
            and self.hook_text is None
        )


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


_RENDER_COLUMNS = (
    "clip_id, version, status, file_path, width, height, fps, duration_sec, "
    "size_bytes, crf, subtitles_mode, hook_text, comment"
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
                    f"SELECT clip_id FROM clips WHERE clip_id IN ({placeholders})"
                    f"{status_clause}",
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
                "DELETE FROM events WHERE created_at < "
                "strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?)",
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
            await db.execute("BEGIN IMMEDIATE")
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
    ) -> bool:
        """Record a finished render version so it can be delivered or re-used."""
        async with aiosqlite.connect(self.database_path) as db:
            cursor = await db.execute(
                """
                UPDATE renders
                SET status = ?, file_path = ?, width = ?, height = ?, fps = ?,
                    duration_sec = ?, size_bytes = ?, crf = ?,
                    subtitles_mode = ?, hook_text = ?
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
                    clip_id,
                    version,
                ),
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
    ) -> bool:
        """Store overrides and send the clip back to `rendering` without ASR.

        `sent_for_review -> revision -> rendering` happens in one transaction so a
        crash can never leave the clip in `revision`, which no worker step owns.
        """
        async with aiosqlite.connect(self.database_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                "SELECT status FROM clips WHERE clip_id = ?",
                (clip_id,),
            )
            row = await cursor.fetchone()
            if row is None or ClipStatus(row[0]) is not ClipStatus.SENT_FOR_REVIEW:
                await db.rollback()
                return False

            assert_transition(ClipStatus.SENT_FOR_REVIEW, ClipStatus.REVISION)
            assert_transition(ClipStatus.REVISION, ClipStatus.RENDERING)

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
                SET status = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                WHERE clip_id = ?
                """,
                (ClipStatus.RENDERING.value, clip_id),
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
            for source, target in (
                (ClipStatus.SENT_FOR_REVIEW, ClipStatus.REVISION),
                (ClipStatus.REVISION, ClipStatus.RENDERING),
            ):
                await db.execute(
                    """
                    INSERT INTO events(clip_id, status, stage, event_type, payload_json)
                    VALUES (?, ?, ?, 'status_transition', ?)
                    """,
                    (
                        clip_id,
                        target.value,
                        target.value,
                        json.dumps(
                            {"from": source.value, "to": target.value, "comment": comment}
                        ),
                    ),
                )
            await db.commit()
            return True
