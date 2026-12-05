from __future__ import annotations

from pathlib import Path

import aiosqlite

# v7: `clips.language` (S6-01). v8: таблица `dubs` с составным PRIMARY KEY
# (clip_id, version) — переделка создаёт новую версию, не затирая прежнюю.
SCHEMA_VERSION = 8


async def initialize_database(database_path: str | Path) -> None:
    path = Path(database_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        # Rollback journal, not WAL: on Windows two connections opening at the
        # same moment race to recreate `-shm` after the last connection closed,
        # and the loser gets SQLITE_READONLY ("attempt to write a readonly
        # database"). The database is a few hundred kilobytes with millisecond
        # writes, so WAL buys nothing here — see D-061.
        await db.execute("PRAGMA journal_mode = DELETE")
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS clips (
                clip_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                title TEXT,
                channel_login TEXT,
                channel_name TEXT,
                category_id TEXT,
                category_name TEXT,
                language TEXT,
                clip_url TEXT,
                duration_sec REAL,
                views INTEGER,
                created_at TEXT,
                storage_chat_id INTEGER,
                storage_message_id INTEGER,
                storage_file_id TEXT,
                storage_url TEXT,
                published_at TEXT,
                sent_to_admin_at TEXT,
                card_chat_id INTEGER,
                card_message_id INTEGER,
                card_caption TEXT,
                owner_id INTEGER,
                owner_name TEXT,
                admin_claimed_at TEXT,
                claim_deadline TEXT,
                rejection_reason TEXT,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                worker_claim TEXT,
                claimed_at TEXT,
                transcript_json TEXT,
                created_record_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            )
            """
        )
        existing = await db.execute("PRAGMA table_info(clips)")
        columns = {row[1] for row in await existing.fetchall()}
        for name, definition in (
            ("sent_to_admin_at", "TEXT"),
            ("card_chat_id", "INTEGER"),
            ("card_message_id", "INTEGER"),
            ("card_caption", "TEXT"),
            ("owner_id", "INTEGER"),
            ("owner_name", "TEXT"),
            ("admin_claimed_at", "TEXT"),
            ("claim_deadline", "TEXT"),
            ("rejection_reason", "TEXT"),
            ("worker_claim", "TEXT"),
            ("claimed_at", "TEXT"),
            ("storage_chat_id", "INTEGER"),
            ("storage_message_id", "INTEGER"),
            ("storage_file_id", "TEXT"),
            ("storage_url", "TEXT"),
            ("published_at", "TEXT"),
            ("language", "TEXT"),
        ):
            if name not in columns:
                await db.execute(f"ALTER TABLE clips ADD COLUMN {name} {definition}")

        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_clips_status_sent_at ON clips(status, sent_to_admin_at)"
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS clip_cards (
                clip_id TEXT NOT NULL,
                stage TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                caption TEXT,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                PRIMARY KEY (clip_id, stage, chat_id),
                FOREIGN KEY (clip_id) REFERENCES clips(clip_id) ON DELETE CASCADE
            )
            """
        )
        # Один админ — один активный перехват. `claim_deadline` очищается при
        # решении/тайм-ауте, поэтому индекс не мешает брать следующие клипы.
        await db.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_clips_active_owner
            ON clips(owner_id)
            WHERE owner_id IS NOT NULL AND claim_deadline IS NOT NULL
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS renders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                clip_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                status TEXT NOT NULL,
                comment TEXT,
                file_path TEXT,
                width INTEGER,
                height INTEGER,
                fps TEXT,
                duration_sec REAL,
                video_codec TEXT,
                audio_codec TEXT,
                size_bytes INTEGER,
                crf INTEGER,
                subtitles_mode TEXT,
                hook_text TEXT,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                UNIQUE(clip_id, version),
                FOREIGN KEY (clip_id) REFERENCES clips(clip_id) ON DELETE CASCADE
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                clip_id TEXT,
                status TEXT,
                stage TEXT,
                event_type TEXT NOT NULL,
                payload_json TEXT,
                error TEXT,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                FOREIGN KEY (clip_id) REFERENCES clips(clip_id) ON DELETE SET NULL
            )
            """
        )
        await db.execute("CREATE INDEX IF NOT EXISTS idx_events_clip_id ON events(clip_id, id)")

        await db.execute(
            "INSERT OR IGNORE INTO schema_migrations(version) VALUES (?)",
            (1,),
        )
        migrations = await db.execute("SELECT MAX(version) FROM schema_migrations")
        current_version = (await migrations.fetchone())[0] or 0
        if current_version < 2:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS background_job_locks (
                    job_name TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                )
                """
            )
            await db.execute(
                "INSERT OR IGNORE INTO schema_migrations(version) VALUES (?)",
                (2,),
            )
        if current_version < 3:
            # v3 added the moderation-card columns (`card_chat_id`, ...) via the
            # ALTER loop above; only the marker is missing.
            await db.execute(
                "INSERT OR IGNORE INTO schema_migrations(version) VALUES (?)",
                (3,),
            )
        if current_version < 4:
            # Moderation #2 revision options: applied by the next render, so the
            # admin can change text/karaoke/hook without repeating ASR (SPEC §3.7).
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS render_options (
                    clip_id TEXT PRIMARY KEY,
                    text_override TEXT,
                    subtitles_mode TEXT,
                    hook_text TEXT,
                    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                    FOREIGN KEY (clip_id) REFERENCES clips(clip_id) ON DELETE CASCADE
                )
                """
            )
            await db.execute(
                "INSERT OR IGNORE INTO schema_migrations(version) VALUES (?)",
                (4,),
            )
        if current_version < 5:
            # v5 added the `clips`/`renders` bookkeeping columns via the ALTER
            # loop above; only the marker is missing.
            await db.execute(
                "INSERT OR IGNORE INTO schema_migrations(version) VALUES (?)",
                (5,),
            )
        if current_version < 6:
            # v6 добавил claims и `clip_cards` (создаются безусловно выше).
            await db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES (6)")
        if current_version < 7:
            # v7 добавил `clips.language` через ALTER-цикл выше.
            await db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES (7)")
        if current_version < 8:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS dubs (
                    clip_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    source_language TEXT,
                    target_language TEXT,
                    tts_provider TEXT,
                    voice TEXT,
                    voice_gender TEXT,
                    translation_path TEXT,
                    audio_path TEXT,
                    metrics_json TEXT,
                    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                    PRIMARY KEY (clip_id, version),
                    FOREIGN KEY (clip_id) REFERENCES clips(clip_id) ON DELETE CASCADE
                )
                """
            )
            await db.execute("INSERT OR IGNORE INTO schema_migrations(version) VALUES (8)")
        await db.commit()
