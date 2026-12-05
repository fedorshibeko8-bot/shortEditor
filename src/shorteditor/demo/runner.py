from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from shorteditor.bot import review as review_logic
from shorteditor.core.config import AppConfig, SubtitlesConfig, load_config
from shorteditor.core.statuses import ClipStatus
from shorteditor.demo.console import ConsoleReviewer
from shorteditor.demo.scripted_asr import DEFAULT_DEMO_TEXT, ScriptedProvider
from shorteditor.demo.source import make_sample_clip, sanitize_clip_id, stage_clip
from shorteditor.pipeline.audio import FfmpegAudioExtractor
from shorteditor.pipeline.cleanup import ClipCleaner
from shorteditor.pipeline.render import FfmpegRenderer, RenderStep
from shorteditor.pipeline.text import TextOverrideError
from shorteditor.pipeline.transcribe import Transcriber, TranscribeStep
from shorteditor.storage.database import initialize_database
from shorteditor.storage.repository import ClipRepository, RenderOptions

Prompt = Callable[[str], str]
Printer = Callable[[str], None]


@dataclass(frozen=True)
class DemoOptions:
    """Everything the offline run needs: no Telegram token and no external keys."""

    input_video: Path = Path("data/demo/sample.mp4")
    workdir: Path = Path("data/demo")
    database_path: Path = Path("data/shorteditor.db")
    text: str = DEFAULT_DEMO_TEXT
    mode: str | None = None
    hook: str | None = None
    decision: str = "ask"
    asr: str = "scripted"
    seconds: float = 12.0
    config: AppConfig | None = None


@dataclass(frozen=True)
class DemoResult:
    clip_id: str
    status: ClipStatus
    video: Path | None
    versions: int


def load_demo_config(workdir: Path) -> AppConfig:
    """`config.yaml` when present, otherwise defaults; paths point into the workdir."""
    try:
        base = load_config("config.yaml")
    except FileNotFoundError:
        base = AppConfig()
    return base.model_copy(
        update={
            "download": base.download.model_copy(
                update={"directory": str(workdir / "downloads")}
            ),
            "audio": base.audio.model_copy(update={"directory": str(workdir / "audio")}),
            "render": base.render.model_copy(
                update={"directory": str(workdir / "rendered")}
            ),
        }
    )


def _build_transcriber(options: DemoOptions, config: AppConfig) -> Transcriber:
    if options.asr == "real":
        return Transcriber(config.transcribe)
    if options.asr != "scripted":
        raise ValueError(f"unsupported asr mode: {options.asr}")
    return Transcriber(config.transcribe, provider=ScriptedProvider(options.text))


async def _unique_clip_id(repository: ClipRepository, base: str) -> str:
    candidate = base
    suffix = 1
    while await repository.get_status(candidate) is not None:
        suffix += 1
        candidate = f"{base}-{suffix}"
    return candidate


