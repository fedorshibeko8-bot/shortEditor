from __future__ import annotations

import asyncio
import logging
import signal
import sqlite3
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import timedelta
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
from aiogram.exceptions import AiogramError, TelegramNetworkError
from aiogram.types import BotCommand
from pydantic import ValidationError

from shorteditor.bot.admin_health import AdminReachability
from shorteditor.bot.digest import send_daily_digest
from shorteditor.bot.expiry import cleanup_journal, expire_admin_claims, expire_candidates
from shorteditor.bot.handlers import create_handlers
from shorteditor.bot.middleware import AdminOnlyMiddleware
from shorteditor.bot.notifications import TelegramNotifier, TelegramReviewNotifier
from shorteditor.core.config import AppConfig, ConfigManager, load_settings
from shorteditor.core.disk import DiskGuard
from shorteditor.core.logging import configure_logging
from shorteditor.core.scheduler import (
    DailySchedule,
    IntervalSchedule,
    ScheduledJob,
    Scheduler,
)
from shorteditor.core.statuses import ClipStatus
from shorteditor.core.worker import StepHandler, Worker
from shorteditor.parser.language import AudioLanguageDetector
from shorteditor.parser.nsfw import OnnxSexualChecker
from shorteditor.parser.poller import ClipPoller
from shorteditor.parser.twitch import TwitchHelixClient
from shorteditor.parser.web import WebClipsClient
from shorteditor.pipeline.audio import FfmpegAudioExtractor
from shorteditor.pipeline.cleanup import ClipCleaner
from shorteditor.pipeline.download import DownloadStep, FfprobeProbe, YtDlpFetcher
from shorteditor.pipeline.dubbing import DubStep
from shorteditor.pipeline.render import FfmpegRenderer, RenderStep, ReviewNotifier
from shorteditor.pipeline.transcribe import Transcriber, TranscribeStep
from shorteditor.pipeline.translation import TranslationService
from shorteditor.pipeline.tts import TtsService
from shorteditor.pipeline.validation import RenderValidator
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository
from shorteditor.storage.telegram_publisher import TelegramChannelPublisher

DATABASE_PATH = Path("data/shorteditor.db")
SchedulerCallback = Callable[[], Awaitable[None]]


def _build_scheduler_jobs(
    callbacks: Mapping[str, SchedulerCallback],
    *,
    poll_interval_minutes: int,
    digest_at: str,
    candidate_ttl_scan_minutes: int,
    claim_scan_minutes: int,
    disk_check_minutes: int,
    tz: str,
) -> tuple[ScheduledJob, ...]:
    supported_jobs = {
        "parser_poll": IntervalSchedule(poll_interval_minutes * 60),
        "daily_digest": DailySchedule.from_string(digest_at, ZoneInfo(tz)),
        "candidate_ttl_scan": IntervalSchedule(candidate_ttl_scan_minutes * 60),
        "claim_expiry_scan": IntervalSchedule(claim_scan_minutes * 60),
        "journal_cleanup": IntervalSchedule(candidate_ttl_scan_minutes * 60),
        "admin_health": IntervalSchedule(candidate_ttl_scan_minutes * 60),
        "disk_check": IntervalSchedule(disk_check_minutes * 60),
    }
    unknown_jobs = set(callbacks) - supported_jobs.keys()
    if unknown_jobs:
        raise ValueError(f"Unknown scheduler jobs: {sorted(unknown_jobs)}")
    return tuple(
        ScheduledJob(name=name, schedule=supported_jobs[name], callback=callback)
        for name, callback in callbacks.items()
    )


