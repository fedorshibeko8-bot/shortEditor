# Архитектура и карта модулей

Документ описывает **целевую** раскладку кода. На этапе 0 созданы только каталоги; файлы появятся по мере выполнения задач из `docs/TASKS.md`.

## Поток данных

```
Twitch Helix ──► parser ──► SQLite (new)
                             │
                             ▼
                        bot / модерация №1
                             │ approved
                             ▼
             pipeline: download ─► extract_audio ─► transcribe
                             │                        │ words[]
                             │                        ▼
                             │                  subtitles (.ass)
                             ▼                        │
                        render (ffmpeg, один проход) ◄─┘
                             │ mp4
                             ▼
                        bot / модерация №2
                             │ publish
                             ▼
                      storage/telegram_publisher ─► published → cleanup
```

## Модули

| Путь | Ответственность | Не должен знать про |
|---|---|---|
| `src/shorteditor/core/` | Загрузка `.env`/`config.yaml`, логирование, машина статусов, планировщик, лимиты и ретраи, диск-гард | Telegram, Twitch, ffmpeg |
| `src/shorteditor/core/scheduler.py` | Планировщик джоб, advisory-lock, без внешних брокеров | Telegram, Twitch, ffmpeg |
| `src/shorteditor/parser/` | Twitch Helix клиент, применение фильтров, дедуп по `clip_id`, формирование кандидатов | Рендер, публикация |
| `src/shorteditor/bot/` | aiogram 3: middleware «только админ», хендлеры `/start`, `/status`, `/filters`, карточки и кнопки, уведомления | Прямые вызовы ffmpeg/yt-dlp |
| `src/shorteditor/bot/keyboards/` | Inline-клавиатуры модерации | Бизнес-логика |
| `src/shorteditor/bot/handlers/` | Обработка callback'ов и команд, постановка задач в БД | Тяжёлая работа в обработчике |
| `src/shorteditor/pipeline/` | Оркестрация шагов: download, audio, transcribe, subtitles, render, publish; ретраи на шаг | Telegram-разметка |
| `src/shorteditor/pipeline/translation.py`, `tts.py`, `dubbing.py` | **Планируется (этап 6):** перевод сегментов EN→RU, TTS по сегментам, сборка русской дорожки и ducking | Telegram-разметка |
| `src/shorteditor/storage/` | SQLite (aiosqlite) репозитории и схема; `telegram_publisher` — мастер документом в приватный канал | Бизнес-правила модерации |
| `tests/` | unit (чистая логика: фильтры, разбивка строк, генератор .ass, статусы) и integration (конвейер с замоканными внешними API) | — |
| `docker/` | Dockerfile (python + ffmpeg + шрифты Montserrat/Inter), entrypoint | — |
| `scripts/` | Служебные скрипты: миграции, бэкап БД, ручной прогон одного клипа | — |

## Ключевые интерфейсы (контракты, не реализация)

- `transcribe(audio_path) -> list[Word]` — провайдер ASR подменяем (`faster-whisper` | `groq`).
- `normalize(words) -> words` — опциональная LLM-нормализация текста (этап 5), сохраняет число слов.
- `download(clip) -> Path`, `render(clip, words, options) -> Path`, `publish(clip_id) -> Publication` — шаги конвейера, каждый идемпотентен и ретраится (`publish` — мастер документом в приватный канал).
- `ClipRepository` — единственный способ менять статус клипа; переходы валидируются машиной статусов.
- `validate(rendered: Path, source: Path) -> ValidationReport` — ffprobe-проверки (размер, кодеки, аудиодорожка, длительность) и SSIM «исходник не покроплен» (`pipeline/validation.py`).
- `fit_size(path) -> Path` — ступенчатый crf.
- `translate(segments, glossary) -> segments` — перевод с сохранением `start`/`end` (этап 6).
- `synthesize(text, voice) -> audio` — TTS по сегментам; провайдер подменяем (edge — бесплатный API | Silero — локальная MIT-модель).
- `dub(clip, transcript) -> Path` — сборка русской дорожки и ducking оригинала (этап 6).

## Инварианты

1. Статус клипа меняется только через репозиторий и только по разрешённому переходу.
2. Скачивание — только после `approved`.
3. Таймкоды — только из ASR.
4. Исходник в кадре не кропается.
5. Параллельных рендеров не больше `queue.max_concurrent_renders` (по умолчанию 1).
6. TEMP чистится после `published`/`rejected`; при свободном месте < 10 % — алерт.
7. Файл, уходящий в Telegram, ≤ 45 МБ либо помечен как документ.
8. Кандидат без решения админа протухает по TTL и не блокирует очередь.
