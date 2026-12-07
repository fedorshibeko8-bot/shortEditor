from __future__ import annotations

import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from threading import RLock
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    telegram_bot_token: str = Field(min_length=1)
    # Legacy single-admin variable is still accepted; TELEGRAM_ADMIN_IDS wins.
    telegram_admin_id: int | None = None
    telegram_admin_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    # Private channel used as the durable store for finished renders.
    telegram_storage_channel_id: int | None = None
    # Helix credentials are only needed when parser.source == "helix".
    # The default HTML source parses the public Twitch pages instead.
    twitch_client_id: str | None = None
    twitch_client_secret: str | None = None
    # R2 is kept only as a legacy fallback; publication goes to Telegram now.
    r2_account_id: str | None = None
    r2_access_key_id: str | None = None
    r2_secret_access_key: str | None = None
    r2_bucket: str | None = None
    r2_public_base_url: str | None = None
    log_level: str | None = None
    tz: str = "Europe/Moscow"

    @field_validator("telegram_admin_ids", mode="before")
    @classmethod
    def _split_admin_ids(cls, value: object) -> object:
        if isinstance(value, str):
            return [int(item.strip()) for item in value.split(",") if item.strip()]
        return value

    @model_validator(mode="after")
    def _collect_admin_ids(self) -> AppSettings:
        ids = [*self.telegram_admin_ids]
        if self.telegram_admin_id is not None:
            ids.append(self.telegram_admin_id)
        self.telegram_admin_ids = list(dict.fromkeys(ids))
        if not self.telegram_admin_ids:
            raise ValueError("TELEGRAM_ADMIN_IDS or TELEGRAM_ADMIN_ID is required")
        return self


# Стоп-лист по умолчанию: только про наготу и секс. Насилие и преступления
# разрешены заказчиком, поэтому общих слов вроде «18+» здесь быть не должно.
DEFAULT_TITLE_BLOCKLIST = (
    "onlyfans",
    "nsfw",
    "hot tub",
    "стриптиз",
    "strip",
    "разделась",
    "раздева",
    "голая",
    "голый",
    "обнаж",
    "сиськ",
    "груд",
    "попк",
    "секс",
    "порн",
    "boob",
    "tits",
    "nude",
    "naked",
    "topless",
)


class SexualFilterConfig(BaseModel):
    """Проверка превью клипа на сексуальный контент (SPEC §3.1).

    Нагота и «стрипуха» отсекаются, остальное 18+ (насилие, преступления)
    проходит без ограничений — поэтому пороги считаются только по
    сексуальным классам модели.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    # Путь к ONNX-модели; без файла проверка пропускается с предупреждением.
    model_path: str = "models/nsfw.onnx"
    # >= block: клип отклоняется; >= review: уходит админу с пометкой.
    block_threshold: float = Field(default=0.6, ge=0, le=1)
    review_threshold: float = Field(default=0.3, ge=0, le=1)
    timeout_seconds: float = Field(default=10, ge=1)

    @model_validator(mode="after")
    def validate_thresholds(self) -> SexualFilterConfig:
        if self.review_threshold > self.block_threshold:
            raise ValueError("review_threshold must be <= block_threshold")
        return self


class LanguageDetectionConfig(BaseModel):
    """Pre-moderation speech language check on a short middle segment."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    model: str = "tiny"
    segment_seconds: int = Field(default=10, ge=3, le=30)
    # Заказчик (D-059): 0.35. Twitch-метка языка часто не совпадает с речью,
    # а слишком высокий порог отбрасывал нормальные EN/RU-клипы.
    min_probability: float = Field(default=0.35, ge=0, le=1)
    timeout_seconds: float = Field(default=60, ge=10)


class ParserConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # `html` drives the public Twitch pages with a headless browser and needs
    # no API credentials. `helix` keeps the original official-API client.
    source: Literal["html", "helix"] = "html"
    languages: list[str] = Field(default_factory=list)
    browser_timeout_seconds: float = Field(default=30, ge=5)
    http_timeout_seconds: float = Field(default=10, ge=1)
    http_max_attempts: int = Field(default=3, ge=1, le=5)
    poll_interval_minutes: int = 15
    # Окно поиска клипов: неделя (заказчик, 2026-12-02). Раньше было 24 ч.
    lookback_hours: int = 168
    max_duration_seconds: int = Field(default=60, ge=1, le=60)
    min_duration_seconds: int = Field(default=5, ge=1)
    min_views: int = Field(default=100, ge=0)
    max_views: int | None = None
    categories: list[str] = Field(default_factory=list)
    channels_whitelist: list[str] = Field(default_factory=list)
    channels_blacklist: list[str] = Field(default_factory=list)
    title_keywords: list[str] = Field(default_factory=list)
    # Стоп-лист заголовка: любое совпадение отклоняет клип (в отличие от
    # `title_keywords`, где совпадение обязательно).
    title_blocklist: list[str] = Field(default_factory=lambda: list(DEFAULT_TITLE_BLOCKLIST))
    sexual_filter: SexualFilterConfig = Field(default_factory=lambda: SexualFilterConfig())
    max_candidates_per_poll: int = 20
    candidate_ttl_hours: int = Field(default=24, ge=1, le=168)
    candidate_ttl_scan_minutes: int = Field(default=10, ge=1)
    # Сколько админ может держать карточку без действий, прежде чем она
    # вернётся в общую очередь.
    claim_timeout_minutes: int = Field(default=10, ge=1, le=120)
    claim_scan_minutes: int = Field(default=1, ge=1)
    # Клипы старше окна поиска больше не могут попасть в выдачу, поэтому
    # journal-записи и события можно удалять, не ломая дедупликацию.
    journal_retention_days: int = Field(default=7, ge=1)
    language_detection: LanguageDetectionConfig = Field(default_factory=LanguageDetectionConfig)

    @model_validator(mode="after")
    def validate_duration_range(self) -> ParserConfig:
        if self.min_duration_seconds > self.max_duration_seconds:
            raise ValueError("min_duration_seconds must be <= max_duration_seconds")
        return self


class QueueConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_pending_candidates: int = 50
    max_concurrent_renders: int = 1
    max_attempts: int = 3
    claim_ttl_minutes: int = Field(default=15, ge=1)
    poll_interval_seconds: int = Field(default=5, ge=1)


class DownloadConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    directory: str = "data/downloads"
    timeout_seconds: float = Field(default=300, ge=10)
    yt_dlp_binary: str = "yt-dlp"
    ffprobe_binary: str = "ffprobe"
    ffprobe_timeout_seconds: float = Field(default=30, ge=1)


class AudioConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    directory: str = "data/audio"
    ffmpeg_binary: str = "ffmpeg"
    timeout_seconds: float = Field(default=120, ge=5)


class LlmNormalizeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False


class TranscribeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = "faster-whisper"
    model: str = "medium"
    fallback_model: str = "large-v3"
    language: str = "ru"
    word_timestamps: bool = True
    device: str = "cpu"
    compute_type: str = "int8"
    initial_prompt: str = ""
    glossary: dict[str, str] = Field(default_factory=dict)
    llm_normalize: LlmNormalizeConfig = Field(default_factory=lambda: LlmNormalizeConfig())


class SubtitleHookConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    text: str = ""
    font_size: int = 40
    position_y_percent: int = 12


DEFAULT_FILLERS = ("э", "эм", "ээ", "ну", "вот", "типа", "как бы", "короче")


class SubtitlesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: str = "ass"
    mode: str = "karaoke"
    font_family: str = "Roboto Medium"
    font_fallback: str = "Roboto"
    # Папка со шрифтами, которые libass подхватит через `fontsdir`; путь
    # считается от рабочего каталога процесса (корень проекта).
    fonts_dir: str = "assets/fonts"
    font_size: int = 48
    primary_color: str = "&H00FFFFFF"
    karaoke_highlight_color: str = ""
    outline_color: str = "&H00000000"
    outline_px: int = 1
    shadow_px: int = 0
    # `below_video` кладёт субтитры на размытый фон под исходником, `percent`
    # ставит их по `margin_v_percent` (старое поведение и фолбэк для
    # вертикальных исходников, где под видео просто нет места).
    placement: Literal["below_video", "percent", "over_video"] = "below_video"
    margin_v_percent: int = 60
    gap_px: int = 40
    bottom_margin_px: int = 80
    # Dubbed clips have baked-in English captions in the source. Putting the
    # Russian text on the blurred copy below the video duplicated them; the
    # defaults below place a larger, boxed line inside the picture instead.
    dubbed_placement: Literal["over_video", "below_video", "percent"] = "over_video"
    dubbed_font_size: int = 56
    dubbed_max_chars_per_line: int = 35
    dubbed_max_words_per_line: int = 9
    dubbed_max_lines: int = 3
    dubbed_boxed: bool = True
    boxed: bool = False
    box_color: str = "&H80000000"
    box_padding_px: int = 12
    over_video_margin_px: int = 4
    max_chars_per_line: int = 25
    max_words_per_line: int = 6
    max_lines: int = 2
    # faster-whisper часто «растягивает» последнее слово до следующей фразы и
    # относит паузу к его длительности. Ограничиваем длительность слова и
    # гасим субтитр на паузе, чтобы текст не висел в тишине.
    max_word_seconds: float = Field(default=1.0, gt=0.2, le=5.0)
    pause_gap_seconds: float = Field(default=0.6, gt=0.1, le=3.0)
    uppercase: bool = False
    fillers: list[str] = Field(default_factory=lambda: list(DEFAULT_FILLERS))
    hook: SubtitleHookConfig = Field(default_factory=SubtitleHookConfig)


class BackgroundBlurConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    mode: str = "gblur"
    sigma: int = 20


class RenderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    directory: str = "data/rendered"
    ffmpeg_binary: str = "ffmpeg"
    ffprobe_binary: str = "ffprobe"
    timeout_seconds: float = Field(default=900, ge=30)
    width: int = 1080
    height: int = 1920
    fps: Literal["auto"] | int = "auto"
    downsample_60fps_to_30: bool = False
    video_codec: str = "libx264"
    preset: str = "medium"
    crf: int = 20
    audio_codec: str = "aac"
    audio_bitrate: str = "192k"
    background_blur: BackgroundBlurConfig = Field(default_factory=BackgroundBlurConfig)
    fit: str = "contain"
    max_size_mb: int = 45
    crf_step: int = 4
    max_size_retries: int = 2

    @field_validator("fps")
    @classmethod
    def validate_fps(cls, value: Literal["auto"] | int) -> Literal["auto"] | int:
        if value != "auto" and not 1 <= value <= 60:
            raise ValueError("fps must be 'auto' or an integer from 1 to 60")
        return value


class ValidationConfig(BaseModel):
    """Post-render checks: geometry, codecs, duration and «not cropped» SSIM."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    # Допуск на длительность: контейнер и последний кадр дают расхождение
    # в сотые доли секунды, 0.5 с — с запасом на округление ffprobe.
    duration_tolerance_seconds: float = Field(default=0.5, ge=0.05, le=5)
    # SSIM между кадром исходника и соответствующим местом рендера. На живых
    # рендерах совпадение даёт ~0.98, а сравнение с размытым фоном — ~0.66,
    # поэтому 0.80 отделяет «не покропали» от «покропали/сдвинули».
    ssim_threshold: float = Field(default=0.80, ge=0.1, le=1.0)
    # Кадр берётся не с нуля: первый кадр часто чёрный или затемнённый.
    sample_percent: int = Field(default=25, ge=1, le=90)
    timeout_seconds: float = Field(default=120, ge=10)


class DubbingTranslationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Единственный провайдер — локальная модель CTranslate2: внешних
    # переводческих API проект не использует.
    provider: Literal["ct2"] = "ct2"
    model: str = "Helsinki-NLP/opus-mt-en-ru"
    compute_type: str = "int8"
    timeout_seconds: float = Field(default=60, ge=1)
    max_chars_per_second: int = Field(default=14, ge=1)


class DubbingTtsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Только бесплатные варианты: edge-tts — бесплатный API без ключа,
    # Silero — локальная MIT-модель, Piper — локальные MIT-модели без torch.
    # Платных провайдеров в проекте нет.
    provider: Literal["edge", "silero", "piper"] = "edge"
    fallback_provider: Literal["edge", "silero", "piper"] = "silero"
    voice_male: str = "ru-RU-DmitryNeural"
    voice_female: str = "ru-RU-SvetlanaNeural"
    # Voice IDs are keyed by provider family, not by primary/fallback order:
    # edge_* voices go to edge, fallback_* voices go to Silero even when Silero
    # is configured as the primary provider. Never hardcode them in the code.
    # Silero v5_cis_base_nostress speakers use the ru_<name> prefix; the older
    # aidar/baya IDs belong to v3/v4 and are rejected by v5 at synthesis time.
    fallback_voice_male: str = "ru_dmitriy"
    # For female speakers a faster v5 voice can be set here: `ru_ekaterina`
    # takes 6.3 s on a 118-char rant versus 9.9 s for `ru_albina`. The shipped
    # default stays `ru_albina` so config.example.yaml matches the defaults.
    fallback_voice_female: str = "ru_albina"
    # Piper voice names are resolved inside `piper_models_dir`; the shipped
    # Russian `dmitri` and `irina` models are CC0/MIT-friendly, unlike Silero
    # v5_* RU models (CC BY-NC 4.0).
    piper_models_dir: str = "data/models/piper"
    piper_voice_male: str = "ru_RU-dmitri-medium"
    piper_voice_female: str = "ru_RU-irina-medium"
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    sample_rate: int = Field(default=48000, ge=8000)
    timeout_seconds: float = Field(default=120, ge=1)
    ffprobe_binary: str = "ffprobe"
    max_atempo: float = Field(default=1.15, ge=1.0, le=2.0)
    min_atempo: float = Field(default=0.85, ge=0.5, le=1.0)
    # Stretch a segment that is shorter than its slot down to `min_atempo`
    # (D-069). Off by default: Russian is ~20 % shorter than English, so almost
    # every segment hit the 0.85 floor and the dub sounded slurred. The slack is
    # padded with silence instead.
    stretch_to_slot: bool = False
    # Speak a long segment clause by clause instead of in one breath. Shorter
    # utterances keep their own intonation and need less `atempo` squeezing.
    clause_max_chars: int = Field(default=48, ge=12, le=200)


class DubbingVoiceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gender_detection: Literal["auto", "male", "female"] = "auto"
    f0_threshold_hz: int = Field(default=165, ge=50)
    overrides: dict[str, Literal["male", "female"]] = Field(default_factory=dict)


class DubbingAudioConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    separate_vocals: bool = False  # Demucs — вне v1
    duck_mode: Literal["sidechain", "constant"] = "sidechain"
    duck_db: float = Field(default=-16, ge=-40, le=0)
    target_lufs: float = Field(default=-16, ge=-40, le=0)
    true_peak_db: float = Field(default=-1.5, ge=-10, le=0)


class DubbingConfig(BaseModel):
    """EN→RU dubbing settings (SPEC-DUBBING §7.6). API keys live in `.env`."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    source_languages: list[str] = Field(default_factory=lambda: ["en"])
    target_language: str = "ru"
    glossary: dict[str, str] = Field(default_factory=dict)
    translation: DubbingTranslationConfig = Field(default_factory=DubbingTranslationConfig)
    tts: DubbingTtsConfig = Field(default_factory=DubbingTtsConfig)
    voice: DubbingVoiceConfig = Field(default_factory=DubbingVoiceConfig)
    audio: DubbingAudioConfig = Field(default_factory=DubbingAudioConfig)
    retries: int = Field(default=3, ge=1, le=5)

    @model_validator(mode="after")
    def validate_dubbing(self) -> DubbingConfig:
        if not self.source_languages:
            raise ValueError("dubbing.source_languages must not be empty")
        if self.target_language in self.source_languages:
            raise ValueError("dubbing.target_language must differ from source_languages")
        if self.tts.min_atempo > 1 or self.tts.max_atempo < 1:
            raise ValueError("dubbing.tts must allow atempo 1.0 (min <= 1 <= max)")
        return self