class BotApplication:
    def __init__(
        self,
        database_path: str | Path = DATABASE_PATH,
        worker_handlers: Mapping[ClipStatus, StepHandler] | None = None,
        scheduler_jobs: Mapping[str, SchedulerCallback] | None = None,
    ) -> None:
        self.database_path = Path(database_path)
        self.worker_handlers = worker_handlers
        self.scheduler_jobs = scheduler_jobs or {}
        self.config: AppConfig | None = None
        self.started_at = 0.0
        self.bot: Bot | None = None
        self.dispatcher: Dispatcher | None = None
        self.worker: Worker | None = None
        self.worker_task: asyncio.Task[None] | None = None
        self.scheduler: Scheduler | None = None
        self.scheduler_task: asyncio.Task[None] | None = None
        self.config_manager: ConfigManager | None = None
        self._stopping = asyncio.Event()

    def _pipeline_handlers(
        self,
        repository: ClipRepository,
        config: AppConfig,
        review_notifier: ReviewNotifier | None = None,
    ) -> dict[ClipStatus, StepHandler]:
        download = DownloadStep(
            repository,
            YtDlpFetcher(config.download),
            FfprobeProbe(config.download),
            config.download,
        )
        transcribe = TranscribeStep(
            repository,
            FfmpegAudioExtractor(config.audio),
            Transcriber(config.transcribe),
            audio_directory=config.audio.directory,
            downloads_directory=config.download.directory,
            dubbing=config.dubbing,
        )
        dub = DubStep(
            repository,
            TranslationService(config.dubbing),
            lambda clip_id: TtsService(config.dubbing, clip_id=clip_id, cache_root="data/dubbing"),
            config.dubbing,
            downloads_directory=config.download.directory,
            audio_directory=config.audio.directory,
        )
        render = RenderStep(
            repository,
            FfmpegRenderer(config.render, fonts_dir=Path(config.subtitles.fonts_dir)),
            config.render,
            config.subtitles,
            downloads_directory=config.download.directory,
            review_notifier=review_notifier,
            validator=(
                RenderValidator(config.validation, config.render)
                if config.validation.enabled
                else None
            ),
        )
        return {
            ClipStatus.APPROVED: download,
            ClipStatus.DOWNLOADING: download,
            ClipStatus.TRANSCRIBING: transcribe,
            ClipStatus.DUBBING: dub,
            ClipStatus.RENDERING: render,
        }

    async def start(self) -> None:
        self.started_at = time.monotonic()
        settings = load_settings()
        self.config_manager = ConfigManager(
            "config.yaml",
            ".env",
            overlay_path=self.database_path.parent / "parser_overrides.yaml",
        )
        self.config_manager.load_or_defaults()
        config = self.config_manager.config
        self.config = config
        configure_logging(
            settings.log_level or config.logging.level,
            log_dir=config.logging.dir,
            rotation_mb=config.logging.rotation_mb,
            backups=config.logging.backups,
        )
        await initialize_database(self.database_path)
        repository = ClipRepository(self.database_path)

        if settings.telegram_storage_channel_id is None:
            raise RuntimeError(
                "TELEGRAM_STORAGE_CHANNEL_ID is required for Telegram channel storage"
            )
        self.bot = Bot(settings.telegram_bot_token)
        bot = self.bot
        publisher = TelegramChannelPublisher(bot, settings.telegram_storage_channel_id, repository)
        admin_ids = tuple(settings.telegram_admin_ids)
        reachability = AdminReachability(admin_ids)
        await reachability.refresh(bot)
        notifier = TelegramNotifier(self.bot, admin_ids, skip_ids=reachability)
        review_notifier = TelegramReviewNotifier(
            self.bot,
            admin_ids,
            repository,
            config.subtitles,
            skip_ids=reachability,
            video_limit_mb=config.render.max_size_mb,
        )
        cleaner = ClipCleaner(
            (config.download.directory, config.audio.directory, config.render.directory)
        )
        self.dispatcher = Dispatcher()
        self.dispatcher.message.middleware(AdminOnlyMiddleware(admin_ids))
        self.dispatcher.callback_query.middleware(AdminOnlyMiddleware(admin_ids))
        self.dispatcher.include_router(
            create_handlers(
                self.database_path,
                self.started_at,
                repository,
                config_manager=self.config_manager,
                subtitles_config=config.subtitles,
                cleaner=cleaner,
                publisher=publisher,
                claim_minutes=config.parser.claim_timeout_minutes,
                cleanup_after_publish=config.publish.cleanup_temp_after_publish,
                cleanup_after_reject=config.publish.cleanup_temp_after_reject,
                dubbing_config=config.dubbing,
            )
        )
        await self.bot.set_my_commands(
            [
                BotCommand(command="start", description="Запустить бота"),
                BotCommand(command="status", description="Показать состояние"),
                BotCommand(command="filters", description="Показать и изменить фильтры"),
            ]
        )

        logging.getLogger(__name__).info(
            "bot_started",
            extra={"event": "bot_started", "stage": "startup"},
        )

        handlers: dict[ClipStatus, StepHandler] = self._pipeline_handlers(
            repository, config, review_notifier
        )
        if self.worker_handlers:
            handlers.update(self.worker_handlers)
        self.worker = Worker(
            repository=ClipRepository(self.database_path),
            statuses=tuple(handlers),
            handlers=handlers,
            poll_interval_seconds=config.queue.poll_interval_seconds,
            claim_ttl_minutes=config.queue.claim_ttl_minutes,
            max_attempts=config.queue.max_attempts,
            notifier=notifier,
        )
        self.worker_task = asyncio.create_task(self.worker.run(), name="clip-worker")

        jobs = dict(self.scheduler_jobs)
        if "parser_poll" not in jobs:
            if config.parser.source == "helix":
                if not settings.twitch_client_id or not settings.twitch_client_secret:
                    raise RuntimeError(
                        "parser.source=helix requires TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET"
                    )

                def client_factory(parser_config):  # type: ignore[no-untyped-def]
                    return TwitchHelixClient(
                        settings.twitch_client_id,  # type: ignore[arg-type]
                        settings.twitch_client_secret,  # type: ignore[arg-type]
                        config=parser_config,
                    )

            else:

                def client_factory(parser_config):  # type: ignore[no-untyped-def]
                    return WebClipsClient(parser_config)

            assert self.config_manager is not None
            jobs["parser_poll"] = ClipPoller(
                repository,
                client_factory,
                lambda: self.config_manager.parser,  # type: ignore[union-attr]
                self.bot,
                admin_ids,
                sexual_checker=OnnxSexualChecker(config.parser.sexual_filter),
                language_detector=AudioLanguageDetector(
                    config.parser.language_detection,
                    config.download,
                    config.audio,
                ),
                skip_ids=reachability,
            )
        if "disk_check" not in jobs:
            disk_guard = DiskGuard(
                self.database_path.parent,
                threshold_percent=config.notifications.disk_free_alert_percent,
                alert_interval=timedelta(hours=config.notifications.disk_alert_repeat_hours),
                notifier=notifier,
            )
            jobs["disk_check"] = disk_guard.check
        if "candidate_ttl_scan" not in jobs:
            jobs["candidate_ttl_scan"] = partial(
                expire_candidates,
                repository,
                bot,
                config.parser.candidate_ttl_hours,
            )
        if "claim_expiry_scan" not in jobs:
            jobs["claim_expiry_scan"] = partial(
                expire_admin_claims,
                repository,
                bot,
                admin_ids,
            )
        if "admin_health" not in jobs:
            jobs["admin_health"] = partial(reachability.refresh, bot)
        if "journal_cleanup" not in jobs:
            jobs["journal_cleanup"] = partial(
                cleanup_journal,
                repository,
                config.parser.journal_retention_days,
            )
        if "daily_digest" not in jobs:
            jobs["daily_digest"] = partial(
                send_daily_digest,
                repository,
                notifier,
            )

        scheduled_jobs = _build_scheduler_jobs(
            jobs,
            poll_interval_minutes=config.parser.poll_interval_minutes,
            digest_at=config.notifications.daily_digest_at,
            candidate_ttl_scan_minutes=config.parser.candidate_ttl_scan_minutes,
            claim_scan_minutes=config.parser.claim_scan_minutes,
            disk_check_minutes=config.notifications.disk_check_minutes,
            tz=settings.tz,
        )
        self.scheduler = Scheduler(
            self.database_path,
            scheduled_jobs,
            notifier=notifier,
        )
        self.scheduler_task = asyncio.create_task(
            self.scheduler.run(),
            name="background-scheduler",
        )

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.request_shutdown)
            except NotImplementedError:
                pass

        try:
            await self.dispatcher.start_polling(
                self.bot,
                handle_signals=False,
                allowed_updates=["message", "callback_query"],
            )
        except TelegramNetworkError as exc:
            logging.getLogger(__name__).error(
                "bot_polling_network_error",
                extra={"event": "bot_polling_network_error", "stage": "polling", "error": str(exc)},
            )
            raise

    def request_shutdown(self) -> None:
        if self._stopping.is_set():
            return
        self._stopping.set()
        logging.getLogger(__name__).info(
            "bot_shutdown_requested",
            extra={"event": "bot_shutdown_requested", "stage": "shutdown"},
        )
        if self.dispatcher is not None:
            self.dispatcher.stop_polling()

    async def close(self) -> None:
        if self.scheduler is not None:
            self.scheduler.stop()
        if self.worker is not None:
            self.worker.stop()
        scheduler_task = self.scheduler_task
        self.scheduler_task = None
        task = self.worker_task
        self.worker_task = None
        try:
            if scheduler_task is not None:
                await scheduler_task
            if task is not None:
                await task
        finally:
            self.scheduler = None
            self.worker = None
            if self.bot is not None:
                await self.bot.session.close()
                self.bot = None
            logging.getLogger(__name__).info(
                "bot_shutdown_complete",
                extra={"event": "bot_shutdown_complete", "stage": "shutdown"},
            )