async def run_demo(
    options: DemoOptions,
    *,
    prompt: Prompt = input,
    printer: Printer = print,
) -> DemoResult:
    """Candidate -> copy -> audio+ASR(stub) -> render -> moderation #2 (console)."""
    config = options.config or load_demo_config(options.workdir)
    options.workdir.mkdir(parents=True, exist_ok=True)
    options.database_path.parent.mkdir(parents=True, exist_ok=True)
    await initialize_database(options.database_path)
    repository = ClipRepository(options.database_path)

    source = Path(options.input_video)
    if not source.is_file():
        printer(f"Входного видео нет — генерирую тестовый клип: {source}")
        await make_sample_clip(
            source,
            seconds=options.seconds,
            ffmpeg_binary=config.render.ffmpeg_binary,
        )

    clip_id = await _unique_clip_id(repository, sanitize_clip_id(source.stem))
    await repository.create_clip(clip_id, title=source.name)
    for target in (
        ClipStatus.SENT_TO_ADMIN,
        ClipStatus.APPROVED,
        ClipStatus.DOWNLOADING,
    ):
        await repository.transition(clip_id, target)
    staged = stage_clip(source, config.download.directory, clip_id)
    await repository.transition(clip_id, ClipStatus.TRANSCRIBING)
    printer(f"[1/4] клип «{clip_id}» подготовлен: {staged}")

    transcriber = _build_transcriber(options, config)
    await TranscribeStep(
        repository,
        FfmpegAudioExtractor(config.audio),
        transcriber,
        audio_directory=config.audio.directory,
        downloads_directory=config.download.directory,
    )(clip_id)
    printer(
        "[2/4] аудио извлечено, транскрипт записан "
        + ("(faster-whisper)" if options.asr == "real" else "(ASR заменён скриптом)")
    )

    if options.mode is not None or options.hook is not None:
        await repository.save_render_options(
            clip_id, RenderOptions(subtitles_mode=options.mode, hook_text=options.hook)
        )

    reviewer = ConsoleReviewer(printer)
    render = RenderStep(
        repository,
        FfmpegRenderer(config.render, fonts_dir=Path(config.subtitles.fonts_dir)),
        config.render,
        config.subtitles,
        downloads_directory=config.download.directory,
        review_notifier=reviewer,
    )
    cleaner = ClipCleaner(
        (
            config.download.directory,
            config.audio.directory,
            config.render.directory,
        )
    )

    await render(clip_id)
    printer("[3/4] вертикальный рендер готов (ffmpeg)")

    while True:
        decision = _read_decision(options.decision, prompt)
        if decision == "publish":
            outcome = await review_logic.publish_clip(repository, clip_id)
            printer(f"[4/4] публикация: {outcome.value} (офлайн-демо: канал не трогаем)")
            break
        if decision == "reject":
            outcome = await review_logic.reject_clip(
                repository, clip_id, comment="demo", cleaner=cleaner
            )
            printer(f"[4/4] отказ: {outcome.value} (TEMP клипа удалён)")
            break
        if await _revise(repository, clip_id, config.subtitles, prompt, printer):
            await render(clip_id)
            printer("[3/4] новая версия рендера готова")

    status = await repository.get_status(clip_id) or ClipStatus.FAILED
    latest = await repository.latest_render(clip_id)
    video = Path(latest.file_path) if latest and latest.file_path else None
    if video is not None and not video.is_file():
        video = None
    versions = len(await repository.list_renders(clip_id))
    return DemoResult(clip_id=clip_id, status=status, video=video, versions=versions)


def _read_decision(decision: str, prompt: Prompt) -> str:
    if decision in {"publish", "reject"}:
        return decision
    answer = prompt("Решение [1] Опубликовать / [2] Переделка / [3] Отказ: ").strip()
    return {"1": "publish", "2": "revise", "3": "reject"}.get(answer, "revise")


async def _revise(
    repository: ClipRepository,
    clip_id: str,
    subtitles: SubtitlesConfig,
    prompt: Prompt,
    printer: Printer,
) -> bool:
    """Interactive revision panel; returns True when a re-render is queued."""
    printer("Переделка: [k] karaoke, [h] хук, [t] текст, [a] применить, [c] отмена")
    while True:
        choice = prompt("> ").strip().lower()
        if choice in {"", "c", "cancel"}:
            printer("Переделка отменена")
            return False
        if choice in {"k", "karaoke"}:
            options = await review_logic.toggle_karaoke(
                repository, clip_id, config=subtitles
            )
            printer(f"субтитры: {review_logic.effective_mode(options, subtitles)}")
            continue
        if choice in {"h", "hook"}:
            value = prompt("Текст хука (пусто — снять): ")
            options = await review_logic.save_hook(repository, clip_id, value)
            hook = review_logic.effective_hook_text(options, subtitles)
            printer(f"хук: {hook or '—'}")
            continue
        if choice in {"t", "text"}:
            value = prompt("Новый текст субтитров: ")
            try:
                await review_logic.save_text_override(
                    repository, clip_id, value, config=subtitles
                )
            except TextOverrideError as exc:
                printer(f"не принято: {exc}")
                continue
            printer("текст сохранён")
            continue
        if choice in {"a", "apply"}:
            outcome = await review_logic.request_revision(
                repository, clip_id, comment="demo_revision"
            )
            printer(f"переделка: {outcome.value}")
            return outcome is review_logic.ReviewOutcome.APPLIED
        printer("не понял, попробуйте k/h/t/a/c")