class PublishConfig(BaseModel):
    """Куда уходит готовый мастер. Хранилище — приватный Telegram-канал (D-045).

    Полей вида `key_template`/`retention_days` здесь нет намеренно: они описывали
    объект в S3-совместимом бакете, от которого заказчик отказался (U-13).
    """

    model_config = ConfigDict(extra="forbid")

    provider: str = "telegram"
    cleanup_temp_after_publish: bool = True
    cleanup_temp_after_reject: bool = True


class NotificationsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    daily_digest_at: str = "21:00"
    disk_free_alert_percent: int = Field(default=10, ge=1, le=100)
    disk_check_minutes: int = Field(default=10, ge=1)
    disk_alert_repeat_hours: int = Field(default=6, ge=1)


class LoggingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: str = "INFO"
    dir: str = "logs"
    rotation_mb: int = 50
    backups: int = 5


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parser: ParserConfig = Field(default_factory=ParserConfig)
    queue: QueueConfig = Field(default_factory=QueueConfig)
    download: DownloadConfig = Field(default_factory=DownloadConfig)
    audio: AudioConfig = Field(default_factory=AudioConfig)
    transcribe: TranscribeConfig = Field(default_factory=TranscribeConfig)
    subtitles: SubtitlesConfig = Field(default_factory=SubtitlesConfig)
    render: RenderConfig = Field(default_factory=RenderConfig)
    validation: ValidationConfig = Field(default_factory=ValidationConfig)
    dubbing: DubbingConfig = Field(default_factory=DubbingConfig)
    publish: PublishConfig = Field(default_factory=PublishConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)