async def run() -> int:
    app = BotApplication()
    try:
        await app.start()
        await app.close()
        return 0
    except ValidationError as exc:
        configure_logging("ERROR")
        missing_fields = []
        env_names = {
            "telegram_bot_token": "TELEGRAM_BOT_TOKEN",
            "telegram_admin_id": "TELEGRAM_ADMIN_ID",
            "telegram_admin_ids": "TELEGRAM_ADMIN_IDS",
            "telegram_storage_channel_id": "TELEGRAM_STORAGE_CHANNEL_ID",
            "twitch_client_id": "TWITCH_CLIENT_ID",
            "twitch_client_secret": "TWITCH_CLIENT_SECRET",
            "r2_account_id": "R2_ACCOUNT_ID",
            "r2_access_key_id": "R2_ACCESS_KEY_ID",
            "r2_secret_access_key": "R2_SECRET_ACCESS_KEY",
            "r2_bucket": "R2_BUCKET",
        }
        for error in exc.errors():
            field = error["loc"][0] if error["loc"] else "unknown"
            missing_fields.append(env_names.get(str(field), str(field).upper()))
        names = ", ".join(sorted(set(missing_fields)))
        print(f"Startup error: required environment variables are missing or invalid: {names}")
        return 1
    except (AiogramError, OSError, RuntimeError, sqlite3.Error, ValueError) as exc:
        configure_logging("ERROR")
        print(f"Startup error: {exc}")
        return 1
    finally:
        await app.close()