class ConfigManager:
    def __init__(
        self,
        config_path: str | Path = "config.yaml",
        env_file: str | Path = ".env",
        overlay_path: str | Path | None = None,
    ) -> None:
        self.config_path = Path(config_path)
        self.env_file = Path(env_file)
        self.overlay_path = Path(overlay_path) if overlay_path is not None else None
        self._lock = RLock()
        self._settings: AppSettings | None = None
        self._config: AppConfig | None = None

    def load_settings(self) -> AppSettings:
        env_file = str(self.env_file) if self.env_file.exists() else None
        return AppSettings(_env_file=env_file)

    def _read_base_config(self) -> AppConfig:
        if not self.config_path.exists():
            raise FileNotFoundError(f"Configuration file not found: {self.config_path}")
        with self.config_path.open("r", encoding="utf-8") as stream:
            raw: Any = yaml.safe_load(stream) or {}
        if not isinstance(raw, dict):
            raise TypeError("Configuration root must be a mapping")
        return AppConfig.model_validate(raw)

    def _read_overlay(self) -> dict[str, Any]:
        if self.overlay_path is None or not self.overlay_path.exists():
            return {}
        with self.overlay_path.open("r", encoding="utf-8") as stream:
            raw: Any = yaml.safe_load(stream) or {}
        if not isinstance(raw, dict):
            raise TypeError("Configuration overlay root must be a mapping")
        parser = raw.get("parser", {})
        if not isinstance(parser, dict):
            raise TypeError("Configuration overlay parser section must be a mapping")
        return raw

    def _apply_overlay(self, config: AppConfig) -> AppConfig:
        overlay_parser = self._read_overlay().get("parser", {})
        if not overlay_parser:
            return config
        raw = config.model_dump()
        raw["parser"] = {**raw["parser"], **overlay_parser}
        return AppConfig.model_validate(raw)

    def load(self) -> AppConfig:
        with self._lock:
            self._config = self._apply_overlay(self._read_base_config())
            return self._config

    def load_or_defaults(self) -> AppConfig:
        with self._lock:
            try:
                config = self._read_base_config()
            except FileNotFoundError:
                config = AppConfig()
            self._config = self._apply_overlay(config)
            return self._config

    def reload(self) -> AppConfig:
        return self.load()

    @property
    def parser(self) -> ParserConfig:
        with self._lock:
            if self._config is None:
                self.load_or_defaults()
            assert self._config is not None
            return self._config.parser

    def update_parser(self, changes: Mapping[str, Any]) -> AppConfig:
        with self._lock:
            if self.overlay_path is None:
                raise RuntimeError("Overlay path is not configured")
            if self._config is None:
                self.load_or_defaults()
            assert self._config is not None

            parser_data = {**self._config.parser.model_dump(), **changes}
            parser = ParserConfig.model_validate(parser_data)
            config_data = self._config.model_dump()
            config_data["parser"] = parser.model_dump()
            updated_config = AppConfig.model_validate(config_data)

            overlay = self._read_overlay()
            overlay_parser = {**overlay.get("parser", {}), **changes}
            overlay["parser"] = overlay_parser
            self.overlay_path.parent.mkdir(parents=True, exist_ok=True)
            file_descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{self.overlay_path.name}.",
                suffix=".tmp",
                dir=self.overlay_path.parent,
            )
            temporary_path = Path(temporary_name)
            try:
                with os.fdopen(file_descriptor, "w", encoding="utf-8") as stream:
                    yaml.safe_dump(overlay, stream, allow_unicode=True, sort_keys=False)
                os.replace(temporary_path, self.overlay_path)
            finally:
                temporary_path.unlink(missing_ok=True)

            self._config = updated_config
            return updated_config

    @property
    def settings(self) -> AppSettings:
        with self._lock:
            if self._settings is None:
                self._settings = self.load_settings()
            return self._settings

    @property
    def config(self) -> AppConfig:
        with self._lock:
            if self._config is None:
                self._config = self.load()
            return self._config


def load_settings(env_file: str | Path = ".env") -> AppSettings:
    path = Path(env_file)
    return AppSettings(_env_file=str(path) if path.exists() else None)


def load_config(config_path: str | Path = "config.yaml") -> AppConfig:
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Configuration file not found: {path}")
    with path.open("r", encoding="utf-8") as stream:
        raw: Any = yaml.safe_load(stream) or {}
    if not isinstance(raw, dict):
        raise TypeError("Configuration root must be a mapping")
    return AppConfig.model_validate(raw)
