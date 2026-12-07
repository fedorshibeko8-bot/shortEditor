# Журнал задач

Единый борд проекта. Источник истины по тому, **что сделано, что в работе и что дальше**.
Правила ведения — в `AGENTS.md` §3–§5. Здесь только статусы и факты; обсуждения — в `docs/DECISIONS.md`.

**Легенда статусов:** `todo` · `in_progress` · `blocked` · `review` · `done`
**Последнее обновление:** 2026-12-05 · принято ТЗ-дополнение по англоязычным клипам (`docs/SPEC-DUBBING.md`), U-12 и ADR D-058; заведены задачи S6-01…S6-07. После ревью ТЗ добавлены уточнения D-059 (sidechain вместо постоянного приглушения, порог языка 0.35, инвариант «текст субтитров = текст озвучки») — они вошли в приёмку S6-01, S6-03, S6-04, S6-05 и S6-06. Этап 3 закрыт: S3-08 и S3-10 done, 484 теста. S4-01 (публикация) закрыт ранее — мастер уходит документом в приватный Telegram-канал, R2 вычищен из ТЗ уточнением U-13. S4-02 и S4-03 тоже закрыты: S4-04 тоже закрыт: 493 теста, 30-секундный клип за 11.3 с локально. Этап 4 закрыт. S6-01 тоже done: 502 теста, язык клипа подтверждается по аудио. S6-02 тоже done: 513 тестов, сегментный переводчик EN→RU с глоссарием, кэшем и ретраями готов. S6-03 — код TTS готов (527 тестов), но спайк произношения и замер остаются за заказчиком: в sandbox нет ключа Yandex и сетевого синтеза. S6-04 тоже done: EN-клип проходит через `dubbing` и получает `dub.m4a`. S6-05 тоже done: 542 теста, sidechain-ducking, два прохода loudnorm, фактические LUFS/TP и предупреждение админу при fallback. S6-06 тоже done: субтитры EN-клипа — построчные, из озвученного текста, без караоке. S6-07 тоже done: 552 теста, сквозной EN- и RU-прогон на живом ffmpeg, 30-секундный клип за 9.9 с при пике RSS 181 МБ; попутно исправлен ложный дрейф из S6-04 (ADR D-063). S6-08 частично закрыт агентом: 3 живых EN-клипа прошли полный путь с локальным Silero и ушли на модерацию, Silero-спайк сгенерирован; edge заблокирован (1006). За заказчиком — прослушивание и замер на целевой машине (ADR D-068).

---

## Сводка

| Этап | Задач | done | in_progress | blocked | todo |
|---|---:|---:|---:|---:|---:|
| 0. Каркас репозитория | 4 | 4 | 0 | 0 | 0 |
| 1. Каркас приложения | 8 | 8 | 0 | 0 | 0 |
| 2. Парсер | 11 | 11 | 0 | 0 | 0 |
| 3. Конвейер | 11 | 11 | 0 | 0 | 0 |
| 4. Публикация | 4 | 4 | 0 | 0 | 0 |
| 5. Доработки | 4 | 0 | 0 | 0 | 4 |
| 6. Локализация EN→RU | 8 | 6 | 1 | 1 | 0 |
| **Итого** | **50** | **44** | **1** | **1** | **4** |

---

## Этап 0 · Каркас репозитория

### S0-01 · Структура каталогов и базовые файлы
- status: done
- owner: agent (scaffold), 2026-11-25
- depends on: —
- area: корень, `src/`, `tests/`, `docker/`, `scripts/`, `data/`
- acceptance:
  - [x] каталоги под модули bot/parser/pipeline/storage/core
  - [x] `.gitignore`, `.env.example`, `config.example.yaml`
  - [x] `README.md`

### S0-02 · Документация проекта
- status: done
- owner: agent (scaffold), 2026-11-25
- depends on: S0-01
- area: `docs/`, `AGENTS.md`
- acceptance:
  - [x] `docs/SPEC.md` v1.1 с уточнениями заказчика (§8)
  - [x] `docs/ARCHITECTURE.md` — карта модулей и инварианты
  - [x] `docs/DECISIONS.md` — ADR-лог
  - [x] `AGENTS.md` — протокол передачи контекста между агентами

### S0-03 · Инициализация git и публикация на GitHub
- status: done
- owner: agent (scaffold), 2026-11-25
- depends on: S0-01, S0-02
- area: `.git/`, remote
- acceptance:
  - [x] `git init`, первый коммит
  - [x] репозиторий создан на GitHub, `main` запушен

### S0-04 · Служебные файлы репозитория
- status: done
- owner: Copilot App fdb2bb91-6c82-4e74-82a8-1b26d76c9776, 2026-11-25
- depends on: —
- area: `LICENSE`, `.editorconfig`, `.github/PULL_REQUEST_TEMPLATE.md`
- acceptance:
  - [x] `LICENSE` добавлен (см. §6.1)
  - [x] `.editorconfig` добавлен (см. §6.2)
  - [x] PR-шаблон добавлен (см. §6.3) и содержит чеклист обновления журналов

---

## Этап 1 · Каркас приложения

### S1-01 · Слой конфигурации
- status: done
- owner: Copilot App fdb2bb91-6c82-4e74-82a8-1b26d76c9776, 2026-11-25
- depends on: —
- area: `src/shorteditor/core/config.py`, `pyproject.toml`
- acceptance:
  - [x] `.env` читается через pydantic-settings, отсутствие обязательного ключа — понятная ошибка на старте
  - [x] `config.yaml` валидируется по схеме; значения по умолчанию соответствуют `config.example.yaml`
  - [x] ручная перезагрузка ConfigManager.reload() реализована; автоматический watcher и вызов из /filters относятся к S2-04
  - [x] unit-тесты на валидацию и дефолты

### S1-02 · Схема БД и машина статусов
- status: done
- owner: Copilot App fdb2bb91-6c82-4e74-82a8-1b26d76c9776, 2026-11-25
- depends on: S1-01
- area: `src/shorteditor/storage/`, `src/shorteditor/core/statuses.py`
- acceptance:
  - [x] таблица `clips` (+ `renders`, `events`/лог), миграции идемпотентны
  - [x] переходы статусов валидируются; недопустимый переход — исключение
  - [x] атомарный «захват» задачи воркером (без двойной обработки)
  - [x] unit-тесты на все переходы из §2.3 ТЗ
  - [x] поле `clips.sent_to_admin_at` и индекс по `(status, sent_to_admin_at)` для скана TTL

### S1-03 · Docker-образ и compose
- status: done
- owner: Copilot App fdb2bb91…, 2026-11-25; проверено agent(merge/verify), 2026-11-26
- depends on: S1-01
- area: `docker/`, `docker-compose.yml`, `pyproject.toml`
- acceptance:
  - [x] Dockerfile на python:3.11-slim-bookworm, устанавливает ffmpeg/fontconfig/ca-certificates, пакет и шрифты OFL Montserrat ExtraBold/Inter Black; создаёт app uid 1000
  - [x] образ собран; внутри `ffmpeg -version` = 5.1.9-0+deb12u1, фильтр `ass` (libass) присутствует, `fc-list` видит оба семейства
  - [x] compose описывает data/logs/models volume, optional `.env`, TZ и одну службу `app`
  - [x] `docker compose config` проходит; команда по умолчанию — `sleep infinity`, а не фиктивный бот
  - [x] кеш моделей постоянный (`./models:/models`, `HF_HOME=/models`); нет загрузки моделей на этапе сборки
  - [x] `pip install -e .` и импорты `shorteditor`, `aiosqlite`, `yaml` проходят
  - [x] запуск контейнера проверен: пользователь `app`, `/models` доступен на запись, образ ~872 МБ
  - [x] исправлено при проверке: `fc-match "Montserrat ExtraBold"` уходил в DejaVu Sans; добавлен `docker/fonts/fonts.conf` с fontconfig-алиасами, после пересборки имена резолвятся в свои файлы

### S1-04 · Скелет бота (aiogram 3)
- status: done
- owner: Copilot CLI 8d1e9d5c-…, 2026-11-26
- depends on: S1-01, S1-03
- area: `src/shorteditor/bot/`
- acceptance:
  - [x] middleware блокирует всех, кроме `TELEGRAM_ADMIN_ID`
  - [x] `/start`, `/status` отвечают
  - [x] структурные логи, корректный graceful shutdown
  - [x] тест middleware «чужой id → отказ»

### S1-05 · Worker-loop и очередь из БД
- status: done
- owner: Copilot CLI, 2026-11-26
- depends on: S1-02, S1-03
- area: `src/shorteditor/core/worker.py`, `src/shorteditor/pipeline/`
- acceptance:
  - [x] цикл берёт задачу из SQLite и не держит состояние очереди в памяти
  - [x] ошибки шага повторяются до `queue.max_attempts`, затем ставятся `failed`, создаётся событие и отправляется одно уведомление
  - [x] обработка последовательная, один клип за раз; `queue.max_concurrent_renders` по умолчанию 1
  - [x] истёкший захват освобождается при старте и в ходе опроса; TTL задаётся `queue.claim_ttl_minutes` (15 минут, минимум 1)
  - [x] `attempt_count` атомарно увеличивается при захвате и сбрасывается после успешного шага
  - [x] integration-тест с фейковым шагом проверяет статус, счётчик попыток и структурный лог

### S1-06 · Логирование и диск-гард
- status: done
- owner: agent (OpenCode), 2026-11-27
- depends on: S1-01
- area: `src/shorteditor/core/logging.py`, `core/disk.py`
- acceptance:
  - [x] JSON-логи с полями `clip_id`, `stage`, `duration_ms`, `error`; ротация
  - [x] проверка свободного места, при < 10 % — событие алерта (раз в N часов, без спама)
  - [x] unit-тесты на формат и на порог

### S1-07 · CI: линт и тесты
- status: done
- owner: agent (OpenCode), 2026-11-27
- depends on: S1-01
- area: `.github/workflows/ci.yml`, `pyproject.toml`
- acceptance:
  - [x] ruff + pytest на push/PR, зелёный на пустом проекте
  - [x] кэш зависимостей, прогон ≤ 3 мин

### S1-08 · Планировщик фоновых задач
- status: done
- owner: Copilot CLI, 2026-11-26
- depends on: S1-01, S1-02, S1-05
- area: `src/shorteditor/core/scheduler.py`
- acceptance:
  - [x] in-process планировщик (asyncio, без внешних брокеров) с регистрацией переданных async jobs: опрос парсера, ежедневная сводка, скан TTL кандидатов и проверка диска
  - [x] защита от двойного запуска при двух инстансах (SQLite advisory-lock с expiry, heartbeat и очисткой просроченных locks)
  - [x] джоба, упавшая с ошибкой, не убивает планировщик; ошибка логируется структурно и отправляется одно уведомление
  - [x] unit-тесты расчёта следующего запуска, пропуска занятого lock, завершения и ошибок jobs

---

## Этап 2 · Парсер

### S2-01 · Клиент Twitch Helix
- status: done
- owner: Copilot CLI + agent (OpenCode), 2026-11-28
- depends on: S1-01, S1-05
- area: `src/shorteditor/parser/twitch.py`
- acceptance:
  - [x] app access token с кэшированием, автообновлением и защитой параллельного refresh
  - [x] `GET /clips` с пагинацией, `first`/`after`, ограничением страниц/клипов и retry 401/429/5xx
  - [x] typed mapping полей клипа и понятные исключения API/сети
  - [x] конфигурация HTTP-клиента и явная зависимость aiohttp
  - [x] fake-session unit-тесты; полный pytest, Ruff и import checks выполнены

### S2-02 · Фильтры и дедупликация
- status: done
- owner: Copilot CLI + agent (OpenCode), 2026-11-29
- depends on: S2-01, S1-02
- area: `src/shorteditor/parser/filters.py`
- acceptance:
  - [x] фильтры из §3.1: категории, каналы, просмотры, `duration ≤ 60`, свежесть 24 ч, whitelist/blacklist, ключевые слова
  - [x] повторный `clip_id` не создаёт запись (`PRIMARY KEY` + `INSERT OR IGNORE`, `create_clip` → `bool`, `existing_clip_ids`)
  - [x] unit-тесты на границы (60 сек — включительно); 120 pytest passed локально и в `python:3.11-slim`, Ruff чистый

### S2-03 · Карточка кандидата в TG
- status: done
- owner: Copilot CLI + agent (OpenCode), 2026-11-29
- depends on: S2-01, S1-04
- area: `src/shorteditor/bot/cards.py`, `handlers.py`, `app.py`
- acceptance:
  - [x] превью, автор, категория, длительность, просмотры, ссылка
  - [x] кнопки «Одобрить»/«Отклонить», идемпотентная обработка callback (двойной клик)
  - [x] статус меняется на `sent_to_admin`, затем `approved`/`rejected`
  - [x] скачивание не стартует до одобрения; 127 pytest passed локально и в `python:3.11-slim`, Ruff чистый

### S2-04 · Редактирование фильтров из TG
- status: done
- owner: Copilot CLI + agent (OpenCode), 2026-11-30
- depends on: S2-02, S1-04
- area: `src/shorteditor/core/config.py`, `src/shorteditor/bot/filters.py`, `src/shorteditor/bot/handlers.py`, `src/shorteditor/bot/app.py`
- acceptance:
  - [x] `/filters` показывает текущие значения; `/filters set` принимает только разрешённые фильтры
  - [x] изменение проходит ParserConfig-валидацию, атомарно сохраняется в `data/parser_overrides.yaml` и применяется без рестарта
  - [x] полные проверки пройдены: 164 pytest passed локально и в `python:3.11-slim`, Ruff чистый, импорты успешны

### S2-05 · TTL карточек модерации №1
- status: done
- owner: agent (OpenCode), 2026-11-30
- depends on: S2-03, S1-02, S1-08
- area: `src/shorteditor/bot/`, `src/shorteditor/storage/`
- acceptance:
  - [x] в `clips` есть `sent_to_admin_at`; TTL из `parser.candidate_ttl_hours`
  - [x] по истечении: статус `rejected`, причина `expired`, карточка редактируется без кнопок
  - [x] поздний клик по старой карточке не меняет статус (idempotent callback)
  - [x] просроченные не попадают в сводку как ручные отказы

### S2-06 · Живой поллинг Twitch и фильтр по языку
- status: done
- owner: agent (WorkBuddy), 2026-12-03
- depends on: S2-01, S2-02, S2-03
- area: `src/shorteditor/parser/`, `src/shorteditor/bot/app.py`, `src/shorteditor/core/config.py`
- контекст: источник по умолчанию — `html`: публичные страницы категорий открываются в headless Chromium, язык и период задаются в UI, карточки читаются из DOM. Helix остался опциональным fallback-драйвером (`parser.source: helix`). Ключи Twitch больше не обязательны при старте.
- acceptance:
  - [x] `ClipPoller`: `build_settings()` → `iter_clips(started_at = now − lookback_hours)` → `select_candidates()` → `create_clip(NEW)` → `send_candidate()`; для Helix дополнительно `get_games()`/`get_users()`
  - [x] `parser_poll` зарегистрирован в `BotApplication.start()` с интервалом `parser.poll_interval_minutes`
  - [x] ключ `parser.languages: list[str]` + правка `EDITABLE_FILTERS`; пусто = фильтр выключен
  - [x] ошибки клиента/фильтра не роняют планировщик: лог + повтор на следующем тике
  - [x] `max_candidates_per_poll` ограничивает карточки за один тик
  - [x] тесты на дедупликацию, лимит, отказ клиента и Helix-ветку
- дополнительно: `WebClipsClient` устойчив к переименованию CSS-классов (поиск по `a[href*="/clip/"]`), язык применяется через UI, период — query-фильтром; при деградации парсинга пишется `parser_poll_failed`.

### S2-07 · Фильтр сексуального контента
- status: done
- owner: agent (WorkBuddy), 2026-12-02
- depends on: S2-02
- area: `src/shorteditor/parser/`, `src/shorteditor/core/config.py`
- acceptance:
  - [x] `parser.title_blocklist` — стоп-лист подстрок в заголовке, причина отказа `blocked_keyword`; редактируется из TG (`/filters set title_blocklist …`)
  - [x] `parser.sexual_filter` — пороги `block_threshold` / `review_threshold`, валидация их порядка
  - [x] `parser/nsfw.py`: `OnnxSexualChecker` (224×224, ImageNet-нормализация, 2 или 5 классов), `sexual_score()` суммирует hentai/porn/sexy
  - [x] `select_candidates(..., sexual_filter=…)`: `BLOCKED` → отказ с причиной `sexual`, `REVIEW` → клип принят и попадает в `FilterResult.flagged`
  - [x] отсутствие модели/рантайма/превью не блокирует клип (`None` = проверка не выполнялась)
  - [x] `CandidateCard.warning` — пометка «проверь превью» в карточке
  - [x] extra `[nsfw]` (`onnxruntime`, `pillow`, `numpy`); тесты идут без него
- не сделано: подключение к живому поллингу — часть S2-06; файл модели `models/nsfw.onnx` в репозиторий не входит

### S2-08 · Предмодерационная проверка языка речи и очистка журнала
- status: done
- owner: agent (WorkBuddy), 2026-12-03
- depends on: S2-06, S2-07
- area: `src/shorteditor/parser/language.py`, `src/shorteditor/parser/poller.py`, `src/shorteditor/storage/repository.py`, `src/shorteditor/bot/expiry.py`, `src/shorteditor/bot/app.py`, `core/config.py`
- контекст: метка языка Twitch относится к стриму, а не к конкретному клипу, поэтому кириллица в заголовке отсекала не все иноязычные ролики. Дополнительно journal дедупликации и событий рос без ограничения.
- acceptance:
  - [x] `parser.journal_retention_days: 7`; задача `journal_cleanup` в планировщике удаляет `clips` и `events` старше срока, сравнивая ISO-временные метки
  - [x] `parser.language_detection`: `enabled`, `model`, `segment_seconds: 10`, `min_probability`, `timeout_seconds`
  - [x] `AudioLanguageDetector`: `yt-dlp -g` → `ffmpeg` вырезает 10 с из середины клипа в 16 кГц mono WAV → `faster-whisper.detect_language()`
  - [x] `ClipPoller` вызывает проверку после фильтров и до отправки карточки админам; язык вне `parser.languages` или вероятность ниже порога → отказ
  - [x] сбой/отсутствие модели, ffmpeg или прямой ссылки не блокирует клип: решение остаётся за уже применёнными фильтрами
  - [x] тесты: очистка журнала, извлечение среднего сегмента, трёхзначный возврат `detect_language()`, отказ в поллере и неблокирующие ошибки; Ruff и полный pytest зелёные
- нюанс: время проверки зависит от 10-секундного фрагмента и CPU-модели `tiny`; модель предварительно загружена в кэш Hugging Face на хосте

### S2-11 · Устойчивость воронки кандидатов
- status: done
- owner: agent (OpenCode), 2026-12-04
- depends on: S2-06, S2-08, S2-10
- area: `src/shorteditor/parser/poller.py`, `src/shorteditor/bot/cards.py`, `src/shorteditor/bot/handlers.py`, `src/shorteditor/storage/repository.py`
- контекст: живой опрос стабильно давал `accepted: 0`, хотя часть отказов была ложной. Иноязычные клипы не сохранялись в журнал и перекачивались каждый тик; длинные Twitch-slug не влезали в 64-байтный `callback_data` и карточка падала с `BUTTON_DATA_INVALID`; клип, оставшийся в `new` после сбоя доставки, больше не отправлялся, потому что `INSERT OR IGNORE` возвращал `False`.
- acceptance:
  - [x] language-отказы сохраняются в `clips` как `rejected` с причиной `language_audio:<lang>:<prob>` и на следующем тике считаются дубликатами
  - [x] `build_keyboard` укладывает `callback_data` в 64 байта: читаемый формат, затем компактный `a:<id>`/`r:<id>`, иначе карточка уходит без кнопок решения
  - [x] `parse_callback` понимает оба формата; роутер ловит `clip:`, `a:` и `r:`
  - [x] клип в `new` с уже существующей строкой отправляется повторно, а не пропускается
  - [x] счётчик `sent` в `parser_poll_succeeded` больше не всегда 0; добавлен `skipped`
  - [x] unit-тесты на негативный кэш, повторную доставку, компактные callback и запись `rejected`; полный pytest и Ruff зелёные
- не сделано: политика низкой уверенности языка (сейчас любой нецелевой язык — отказ) и границы слов в `title_blocklist` — отдельные задачи

---

## Этап 3 · Конвейер

### S3-01 · Скачивание клипа
- status: done
- owner: lead (DSH), 2026-11-30
- depends on: S1-05, S2-03
- area: `src/shorteditor/pipeline/download.py`
- acceptance:
  - [x] yt-dlp качает MP4 в `data/downloads/<clip_id>/`, проверка что файл валиден (ffprobe)
  - [x] ретраи до 3, таймаут, очистка мусора при ошибке
  - [x] статус `downloading` → `transcribing`

### S3-02 · Извлечение аудио
- status: done
- owner: lead (DSH), 2026-11-30
- depends on: S3-01
- area: `src/shorteditor/pipeline/audio.py`
- acceptance:
  - [x] ffmpeg → WAV 16 kHz mono в `data/audio/`
  - [x] unit-тест на команду, integration — на коротком сэмпле

### S3-03 · Транскрипция (интерфейс + faster-whisper)
- status: done
- owner: agent (OpenCode), 2026-11-30
- depends on: S3-02, S1-01
- area: `src/shorteditor/pipeline/transcribe.py`
- acceptance:
  - [x] `transcribe(audio) -> list[Word]` с `start`, `end`, `text`
  - [x] модель/язык/`word_timestamps` из конфига, `initial_prompt` и `glossary` применяются
  - [x] транскрипт сохраняется в БД (для переделки без повторного ASR)
  - [x] провайдер подменяем (stub в тестах)
  - [x] реализация триггера fallback строго по §3.4 ТЗ v1.2
  - [x] тест «fallback срабатывает один раз»

### S3-04 · Постобработка текста
- status: done
- owner: agent (OpenCode), 2026-11-30
- depends on: S3-03
- area: `src/shorteditor/pipeline/text.py`
- acceptance:
  - [x] удаление филлеров/повторов без сдвига таймкодов
  - [x] строки ≤ 25 символов и ≤ 6 слов, границы по словам
  - [x] unit-тесты на русском: длинные слова, дефисы, эмодзи

### S3-05 · Генератор `.ass`
- status: done
- owner: agent (OpenCode), 2026-11-30
- depends on: S3-04, S1-01
- area: `src/shorteditor/pipeline/subtitles.py`
- acceptance:
  - [x] karaoke-режим с тегами `\k` по словам; fallback — построчные фразы
  - [x] стиль из конфига: шрифт, 68 px, обводка 5 px, позиция 60 % высоты
  - [x] корректные таймкоды `h:mm:ss.cc`, экранирование спецсимволов
  - [x] snapshot-тесты на готовый `.ass`

### S3-06 · Рендер одним проходом
- status: done
- owner: agent (OpenCode), 2026-11-30
- depends on: S3-05, S3-01, S1-03
- area: `src/shorteditor/pipeline/render.py`
- acceptance:
  - [x] 1080×1920: размытая копия на весь кадр + исходник целиком (contain) + `ass=` субтитры
  - [x] libx264 preset medium crf 20, AAC 192k, `-movflags +faststart`
  - [x] исходник не кропается и не зумится
  - [x] статус `rendering` → `sent_for_review`, файл в `data/rendered/`
  - [x] `fps: auto`, не выше 60, с допустимым даунсемплом исходника 60 fps до 30 по конфигу

### S3-07 · Модерация №2 и переделка
- status: done
- owner: agent (WorkBuddy), 2026-12-01
- depends on: S3-06, S1-04
- area: `src/shorteditor/bot/handlers.py`, `src/shorteditor/bot/review.py`, `src/shorteditor/bot/cards.py`, `src/shorteditor/pipeline/render.py`, `src/shorteditor/pipeline/cleanup.py`
- acceptance:
  - [x] отправка видео + кнопки «Опубликовать»/«На переделку»/«Отказ»
  - [x] переделка: правка текста субтитров, karaoke on/off, хук → `rendering` без повторной транскрипции
  - [x] отказ → `rejected`, TEMP удаляется, автор не банится
  - [x] версии рендера сохраняются

### S3-08 · Обработка ошибок конвейера
- status: done
- owner: agent (WorkBuddy), 2026-12-05
- depends on: S1-05, S3-01, S3-06
- area: `src/shorteditor/pipeline/`, `src/shorteditor/core/`, `tests/integration/`
- контекст: ретраи и уведомление уже жили в `Worker` (`queue.max_attempts: 3`), но ни один тест не доказывал, что упавший шаг действительно доводит клип до `failed` и не останавливает очередь. S3-10 добавила ещё один класс ошибок (`RenderValidationError`), и без такого теста регрессия была бы незаметной.
- acceptance:
  - [x] любой шаг → до 3 попыток, затем `failed` + уведомление с текстом ошибки
  - [x] ошибка не блокирует очередь
  - [x] integration-тест «падает скачивание» и «падает рендер»
- итог: `tests/integration/test_pipeline_failures.py` — два сценария на реальном `Worker` с `max_attempts=3`: падение `DownloadStep` (yt-dlp недоступен) и падение `RenderStep` (ffmpeg вернул код 1). В обоих случаях клип уходит в `failed`, админ получает ровно одно уведомление с текстом ошибки, рабочий каталог очищается, а второй клип в очереди доходит до `transcribing` / `sent_for_review`. Попутно выяснилось, что после падения скачивания клип остаётся в `downloading`, поэтому воркер обязан обрабатывать оба статуса — это зафиксировано в тесте.

### S3-09 · Контроль размера видео под лимит Telegram
- status: done
- owner: agent (WorkBuddy), 2026-12-04
- depends on: S3-06
- area: `src/shorteditor/pipeline/render.py`, `src/shorteditor/bot/notifications.py`
- контекст: усадка и fallback-документ уже стояли в коде, но жили в разных порогах: рендер ужимал до 45 МБ, а нотификатор отправлял видео до 50 МБ, поэтому файл 46–50 МБ уходил видео вопреки ТЗ. Итоговый `crf` и размер оставались только в логах — по готовому файлу нельзя было понять, ужимался он или нет.
- acceptance:
  - [x] после рендера проверяется размер файла, при > 45 МБ — до 2 перекодирований `crf +4`
  - [x] если всё равно > 45 МБ — отправка документом + предупреждение админу, модерация не блокируется
  - [x] размер и итоговый `crf` пишутся в лог и в `meta.json`
  - [x] unit-тест на логику шага (без реального кодирования, мок ffprobe/ffmpeg)
- итог: `_fit_size()` возвращает `FitOutcome` (файл, финальный `crf`, число усадок, размер, флаг `oversized`), рядом с видео пишется `meta.json` (`schema_version: 1`, блок `render` из §3.8 + `size_limit_mb`/`shrink_attempts`/`oversized`), в лог добавлено событие `render_meta_written`. Порог нотификатора берётся из `render.max_size_mb` и жёстко ограничен 50 МБ Bot API (`min`), поэтому 46–50 МБ больше не уходят видео.

### S3-10 · Валидация готового рендера
- status: done
- owner: agent (WorkBuddy), 2026-12-05
- depends on: S3-06
- area: `src/shorteditor/pipeline/validation.py`, `src/shorteditor/pipeline/render.py`, `tests/integration/`
- контекст: `RenderStep` доверял ffmpeg — если файл существовал и был непустым, он уходил админу. Ошибка в фильтре, потерянная аудиодорожка или случайный кроп всё равно давали играбельный файл, и заметить это можно было только глазами.
- acceptance:
  - [x] ffprobe-проверки: 1080×1920, длительность = длительность входа ±0.5 с, видео h264, аудио aac, есть аудиодорожка
  - [x] проверка «не покропали»: сравнение кадра исходника и кадра рендера по центральной полосе (SSIM/перцептивный хэш) выше порога, указанного в конфиге
  - [x] при провале — шаг ретраится, затем `failed` с понятной причиной
  - [x] валидация вынесена из S3-06 в отдельный шаг пайплайна
- итог: `pipeline/validation.py` — `RenderValidator` с отчётом `ValidationReport`. Проверяет размер кадра, `h264`/`aac` (имя энкодера маппится в имя кодека), наличие аудиодорожки, длительность и SSIM между исходником и рендером. Кадр берётся на 25 % длительности, сравнивается **верхняя половина** вписанного прямоугольника: субтитры ниже и не занижают оценку. Эталон длительности — сам файл исходника, а не `clips.duration_sec`: Twitch отдаёт целые секунды, и 59.6-секундный клип выглядел бы как 59. На живых рендерах SSIM 0.98–0.99, при сравнении с размытым фоном — 0.66, порог 0.80. Провал удаляет файл, помечает версию `renders.status = failed` с причиной и оставляет клип в `rendering` — воркер ретраит до `queue.max_attempts`, затем `failed` + уведомление. Если SSIM не удалось измерить (нет ffmpeg, битый фильтр), клип не теряется: пишется `render_ssim_unavailable`, проверка пропускается. Отчёт попадает в `meta.json` (`validation`) и в колонки `renders.video_codec`/`audio_codec`.

### S3-11 · Перехват карточки одним админом
- status: done
- owner: agent (OpenCode), 2026-12-04
- depends on: S2-03, S3-07
- area: `src/shorteditor/storage/`, `src/shorteditor/bot/cards.py`, `src/shorteditor/bot/handlers.py`, `src/shorteditor/bot/expiry.py`
- контекст: карточка уходила всем админам сразу, решение мог нажать любой. Данные не портились (`transition()` атомарен), но проигравший видел «Клип уже обработан», а кнопки на чужих карточках оставались активными. Панель переделки тоже была общей: два админа могли одновременно править текст/хук. В соседнем ParsBot это решено перехватом: уведомление → «Взять инициативу» → владелец, остальные уведомлены, тайм-аут 10 минут.
- acceptance:
  - [x] карточка кандидата приходит с кнопкой «Взять инициативу», а не с approve/reject
  - [x] перехват атомарен в SQLite; частичный уникальный индекс не даёт одному админу держать два активных клипа
  - [x] первый нажавший получает кнопки «Одобрить/Отклонить», остальные — «Клип уже взял <имя>»; их копии теряют кнопки
  - [x] решение принимает только владелец; чужое нажатие не меняет статус и объясняет, кто владелец
  - [x] 10 минут бездействия возвращают клип в очередь: кнопка «Взять» снова активна, админы уведомлены
  - [x] занятой админ не получает новые карточки, пока не завершит текущую
  - [x] все доставленные копии карточки хранятся в `clip_cards`; TTL-истечение и решение обновляют каждую
  - [x] модерация №2: видео уходит владельцу; публиковать/отклонять/переделывать может только он
  - [x] unit-тесты на атомарность перехвата, занятость, тайм-аут, чужое нажатие и обновление копий; pytest и Ruff зелёные

---

## Этап 4 · Публикация

### S4-01 · Хранилище готовых роликов в приватном Telegram-канале
- status: done
- owner: agent (WorkBuddy), 2026-12-03
- depends on: S3-06, S1-01
- area: `src/shorteditor/storage/telegram_publisher.py`, `bot/review.py`, `storage/database.py`
- контекст: заказчик отказался от R2. Готовый рендер отправляется в приватный канал как **документ** (`sendDocument`), поэтому Telegram не пережимает видео. Поддержано несколько админов: `TELEGRAM_ADMIN_IDS` + старый `TELEGRAM_ADMIN_ID`.
- acceptance:
  - [x] `sendDocument` в канал из `TELEGRAM_STORAGE_CHANNEL_ID`, без потери разрешения
  - [x] в БД пишутся `storage_chat_id`, `storage_message_id`, `storage_file_id`, `storage_url`, `published_at` (схема v5)
  - [x] ссылка вида `https://t.me/c/<id>/<message_id>` для админов канала
  - [x] ошибка загрузки не закрывает модерацию: `PUBLISH_FAILED`, клип остаётся `sent_for_review`
  - [x] ключи R2 больше не обязательны при старте
  - [x] тесты на publisher, ссылку канала, мульти-админов и миграцию
- примечание: R2-код не реализовывался и в v1 не появится — заказчик подтвердил замену на канал (уточнение U-13, ADR D-045); `parser.publish.provider` оставлен как `telegram`. `meta.json` остаётся локальным sidecar с `render`-блоком §3.8 (S3-09): полная схема с `channel`/`category`/`clip`/`published_at` описывала объект в R2 и в v1 не заполняется. Долг: идемпотентность повторной публикации (сейчас создаёт второе сообщение в канале) — вынести в отдельную задачу, если понадобится.

### S4-02 · Очистка TEMP и диск-гард в цикле
- status: done
- owner: agent (WorkBuddy), 2026-12-05
- depends on: S4-01, S1-06
- area: `src/shorteditor/pipeline/cleanup.py`, `bot/review.py`, `bot/handlers.py`, `bot/app.py`, `core/disk.py`
- контекст: `ClipCleaner`, диск-гард и отказ с очисткой уже работали; не хватало главного — после успешной публикации мастер оставался на диске, а флаги `publish.cleanup_temp_after_publish/reject` не читались нигде.
- acceptance:
  - [x] после `published`/`rejected` каталог клипа удаляется полностью (cleaner вызывается в `publish_clip` только после успешной загрузки в канал, флаги проброшены из конфига через `create_handlers`)
  - [x] логика не удаляет файлы других клипов и БД (тест: соседний клип и `shorteditor.db` целы; `clip_directory` запрещает `..`, `/`, `\`, `\0`)
  - [x] при < 10 % свободного места — алерт админу (`DiskGuard`, `notifications.disk_free_alert_percent`, повтор не чаще `disk_alert_repeat_hours`; 10 unit-тестов на порог, троттл, восстановление и отказ отправки)
- итог: 3 новых теста в `tests/unit/test_review.py`. При неудачной загрузке TEMP **не** удаляется — это единственная копия мастера.

### S4-03 · Уведомления и ежедневная сводка
- status: done
- owner: agent (WorkBuddy), 2026-12-05
- depends on: S4-01, S1-04
- area: `src/shorteditor/bot/digest.py`, `storage/repository.py`, `bot/handlers.py`, `bot/app.py`
- контекст: карточка кандидата, готовое видео и `failed` уже отправлялись; в расписании была задача `daily_digest`, но **не было колбэка**, поэтому сводка не отправлялась.
- acceptance:
  - [x] уведомления: новый кандидат (`ClipPoller`), готовое видео (`TelegramReviewNotifier`), `failed` (воркер)
  - [x] сводка раз в сутки в `notifications.daily_digest_at`: найдено/одобрено/опубликовано — `send_daily_digest` зарегистрирован как `jobs["daily_digest"]`; «одобрено» считается по событиям `status_transition → approved`, «опубликовано» — по `published_at`
  - [x] ссылка `https://t.me/c/<id>/<message_id>` в уведомлении о публикации (в подписи карточки после нажатия «Опубликовать», `ClipRecord.storage_url`)
  - [x] `expired`-клипы учитываются отдельной строкой, а не в «отклонено админом» (`rejection_reason = 'expired'`)
- итог: `repository.digest_counts(hours=24)` + 4 теста в `tests/unit/test_digest.py`; сводка уходит всем доступным админам через общий `TelegramNotifier`.

### S4-04 · E2E-прогон и замер производительности
- status: done
- owner: agent (WorkBuddy), 2026-12-05
- depends on: S4-01, S4-02, S4-03, S3-08
- area: `tests/integration/test_e2e_closed_loop.py`, `scripts/demo_run.py`, `docs/HANDOFF.md`
- контекст: живой Telegram/Twitch в этой сессии не трогались — вместо этого замокан только `Bot.send_document`, а весь код между «одобрен» и «опубликован» (ffmpeg, валидатор, publisher, cleanup) настоящий.
- acceptance:
  - [x] полный цикл на тестовом клипе: найден → одобрен → отрендерен → отправлен документом в канал — integration-тест с реальным ffmpeg, валидацией и `TelegramChannelPublisher` на заглушке бота; байты в «канале» совпадают с рендером, TEMP удалён, `published_at`/`storage_*` записаны
  - [x] рестарт в середине рендера не теряет задачу — первый `Worker` умирает на первой попытке, второй подхватывает клип из `rendering` и доводит до `sent_for_review`
  - [x] замер ≤ 15 мин на клип: 30-секундный клип от генерации исходника до `published` — **11.3 с** локально (3-секундный — 6.2 с). **3–5 видео/день на 2 vCPU / 4 GB не измерялось**: машина замера — 16 logical CPU / 23.7 GB; нужен прогон на целевом VPS
  - [x] результат замера записан в `docs/HANDOFF.md`
- итог: 2 integration-теста, 493 теста всего. Демо-скрипт больше не обещает «R2 появится в S4-01».

---

## Этап 5 · Доработки (после v1)

### S5-01 · Контентная классификация кандидатов
- status: todo
- owner: —
- depends on: S4-04
- area: `src/shorteditor/parser/` (+ внешняя модель)
- acceptance:
  - [ ] предварительный скоринг короткого листа кандидатов, порог в конфиге, флаг on/off

### S5-02 · LLM-нормализация субтитров (опционально)
- status: todo
- owner: —
- depends on: S3-05
- area: `src/shorteditor/pipeline/text.py`, `transcribe.py`
- acceptance:
  - [ ] `normalize(words) -> words` за флагом, число слов сохраняется (проверка выравниванием)
  - [ ] `temperature=0`, таймаут, fallback на сырой транскрипт при любом сбое
  - [ ] кэш по хэшу аудио+промпта, версия результата в БД
  - [ ] таймкоды не изменяются (тест)

### S5-03 · Расширенные стили и шаблоны хуков
- status: todo
- owner: —
- depends on: S3-05
- area: `src/shorteditor/pipeline/subtitles.py`, `config`
- acceptance:
  - [ ] набор пресетов стиля, шаблоны хуков, выбор из TG

### S5-04 · Публикация в соцсети
- status: todo
- owner: —
- depends on: S4-04
- area: `src/shorteditor/pipeline/`, новые интеграции
- acceptance:
  - [ ] отдельный ADR с выбором API и рисками ToS
  - [ ] публикация хотя бы в одну платформу, отключаемая флагом

---

## Этап 6 · Локализация англоязычных клипов (EN→RU)

Полное ТЗ: `docs/SPEC-DUBBING.md`. Уточнение: U-12. Решение: D-058.
Порядок: сначала S6-01, затем параллельно S6-02/S6-03, дальше S6-04 → S6-05/S6-06 → S6-07.

### S6-01 · Языковая маршрутизация ru/en и конфиг дубляжа
- status: done
- owner: agent (WorkBuddy), 2026-12-05
- depends on: —
- area: `src/shorteditor/parser/`, `src/shorteditor/core/config.py`, `src/shorteditor/core/statuses.py`, `src/shorteditor/pipeline/transcribe.py`, `src/shorteditor/storage/`, `config.example.yaml`, `.env.example`, `docs/`
- acceptance:
  - [x] `parser.languages: ["ru", "en"]` в `config.example.yaml`, одно окно `parser.lookback_hours: 168`; языки вне списка отклоняются с `language_audio:<lang>:<prob>`
  - [x] язык из аудиодетекции пишется в `clips.language` (схема v7); `parser/web.py` пишет `"unknown"` вместо `languages[0]`, мета-метка Twitch больше не отклоняет клип при включённой аудиодетекции
  - [x] порог детекции 0.35; после полной транскрипции Whisper подтверждает язык, при расхождении — `FAILED` до дубляжа (`transcribe_language_mismatch`)
  - [x] `transcribe.language` передаётся per-clip; жёсткий `"ru"` — только default конфига
  - [x] `en`-клип доходит до карточки модерации, `ru`-клип идёт старым путём: перевод/TTS появятся в S6-02…S6-04, до этого язык используется только для ASR
  - [x] блоклист заголовков (`parser.title_blocklist`) — подстроки без регистра, уже содержит английские (`onlyfans`, `nsfw`, `strip`, `nude`, `topless`, …); короткие слова вроде `ass` **не** добавлены, чтобы не ловить `class`/`glass`
  - [x] в логе тика `parser_poll_succeeded` — разбивка `languages: {ru, en, other}`
  - [x] конфиг `dubbing.*` с валидацией: `enabled`, `source_languages`, `target_language`, `translation.provider`, `tts.provider`/`fallback_provider`, `voice.*`, `audio.duck_db = -16`, `duck_mode: sidechain`; невалидные значения отклоняются Pydantic
  - [x] секреты (`YANDEX_TTS_API_KEY`, `ELEVENLABS_API_KEY`) — закомментированы в `.env.example`, в `config.example.yaml` только дефолты
  - [x] 8 тестов `tests/unit/test_language_routing.py`; pytest/Ruff зелёные
- итог: статус `DUBBING` добавлен в машину состояний (`transcribing → dubbing → rendering`, `revision → dubbing`) — сам `DubStep` появится в S6-04. Боевой `config.yaml` **намеренно** оставлен с `languages: ["ru"]`: включать EN до готовности перевода и TTS нельзя, иначе клипы попадут к админу с англоязычными субтитрами. Миграция `clips.language` — v7; таблица `dubs` переносится на v8 (D-062).

### S6-02 · Переводчик EN→RU за интерфейсом
- status: done
- owner: —
- depends on: S6-01
- area: `src/shorteditor/pipeline/translation.py`, `tests/unit/`
- acceptance:
  - [x] протокол `Translator.translate(segments, source_language, target_language, glossary, max_chars)` сохраняет `start`/`end` и число сегментов
  - [x] локальная реализация на CTranslate2 `Helsinki-NLP/opus-mt-en-ru` int8; модель не грузится, пока перевод не нужен
  - [x] глоссарий из `dubbing.glossary` применяется до/после перевода, версия глоссария входит в ключ кэша
  - [x] кэш `data/dubbing/<clip_id>/translation.json` по `sha256(clip_id + text + glossary_version + model)`
  - [x] мат и сленг не смягчаются; тест на характерные фразы
  - [x] таймаут и до 3 попыток; при сбое — понятная ошибка для fallback из S6-04
  - [x] логи `translation_started/done/failed` с `clip_id`, `segments`, `chars`, `duration_ms`
  - [x] unit-тесты: заглушка, сохранение таймкодов, кэш, глоссарий, таймаут
- итог: `TranslationService` — глоссарий до/после бэкенда, кэш по `sha256(clip_id + языки + текст + glossary_version + модель)`, `attempts` из `dubbing.retries`, таймаут из `dubbing.translation.timeout_seconds`. `Ct2TextTranslator` импортирует `ctranslate2`/`tokenizers` лениво и поддерживает только `en→ru`. При `max_chars` пишется `translation_segment_too_long`; само сокращение остаётся за S6-06. 11 unit-тестов, 513 тестов всего.

### S6-03 · TTS за интерфейсом и определение пола голоса
- status: in_progress
- owner: agent (WorkBuddy), 2026-12-05
- depends on: S6-01
- area: `src/shorteditor/pipeline/tts.py`, `tests/unit/`, `scripts/tts_spike.py`
- acceptance:
  - [ ] спайк §6.6 прогнан на 5 фразах (мат, английские термины, длинная фраза, числительные, ник) на edge и Silero; результат в HANDOFF, глоссарий транслитерации зафиксирован — **блокировано**: в sandbox запрещён сетевой синтез и нет прослушивания; скрипт `scripts/tts_spike.py --provider edge|silero` готов, таблица заполняется заказчиком
  - [x] протокол `SpeechSynthesizer.synthesize(text, voice, language, speed)` возвращает путь и длительность
  - [x] edge-tts (бесплатный API) — основной провайдер; Silero MIT — локальный резерв; платных провайдеров нет (ADR D-064)
  - [x] ключи API не нужны: edge-tts работает без ключа, Silero — локально; `yandex`/`elevenlabs` отклоняются валидацией конфига
  - [x] синтез по сегментам, а не одним куском; длительность меряется ffprobe
  - [x] определение пола: override канала → медианная F0 по нескольким сегментам (порог 165 Гц) → мужской по умолчанию; лог `dubbing_gender_uncertain`
  - [x] голоса `voice_male`/`voice_female` и `fallback_voice_*` из конфига, без хардкода в коде
  - [x] таймаут, до 3 попыток, пустой/битый файл — повтор
  - [x] unit-тесты: провайдер-заглушка, fallback edge→Silero, выбор голоса по полу, таймаут, отказ платных провайдеров
  - [ ] замер: 60-секундный клип синтезируется за ≤ 60 с на 2 vCPU — **не проведён**: нет сети для edge-tts и целевой машины; локальный бенчмарк конвейера (S6-07) даёт 9.9 с на 30-секундный клип без реального синтеза
- итог (код): `TtsService` с fallback/ретраями, провайдеры Yandex/edge/Silero/ElevenLabs, `probe_duration` через ffprobe, `detect_gender` по медианной F0 с автоповтором; 14 unit-тестов, 527 тестов всего. Провайдеры не вызывались вживую — только заглушки.

### S6-04 · Статус DUBBING и сборка русской дорожки
- status: done
- owner: agent (WorkBuddy), 2026-12-05
- depends on: S6-02, S6-03
- area: `src/shorteditor/pipeline/dubbing.py`, `src/shorteditor/core/statuses.py`, `src/shorteditor/storage/`, `src/shorteditor/bot/app.py`
- acceptance:
  - [x] `ClipStatus.DUBBING` между `TRANSCRIBING` и `RENDERING`; для `ru` статус пропускается
  - [x] worker обрабатывает `DUBBING`, переходы `TRANSCRIBING → DUBBING → RENDERING` и `→ FAILED`
  - [x] переход `REVISION → DUBBING` для переделки с правкой текста: пересинтез только затронутых сегментов, остальные из кэша
  - [x] `DubStep`: транскрипт → перевод → TTS по сегментам → atempo 0.85–1.15 → сборка по `start`/`end` → `dub.m4a`
  - [x] если TTS длиннее слота: atempo, затем сокращение текста (до 2 итераций); без наложения сегментов
  - [x] если короче — тишина до `end`; суммарный дрейф ≤ 300 мс
  - [x] миграция БД v8: таблица `dubs` (`clip_id`, `version`, `status`, `source_language`, `target_language`, `tts_provider`, `voice`, `voice_gender`, `translation_path`, `audio_path`, `metrics_json`, `created_at`, `updated_at`)
  - [x] кэш `data/dubbing/<clip_id>/{translation.json,tts/seg_*.wav,dub.m4a,dubbing.json}`; при переделке переиспользуются неизменённые сегменты
  - [x] `meta.json` получает блок `dubbing` (провайдер, голос, пол, `duck_mode`, atempo, LUFS, fallback) и `schema_version: 2`; S4-01 обновляет файл слиянием, не теряя блок
  - [x] unit/integration-тесты: подгонка длительности, сборка без наложений, миграция v8, RU-клип не затронут
- итог: `DubStep` собирает дорожку из сегментов Whisper; неизменённые сегменты переиспользуются через хэш-кэш перевода/TTS, русский текст финальных сегментов пишется в `dubbing.json` — оттуда его возьмёт S6-06, чтобы субтитры дословно совпадали с озвучкой. `meta.json` для EN-клипа получает `schema_version: 2` и блок `dubbing`; RU-клип остаётся на v1. 9 unit-тестов, 540 тестов всего. LUFS/ducking-метрики приходят в S6-05.

### S6-05 · Ducking, микс и сохранение игрового звука
- status: done
- owner: agent (WorkBuddy), 2026-12-06
- depends on: S6-04
- area: `src/shorteditor/pipeline/mixing.py`, `src/shorteditor/pipeline/dubbing.py`, `src/shorteditor/pipeline/render.py`, `src/shorteditor/bot/cards.py`
- acceptance:
  - [x] оригинал глушится sidechain-компрессором под TTS-дорожкой (`duck_db` −16 дБ как целевое ослабление); в паузах между фразами игра не приглушена
  - [x] fallback: постоянное приглушение на `duck_db` с `duck_mode: "constant"` и предупреждением админу; клип не теряется
  - [x] игровой звук/музыка слышны, английская речь не перекрывает русскую — проверено на синтетике (ducking −6.8 дБ среднее по клипу); живая запись за заказчиком
  - [x] loudnorm двумя проходами: −16 LUFS integrated ±1, true peak ≤ −1.5 dBTP, без клиппинга; фактические значения меряются на готовом файле, выход за окно логируется `dubbing_loudnorm_out_of_range`
  - [x] `RenderStep`/`build_render_command` принимают внешнюю дорожку вторым входом (`-i dub.m4a`, `-map 1:a`); видео-фильтры не меняются
  - [x] `meta.json` фиксирует `duck_mode`, фактическое ослабление (`measured_duck_db`), `original_gain_db`, `tts_gain_db`, LUFS и true peak
  - [x] `VocalSeparator` остаётся интерфейсом-заглушкой (Demucs вне v1)
  - [x] unit-тесты микса, LUFS/true peak, fallback; integration — рендер с `dub.m4a`
- итог: `DubMixer` строит `sidechaincompress → amix → loudnorm` двумя проходами; при отказе графа переходит на постоянное приглушение, при отказе обоих — отдаёт `dub.m4a` без микса. Фактическое ослабление считается как разница `mean_volume` оригинала и приглушённой дорожки, LUFS/TP — на готовом файле. Карточка модерации помечает `🌐 EN→RU · AI-озвучка` и предупреждает, если ducking ушёл в fallback. 542 теста.

### S6-06 · Русские субтитры для EN-клипов
- status: done
- owner: agent (WorkBuddy), 2026-12-06
- depends on: S6-02, S3-05
- area: `src/shorteditor/pipeline/subtitles.py`, `src/shorteditor/pipeline/dubbing.py`, `src/shorteditor/pipeline/render.py`
- acceptance:
  - [x] текст субтитров для `en` — перевод сегментов, таймкоды только из Whisper
  - [x] обычные построчные субтитры, **без караоке**; для `ru` караоке не меняется
  - [x] разбиение на строки ≤ 25 символов / ≤ 6 слов после перевода, без потери сегментов
  - [x] `.ass` и шаблон 1080×1920 без изменений; шрифт/обводка/позиция как у RU
  - [x] при нехватке места текст сокращается, а не растягиваются таймкоды
  - [x] текст субтитров дословно совпадает с текстом TTS; при сокращении сокращаются оба
  - [x] unit-тесты: EN→RU субтитры, отсутствие караоке для EN, сохранение таймкодов, RU-регрессия
- итог: `lines_from_segments` собирает строки из `dubbing.json → segments[].text` (то есть из того, что реально озвучено), делит `start`/`end` сегмента между словами пропорционально длине и отдаёт в тот же `split_into_lines` с лимитами 25/6. `RenderStep` при наличии блока дубляжа принудительно ставит `mode: "lines"`, поэтому караоке по английским словам не появляется; RU-путь не тронут. Таймкоды не растягиваются: длинный текст дробится на строки. 7 unit-тестов.

### S6-07 · E2E англоязычного клипа и замер
- status: done
- owner: agent (WorkBuddy), 2026-12-06
- depends on: S6-05, S6-06
- area: `tests/integration/`, `scripts/`, `docs/`
- acceptance:
  - [x] EN-клип проходит весь путь в закрытом контуре: транскрипт → перевод → TTS → ducking → рендер → `sent_for_review` (реальный ffmpeg, реальный микс, реальный рендер и валидатор; заглушки только переводчик и TTS — им нужны модель, сеть и ключи)
  - [x] субтитры русские, озвучка русская, голос берётся по полу из `dubbing.json`; слышимость игры проверена объективно (sidechain, `measured_duck_db` в meta), субъективно — за заказчиком
  - [x] карточка модерации получает блок `dubbing`; строка `🌐 EN→RU · AI-озвучка` собирается `format_dubbing_line` (unit-тест)
  - [x] RU-клип проходит старый путь без изменений (караоке, `schema_version: 1`, без блока `dubbing`)
  - [x] замер: 30-секундный клип — дубляж 3.9 с, рендер 6.1 с, пик RSS 181 МБ; результат в `docs/HANDOFF.md` и `README.md`, повторяется `scripts/dubbing_bench.py`
  - [x] обновлены `meta.json`, `dubs`, HANDOFF, README; ADR D-063 (дрейф и метрики микса)
  - [x] pytest/Ruff зелёные
- итог: `tests/integration/test_e2e_dubbing.py` — два сквозных теста (EN и RU) на живом ffmpeg. Найден и исправлен баг S6-04: дрейф считался как `abs(...)`, поэтому любой сегмент короче слота давал ложное предупреждение `dubbing_drift_above_budget`; теперь `drift_ms()` считает только переполнение. Живой EN-клип с реальными Yandex/edge и прослушивание вынесены в S6-08 — для них нужны ключи, сеть и уши заказчика.

### S6-08 · Живой EN-клип, прослушивание и спайк TTS
- status: blocked
- owner: заказчик
- depends on: S6-03, S6-07
- area: `docs/HANDOFF.md`, `scripts/tts_spike.py`, `scripts/dubbing_bench.py`
- acceptance:
  - [ ] спайк §6.6 прогнан на 5 фразах (edge и Silero), результат и глоссарий транслитерации зафиксированы в HANDOFF — Silero 5/5 сгенерирован, edge 5/5 отклонён с close code 1006
  - [x] живой EN-клип 30–60 с из Twitch проходит путь целиком с реальными провайдерами — 3 клипа (31.6 / 25.7 / 26.15 с), все `sent_for_review`, ADR D-068
  - [ ] прослушивание: русская речь разборчива, мат/сленг не смягчены, игра слышна в паузах, английская речь не перекрывает русскую
  - [ ] голос совпадает по полу; при неуверенности — `dubbing_gender_uncertain` в логе — логирование сработало на `Price of being kind`, слушательная проверка остаётся
  - [ ] замер на целевой машине 2 vCPU / 4 GB: ≤ 15 мин на клип, пик RAM ≤ +1 ГБ — локально рендер 31–100 с
- блокер: внешний — сеть для edge-tts и прослушивание заказчиком. Ключи и оплата больше не нужны (ADR D-064); живой Twitch и локальный провайдер проверены.

---

## История (append-only)

Формат: `дата · ID · агент · что сделано · что осталось · следующий шаг`

```
2026-11-25 · S0-01..S0-03 · agent(scaffold) · создана структура каталогов, документация (SPEC v1.1, ARCHITECTURE, DECISIONS, AGENTS), шаблоны .env/config, git-инициализация, репозиторий на GitHub · разработка не начата · следующий шаг: S1-01 (слой конфигурации)
2026-11-25 · S1-01 · Copilot App fdb2bb91-6c82-4e74-82a8-1b26d76c9776 · реализованы pydantic-settings для `.env`, Pydantic-схемы YAML-конфига и явная перезагрузка `ConfigManager.reload()`; добавлены unit-тесты обязательных переменных, дефолтов, валидации и reload · нет блокеров · следующий шаг: S1-02 (схема БД и машина статусов)
2026-11-25 · S0-04 · Copilot App fdb2bb91-6c82-4e74-82a8-1b26d76c9776 · закрыты служебные файлы репозитория: MIT LICENSE, .editorconfig и PR-шаблон с чеклистом журналов · нет блокеров · следующий шаг: оставаться на S1-01 до завершения синхронизации схемы
2026-11-25 · S1-01 · Copilot App fdb2bb91-6c82-4e74-82a8-1b26d76c9776 · схема конфига синхронизирована с SPEC v1.2: candidate_ttl_hours, retention_days, fps и параметры размера рендера, отдельная LlmNormalizeConfig; добавлены тесты дефолтов и валидации · нет блокеров · следующий шаг: S1-02 (схема БД и машина статусов)
2026-11-25 · публикация · Copilot App fdb2bb91-6c82-4e74-82a8-1b26d76c9776 · ветка и локальные коммиты готовы, тесты зелёные · push заблокирован GitHub 403 для учетной записи с недостаточными правами на репозиторий · следующий шаг: предоставить владельцу репозитория или аккаунту push-доступ, затем запушить ветку и открыть/смержить PR
2026-11-25 · S1-02 · Copilot App fdb2bb91-6c82-4e74-82a8-1b26d76c9776 · добавлены aiosqlite-схема clips/renders/events, идемпотентные миграции, поле sent_to_admin_at и индекс TTL, машина статусов и атомарный захват/освобождение задачи; unit-тесты матрицы статусов, миграции и claim выполнены · нет блокеров · следующий шаг: S1-03 (Docker-образ и compose)
2026-11-25 · S1-03 · Copilot App fdb2bb91-6c82-4e74-82a8-1b26d76c9776 · добавлены пакетирование src-layout, Dockerfile, Compose, entrypoint, .dockerignore, официальные шрифты Google Fonts и D-017; pip install -e ., compose config, 28 тестов и Ruff прошли · сборка/проверки контейнера заблокированы: Docker CLI 29.9.3 есть, но Linux Engine недоступен на named pipe `//./pipe/dockerDesktopLinuxEngine`; точные ffmpeg в образе, размер и время сборки неизвестны; локальное имя ветки осталось прежним, app-инструмент отказался повторно переименовывать ветку · следующий шаг: запустить Docker Engine, закончить проверки S1-03, затем S1-04
2026-11-25 · CR-001 · Copilot App fdb2bb91-6c82-4e74-82a8-1b26d76c9776 · применены правки SPEC v1.2, новые задачи S0-04/S1-08/S2-05/S3-09/S3-10, правки существующих задач, ADR D-012…D-016, структура ARCHITECTURE и служебные файлы LICENSE/.editorconfig/PR-template · нужно выполнить финальный чеклист и закоммитить handoff · следующий шаг: проверка секретов и diff перед двумя docs-коммитами
2026-11-25 · merge/CR-001 и merge/S1-02 · agent(merge/publish) · ветка worktree смержена в `main` (`4fe2611`, затем `86ae333`) и запушена; pytest 28 passed; в S1-05 добавлены критерии снятия протухших `worker_claim` и инкремента `attempt_count` · записи истории, добавленные при этих merge, были перезаписаны при разрешении конфликта следующего merge и восстановлены здесь · следующий шаг: S1-03
2026-11-26 · merge/S1-03 + проверка · agent(merge/verify) · ветка worktree смержена в `main` (`143f6b7`); Docker Engine 29.9.3 поднят, образ собран: ffmpeg 5.1.9-0+deb12u1, фильтр `ass` (libass) есть, `fc-list` видит Montserrat ExtraBold и Inter Black, импорты ок, пользователь `app`, `/models` на запись, `docker compose config` проходит, образ ~872 МБ · найден и исправлен баг: `fc-match "Montserrat ExtraBold"` уходил в DejaVu Sans, добавлен `docker/fonts/fonts.conf` с алиасами, после пересборки имена резолвятся в свои файлы · не проверено: реальное кеширование модели Whisper и рендер `.ass` (появятся в S3-03/S3-06) · следующий шаг: S1-04 (скелет бота)
2026-11-26 · S1-04 · Copilot CLI 8d1e9d5c-… · добавлены aiogram 3 точка входа и polling, middleware только для администратора, `/start` и `/status` с count по статусам SQLite, JSON-логирование и shutdown по SIGINT/SIGTERM с закрытием сессии БД/Bot; Compose запускает `python -m shorteditor.bot`, aiogram добавлен в pyproject, добавлены unit-тесты middleware и пустой БД · проверено: 31 pytest passed, Ruff без замечаний, import пакета без polling, Docker Compose config и запуск без обязательных env с exit 1 · реальное Telegram polling с токеном не проверено · следующий шаг: S1-05 (worker-loop и очередь из БД)
2026-11-26 · merge/S1-04 + проверка · agent(merge/verify) · ветка `task/S1-04-bot-skeleton` смержена в `main` (`c4514d3`); при ревью убраны неиспользуемое постоянное соединение к БД и повторная регистрация хендлеров на общем Router, заглушка `sleep infinity` убрана и из `docker/Dockerfile` (теперь образ и Compose стартуют одинаково) · проверено в пересобранном образе: aiogram 3.34.0 импортируется, пользователь `app`, `/app/data` и `/models` на запись, без env — понятная ошибка и exit 1, с недействительным токеном — `Telegram server says - Unauthorized` и exit 1, `/status` на пустой БД даёт нули, `docker compose config` проходит · history-строку S1-04 про «закрытие сессии БД» читать с поправкой: постоянного соединения больше нет, `initialize_database` закрывает своё подключение сам · не проверено: живое polling и graceful shutdown по SIGTERM с реальным токеном · следующий шаг: S1-05 (worker-loop и очередь из БД)
2026-11-26 · S1-05 · Copilot CLI · добавлены claim TTL и атомарный счётчик попыток в SQLite, универсальный worker с повтором ошибок/терминальным `failed`, структурным логированием, graceful stop и notifier; worker подключён к lifecycle бота только при наличии обработчиков · проверено: 39 pytest passed, Ruff и import `shorteditor.bot` без ошибок; настоящее Telegram polling и реальный `kill -9` не выполнялись, восстановление проверено через истёкший claim в SQLite · следующий шаг: S1-08 (планировщик фоновых задач)
2026-11-26 · merge/S1-05 + проверка · agent(merge/verify) · ветка `task/S1-05-worker-loop` смержена в `main` (`eebdcd1`); при ревью интервал опроса вынесен из кода в `queue.poll_interval_seconds` (по умолчанию 5), добавлена проверка, что обрабатываемый статус допускает переход в `failed`, а сбой итерации worker логируется и не убивает цикл; поправлен D-019 (после S1-04 отдельного соединения к БД уже нет) · проверено: 41 pytest passed, Ruff без замечаний, import без побочных эффектов; Docker-образ не пересобирался, зависимости не менялись · не проверено: живое polling, реальный `kill -9`, доставка уведомления в Telegram, а также доставка `config.yaml` в контейнер (в образе и Compose его нет — решить до подключения конвейера в S2) · следующий шаг: S1-08 (планировщик фоновых задач)
2026-11-26 · S1-08 · Copilot CLI · добавлен asyncio-планировщик с интервальными/ежедневными расписаниями, graceful stop, SQLite lease-lock с expiry и heartbeat; добавлена миграция v2, конфиг скана TTL и необязательная регистрация jobs в приложении · проверено: 51 pytest passed, Ruff чистый, `import shorteditor.bot` без побочных эффектов; два отдельных процесса на одном SQLite-файле и доставка Telegram не проверялись · следующий шаг: S1-06 (логирование и диск-гард)
2026-11-26 · merge/S1-08 + проверка · agent(merge/verify) · ветка `task/S1-08-scheduler` смержена в `main` (`5c0b682`); при ревью у disk_check появился собственный ключ `notifications.disk_check_minutes` вместо чужого периода TTL-скана, в зависимости добавлен `tzdata` (иначе `ZoneInfo(settings.tz)` падал бы на Windows без системной базы часовых поясов) · проверено: 52 pytest passed, Ruff без замечаний; образ пересобран, внутри контейнера работают `tzdata 2026.6` и `ZoneInfo("Europe/Moscow")`, `config.example.yaml` читается как `config.yaml`, все четыре job собираются, миграция даёт версии `[1, 2]` и таблицу `background_job_locks`, запуск без env — exit 1 · не проверено: конкурентная работа двух реальных процессов на одном SQLite, доставка уведомлений в Telegram, доставка `config.yaml` в контейнер (по-прежнему нет в образе/Compose) · следующий шаг: S1-06 (логирование и диск-гард)
2026-11-27 · S1-06 · agent (OpenCode) · логирование вынесено из `bot/logging.py` в `core/logging.py`: JSON-формат с `clip_id`/`stage`/`duration_ms`/`error`, stdout плюс `RotatingFileHandler` по `logging.dir`/`rotation_mb`/`backups`; добавлен `core/disk.py` (`DiskGuard`: порог `notifications.disk_free_alert_percent`, троттлинг `disk_alert_repeat_hours`, событие `disk_space_low`, алерт через notifier, сброс троттлинга при восстановлении); `disk_check` регистрируется приложением по умолчанию, `config.yaml` на старте необязателен (дефолты), уровень логов — `LOG_LEVEL`, иначе `logging.level` · проверено: 75 pytest passed, Ruff чистый, `import shorteditor.bot` без побочных эффектов · не проверено: реальная отправка алерта в Telegram, ротация под нагрузкой, троттлинг между рестартами (живёт в памяти) · следующий шаг: S1-07 (CI: линт и тесты)
2026-11-27 · merge/S1-06 + проверка · agent(merge/verify) · PR #1 (`task/S1-06-logging-disk-guard`) смержен в `main` (`38e715c`), альтернативная локальная реализация сохранена только в локальной ветке `backup/local-s1-06-alt` и в `main` не попала; при ревью `JsonFormatter` теперь сохраняет все дополнительные атрибуты записи (`job`, `reason`, `free_percent` и т. п., иначе структурные логи планировщика и диск-гарда теряли контекст), безопасно сериализует нестроковые значения и берёт `timestamp` из времени создания записи · проверено: 77 pytest passed, Ruff без замечаний, `import shorteditor.bot` без побочных эффектов, запуск без env — exit 1; образ пересобран, в контейнере пишется `logs/shorteditor.log` с extra-полями · не проверено: реальная отправка алерта в Telegram, ротация под нагрузкой, троттлинг между рестартами · следующий шаг: S1-07 (CI: линт и тесты)
2026-11-27 · S1-07 · agent (OpenCode) · добавлен `.github/workflows/ci.yml`: push в `main`, PR и ручной запуск, один job на `ubuntu-latest` с Python 3.11 и кэшем pip по `pyproject.toml`, `contents: read`, отмена устаревших прогонов, таймаут 10 минут; шаги — `.[test,dev]`, `ruff check .`, `pytest -q`; исправлена сводка TASKS (ранее занижала done на 2) · проверено: YAML парсится и содержит ожидаемые триггеры/шаги, 77 pytest passed и Ruff чистый локально, те же команды в `python:3.11-slim` — 77 passed; образ не пересобирался (код не менялся) · не проверено: прогон на GitHub runner, фактическое время и кэш pip, branch protection · следующий шаг: S2-01 (клиент Twitch Helix)
2026-11-27 · S1-07 verify · agent (OpenCode) · workflow запущен на GitHub: run `46062818232` зелёный за 23 s, все шаги прошли; по предупреждению о Node.js 20 экшены обновлены до `actions/checkout@v7` и `actions/setup-python@v7`, выполнен повторный прогон · не проверено: branch protection в настройках репозитория · следующий шаг: S2-01 (клиент Twitch Helix)
2026-11-28 · S2-01 · Copilot CLI · подготовлены самостоятельный Twitch Helix-клиент, конфиг HTTP-клиента и fake-session unit-тесты · команды оболочки завершаются OS error 5, поэтому проверки, ветка `task/S2-01-twitch-client` и коммиты не выполнены; acceptance не подтверждён · следующий шаг: восстановить запуск команд, создать ветку, выполнить проверки и закрыть S2-01; затем S2-02
2026-11-28 · merge/S2-01 + проверка · agent (OpenCode) · ветка `task/S2-01-twitch-client`: при ревью исправлены замечания Ruff (`Self` в `__aenter__`, встроенный `TimeoutError`, объединённый `if`, парсинг `Z` без замены, тип параметра теста) и падение теста 401 на отсутствующих заголовках у token-запроса; реализация проверена целиком · проверено: 91 pytest passed локально и в `python:3.11-slim`, Ruff без замечаний, импорт `shorteditor.parser.twitch` и `shorteditor.bot` без сети и побочных эффектов · не проверено: реальные запросы к Twitch с боевыми ключами, фактический rate limit и длительный 429 · следующий шаг: S2-02 (фильтры и дедупликация)
2026-11-28 · S2-02 · Copilot CLI · добавлены Helix-резолв категорий и логинов, чистые фильтры, проверка известных clip_id через репозиторий и тесты; обновлены границы ParserConfig · проверки pytest, Ruff и imports трижды не запустились (shell OS error 5), ветка и коммиты также не подтверждены · следующий шаг: восстановить shell, создать `task/S2-02-filters-dedup`, выполнить проверки, обновить handoff и сделать два коммита
2026-11-29 · verify/S2-02 · agent (OpenCode) · найдена причина OS error 5 у Copilot: опция `--deny-tool="shell(git push)"` на Windows ломает запуск `pwsh` (лечится отказом от deny-rule); при ревью исправлен регистр ключевых слов — casefold теперь применяется в `evaluate_clip`, а не только в `build_settings`; создана ветка `task/S2-02-filters-dedup` · проверено: 120 pytest passed локально и в `python:3.11-slim`, Ruff без замечаний, импорты `shorteditor.bot`, `shorteditor.parser.filters`, `shorteditor.parser.twitch` без сети · не проверено: реальные Helix `/games` и `/users` с боевыми ключами, поведение при опечатке в конфиге на живой установке · следующий шаг: S2-03 (карточка кандидата в TG)
2026-11-29 · S2-03 · Copilot CLI · добавлены карточка кандидата с HTML-экранированием и безопасной ссылкой, фото-кнопки модерации, обработка callback и SQLite-переходы, тесты; документация фиксирует решение и handoff · не проверено: все четыре требуемые команды и Git status/diff не запустились (каждый запуск PowerShell вернул OS error 5); задача заблокирована, поскольку ветка `task/S2-03-candidate-card` и оба требуемых коммита не созданы, acceptance не подтверждён · следующий шаг: восстановить PowerShell, проверить статус и diff, перенести изменения на `task/S2-03-candidate-card`, выполнить тесты/Ruff/import checks, обновить acceptance и завершить двумя коммитами
2026-11-29 · S2-04 · Copilot CLI · реализованы overlay-конфиг с атомарным обновлением, чистый парсер команд Telegram `/filters`, интеграция в хендлеры и приложение, unit-тесты и ADR D-027 · непроверено: обязательные pytest/Ruff/imports, Git status/diff, ветка `task/S2-04-filters-ui` и два коммита; каждая shell-команда после четырёх попыток завершилась `os error 5`, acceptance не подтверждён · следующий шаг: восстановить shell, проверить status/diff, создать/переключить ветку, выполнить проверки, завершить журналы и два коммита; затем S2-05
2026-11-29 · verify/S2-03 · agent (OpenCode) · найдена вторая причина OS error 5: `--usage-output-file` (как и `--deny-tool`) ломает запуск `pwsh`; Copilot теперь запускается с `--allow-all --no-ask-user --no-eager-powershell-resolution` без этих флагов; при ревью `apply_decision` ограничен статусом `sent_to_admin` (поздний клик по карточке не отменяет уже принятое решение), удалён ошибочный дубликат ADR D-021 · проверено: 127 pytest passed локально и в `python:3.11-slim`, Ruff без замечаний, импорты `shorteditor.bot` и `shorteditor.bot.cards` · не проверено: живая отправка фото и нажатия кнопок в Telegram, поведение устаревшего сообщения · следующий шаг: S2-04 (редактирование фильтров из TG)
2026-11-30 · verify/S2-04 · agent (OpenCode) · проверены overlay-конфиг и команда `/filters`: значения применяются в памяти через `ConfigManager.update_parser`, overlay пишется атомарно в `data/parser_overrides.yaml`, невалидный ввод не меняет файл · проверено: 164 pytest passed локально и в `python:3.11-slim`, Ruff без замечаний, импорты `shorteditor.bot` и `shorteditor.bot.filters` · не проверено: живая команда `/filters` в Telegram и сохранение overlay после рестарта контейнера · следующий шаг: S2-05 (TTL карточек модерации №1)
2026-11-30 · S2-05 · agent (OpenCode) · Copilot CLI недоступен: запуск завершается `Access denied by policy settings`; задача сделана вручную. Добавлены миграция v3 (`card_chat_id`, `card_message_id`, `card_caption`), `mark_sent_to_admin`, `expire_candidates`, модуль `bot/expiry.py` с редактированием карточек без кнопок и пометкой «Просрочено», job `candidate_ttl_scan` в планировщике, раздельный подсчёт `rejected` и `expired` в `/status`; тесты на миграцию, истечение, ошибки Telegram, поздний клик · проверено: 174 pytest passed локально и в `python:3.11-slim`, Ruff без замечаний, импорты `shorteditor.bot.app`, `shorteditor.bot.expiry`, `shorteditor.storage.repository` · не проверено: живое редактирование карточек в Telegram, поведение при превышении лимита длины caption, фактический интервал скана в контейнере · следующий шаг: S3-01 (скачивание клипа)
2026-11-30 · S3-01 · lead (DSH) · добавлены `pipeline/download.py` (`YtDlpFetcher` за интерфейсом `ClipFetcher`, `FfprobeProbe`, `run_command` с kill по таймауту, `DownloadStep`: `approved`/`downloading` → `downloading` → `transcribing`, рабочий каталог `data/downloads/<clip_id>/source.mp4`, полная очистка каталога при любой ошибке), `DownloadConfig` и секция `download` в шаблоне, `ClipRepository.get_clip`, зависимость `yt-dlp` и проводка шага в `BotApplication` (worker теперь стартует всегда, пользовательские хендлеры переопределяют встроенные) · проверено: 192 pytest passed (18 новых), Ruff без замечаний, импорты и разбор `config.example.yaml` · не проверено: реальная загрузка через yt-dlp/ffprobe (бинарники в тестах замоканы), пересборка Docker-образа (Docker в этой среде недоступен), прогон на Python 3.11 · следующий шаг: S3-02 (извлечение аудио)
2026-11-30 · verify/S3-01 · lead (DSH) · PR #3 (`task/S3-01-download`) открыт; CI на GitHub прошёл на Python 3.11 (`Ruff and pytest`, 25 s) — это закрывает пробел с локальным прогоном только на 3.12.10 · не проверено: реальные yt-dlp/ffprobe, пересборка Docker-образа (Docker в среде недоступен) · следующий шаг: merge PR #3, затем S3-02 (извлечение аудио)
2026-11-30 · verify/S3-01 (binaries) · lead (DSH) · реальные бинарники проверены вручную: публичный MP4 скачан через `YtDlpFetcher` (2,8 МБ, 5,76 с) и принят `FfprobeProbe`, битый файл отвергнут ffprobe; PR #3 смержен в `main` (`b1fb860`), ветка удалена · не проверено: живой клип именно с Twitch (проверена общая цепочка yt-dlp→ffprobe, не экстрактор Twitch), Docker-образ (Docker не установлен) · следующий шаг: S3-02 (извлечение аудио)
2026-11-30 · verify/S3-01 (docker) · lead (DSH) · установлены Docker Desktop 4.100.1 и WSL 3.0.5 (потребовалась перезагрузка), движок Linux 29.9.3 поднят; тесты прогнаны в `python:3.11-slim` из `git archive` — Ruff чистый, 192 passed; образ `shorteditor:dev` собран и проверен: `yt-dlp 2026.11.23`, `ffprobe 5.1.9`, фильтр `ass` (libass), `Montserrat ExtraBold`, импорт `shorteditor.pipeline.download`, запуск без env — exit 1 · не проверено: живой клип именно с Twitch, реальное Telegram polling · следующий шаг: S3-02 (извлечение аудио)
2026-11-30 · S3-02 · lead (DSH) · добавлен `pipeline/audio.py`: `FfmpegAudioExtractor` (ffmpeg `-vn -ac 1 -ar 16000 -c:a pcm_s16le`, таймаут из конфига, проверка RIFF/WAVE и параметров заголовка, удаление битого файла), `audio_path()` с детерминированным `data/audio/<clip_id>/audio.wav`, секция `audio` в конфиге и шаблоне; шаг пока библиотечный — в worker подключается вместе с ASR в S3-03, потому что статус `transcribing` общий для обоих шагов · проверено: 203 passed локально (ffmpeg 9.0.2), 202 passed + 1 skipped в `python:3.11-slim` (нет ffmpeg), все 203 в образе `shorteditor:dev`, Ruff чистый · не проверено: реальный клип Twitch, качество дорожки на живом клипе · следующий шаг: S3-03 (транскрипция)
2026-11-30 · S3-03 · agent (OpenCode) · добавлен `pipeline/transcribe.py`: `Word`/`SegmentQuality`/`Transcription`, протокол `TranscriptionProvider`, `FasterWhisperProvider` с ленивой загрузкой и кешем моделей, `Transcriber` с детерминированным fallback по §3.4 (мало слов, `avg_logprob`, `no_speech_prob`, доля речи), `glossary` без сдвига таймкодов, JSON-сериализация и `TranscribeStep` (`transcribing` → аудио при необходимости → ASR → `transcript_json` → `rendering`); шаг зарегистрирован в `BotApplication`; в конфиг добавлены `device`/`compute_type`, `faster-whisper` вынесен в extra `asr` и ставится в Dockerfile; `run_command` получил `stdin=DEVNULL` (лечит нестабильный `WinError 6` при spawn в этой среде) · проверено: 223 pytest passed локально (три прогона подряд), Ruff без замечаний, импорты и разбор `config.example.yaml`, прогон в `python:3.11-slim` (222 passed + 1 skipped) · не проверено: реальная модель faster-whisper на живом клипе (модели не скачивались), качество распознавания, сборка образа с `.[asr]` · следующий шаг: S3-04 (постобработка текста)
2026-11-30 · S3-04 · agent (OpenCode) · добавлен `pipeline/text.py`: `SubtitleLine` с таймкодами исходных слов, `normalize_word`, `remove_fillers` (включая многословные «как бы»), `collapse_repeats` (подряд идущие повторы/заикания), `split_into_lines` (жадно по словам, лимиты 25 символов / 6 слов, длинное слово остаётся отдельной строкой) и `postprocess`; филлеры вынесены в `subtitles.fillers` с дефолтным списком и шаблоном конфига; таймкоды не сдвигаются, эмодзи и дефисы не ломаются · проверено: 240 pytest passed локально, Ruff без замечаний, разбор `config.example.yaml`, 239 passed + 1 skipped в `python:3.11-slim` · не проверено: качество филлеров на живой русской речи · следующий шаг: S3-05 (генератор `.ass`)
2026-11-30 · S3-05 · agent (OpenCode) · добавлен `pipeline/subtitles.py`: `format_ass_time` (`h:mm:ss.cc`), `sanitize_text` (вырезает эмодзи/символы вне шрифта, схлопывает пробелы), `escape_text` (нейтрализует `{ } \`), `group_lines` (до `max_lines` строк в одном событии через `\N`), `build_ass` (Script Info + стили Default/Hook + Dialogue; karaoke `\k` по словам, режим `lines` без тегов, `\an5\pos(540,1152)` из `margin_v_percent`, uppercase, хук отдельным слоем) и `write_ass`; добавлен `subtitles.karaoke_highlight_color` (пусто = как primary) · проверено: 260 pytest passed локально, Ruff без замечаний, сгенерированный `.ass` прогнан через ffmpeg/libass · не проверено: визуальные метрики на реальном кадре, прогон в `python:3.11-slim` · следующий шаг: S3-06 (рендер одним проходом)
2026-11-30 · S3-06 · agent (OpenCode) · добавлен `pipeline/render.py`: `FfmpegRenderer` (ffprobe fps, один проход `filter_complex`: split → scale-cover + crop + gblur/boxblur → scale-contain → overlay → `ass=`, libx264/crf/AAC/faststart, cwd = каталог клипа, чтобы имя `.ass` не экранировать), `resolve_fps` (auto ≤ 60, даунсемпл 60→30 по `downsample_60fps_to_30`), `RenderStep` (`rendering`: transcript → `postprocess` → `build_ass` → рендер → сжатие crf+4 до 2 раз при превышении `max_size_mb` → `sent_for_review`), `run_command` получил `cwd`; шаг зарегистрирован в `BotApplication`; в `render` добавлены `directory`, `ffmpeg_binary`, `ffprobe_binary`, `timeout_seconds`, `downsample_60fps_to_30` · проверено: 288 pytest passed локально, включая реальный рендер 1-секундного синтетического клипа (1080×1920, 30 fps, ffmpeg 9.0.2), Ruff без замечаний · не проверено: живой Twitch-клип, качество картинки/субтитров на реальном кадре, время рендера 30–60 с клипа на 2 vCPU, прогон в `python:3.11-slim` · следующий шаг: S3-07 (модерация №2 и переделка)
2026-12-01 · S3-07 · agent (WorkBuddy) · модерация №2: `bot/cards.py` (`ReviewAction`, клавиатура «Опубликовать/На переделку/Отказ» + панель переделки, `parse_review_callback`, подпись с версией и размером), `bot/notifications.py` (`TelegramReviewNotifier.send_for_review`: видео, документ при >50 МБ), `bot/review.py` (решения `publish_clip`/`reject_clip`/`request_revision`, переключение karaoke, установка/снятие хука, проверка правки текста по числу слов), `bot/handlers.py` (callback-роутер `review:*` и FSM `ReviewStates` для ввода текста/хука), `pipeline/cleanup.py` (`ClipCleaner` с защитой от выхода за пределы каталога), `pipeline/render.py` (версии `data/rendered/<clip_id>/v<N>/`, применение `RenderOptions`, переиспользование неотправленного рендера, вызов `ReviewNotifier`), `pipeline/text.py` (`override_lines`, `validate_text_override`), `storage/repository.py` (`RenderOptions`/`RenderRecord`, `save/load/clear_render_options`, `begin_render`/`complete_render`/`mark_render_delivered`/`latest_render`/`list_renders`, `finish_review`, атомарный `request_revision`), миграция v4 (`render_options`) · ADR D-035…D-037 · проверено: 331 pytest passed локально (два полных прогона подряд, +43 новых теста), Ruff без замечаний, `compileall` на Python 3.12, импорт `shorteditor.bot.app` · не проверено: живой Telegram (отправка видео, кнопки, FSM-ввод), реальный рендер второй версии на клипе, прогон в `python:3.11-slim` и Docker (демон не запущен), загрузка в R2 (S4-01) · следующий шаг: S3-08 (обработка ошибок конвейера)
2026-12-01 · verify/S3-07 · agent (WorkBuddy) · PR [#5](https://github.com/fedorshibeko8-bot/shortEditor/pull/5) открыт, CI на GitHub (`Ruff and pytest`, Python 3.11) зелёный за 28 s — закрывает пробел с локальным прогоном только на 3.15 · не проверено: живой Telegram, реальный рендер второй версии, Docker-образ (демон не запущен) · следующий шаг: merge PR #5, затем S3-08
2026-12-01 · demo (S3-07 ветка) · agent (WorkBuddy) · добавлен локальный демо-прогон без Telegram/Twitch/R2 (ADR D-038): пакет `src/shorteditor/demo/` (`ScriptedProvider` на протоколе `TranscriptionProvider`, `ConsoleReviewer` на протоколе `ReviewNotifier`, `stage_clip` вместо `yt-dlp`, `make_sample_clip` через ffmpeg, `runner.run_demo` с интерактивной модерацией) и CLI `scripts/demo_run.py` (`--input/--text/--mode/--hook/--decision`); найден и исправлен реальный дефект S3-06 (ADR D-039): ffmpeg запускается с `cwd` каталога версии и получал относительный путь к исходнику — теперь пути абсолютные, регрессия закреплена тестом · проверено: сквозной прогон на этой машине (клип → аудио → скриптовый ASR → реальный ffmpeg-рендер 1080×1920 → модерация №2 → published), переделка karaoke off + хук → `v2` → published, кадры проверены визуально, 347 pytest passed, Ruff без замечаний · не проверено: живой Telegram и aiogram-хендлеры, реальный ASR, Docker · следующий шаг: заменить заглушки реальными ключами, затем S3-08
2026-12-01 · ASR (S3-03 доработка, ветка S3-07) · agent (WorkBuddy) · реальный faster-whisper подключён к демо-прогону: флаг `--asr real` в `scripts/demo_run.py` и `DemoOptions.asr`, `_build_transcriber` в `demo/runner.py`; обойдена несовместимость faster-whisper 1.1–1.2 с PyAV 19 (ADR D-040): `load_wav_samples()` декодирует 16 кГц mono WAV через stdlib `wave` в `numpy.float32`, whisper получает сэмплы вместо пути, протокол `TranscriptionProvider` не изменился; `requests` и `numpy` добавлены в extra `asr` (faster-whisper импортирует `requests`, но не объявляет его, а `huggingface_hub>=1` больше не тянет его транзитивно), `numpy` — ещё и в `test`; размер субтитров уменьшен на ~30 % по просьбе заказчика (`subtitles.font_size` 68 → 48, `hook.font_size` 56 → 40) · проверено: живой клип Twitch `t2x2` (GTA V, 2560×1440 HEVC 60 fps, 26.4 с) — 58 слов за ~20 с, текст совпадает с речью, рендер 1080×1920 60 fps 18.96 МБ, цикл до `published`, кадр проверен визуально (2 строки, karaoke `\k` по реальным таймкодам), 349 pytest passed, Ruff без замечаний · не проверено: время ASR и рендера на 2 vCPU сервера, качество на шумной/быстрой речи, живой Telegram · следующий шаг: заменить заглушки реальными ключами (Telegram/Twitch/R2), затем S3-08
2026-12-02 · субтитры под видео (доработка S3-06, ADR D-041) · agent (WorkBuddy) · по просьбе заказчика субтитры перенесены с картинки на размытую полосу под исходником: `VideoRenderer.probe_fps` → `probe` с `SourceInfo(fps, width, height)` (ffprobe `-of json`, `parse_probe_output`), `contained_bounds()` и `subtitle_center_y()` в `pipeline/render.py`, `build_ass(center_y=...)`, новые ключи `subtitles.placement` (`below_video`/`percent`), `gap_px`, `bottom_margin_px` · проверено: покадровый рендер 16:9-клипа (видео y 656–1264, блок субтитров по центру y 1362, верх на 1304 — вплотную под кадром), кадр просмотрен визуально и одобрен заказчиком — текст не заходит на картинку; тесты на геометрию, откат для вертикальных исходников и разбор ffprobe · не проверено: вертикальные и 4:5 исходники реальным рендером (только unit), живой Telegram · следующий шаг: заменить заглушки реальными ключами, затем S3-08
```
2026-12-02 · шрифт субтитров (доработка S3-06, ADR D-042) · agent (WorkBuddy) · по просьбе заказчика («сделай как на фото») гарнитура субтитров заменена с Montserrat ExtraBold на **Roboto Medium**, обводка уменьшена с 5 до 1 px; выяснилось, что Montserrat/Inter на машине не установлены и libass молча подставлял системный шрифт, поэтому конфиг не совпадал с кадром · шрифт добавлен в репозиторий (`assets/fonts/Roboto-Medium.ttf`, Apache 2.0 + LICENSE.txt), новый ключ `subtitles.fonts_dir`, `FfmpegRenderer(fonts_dir=…)`, `fonts_dir_argument()` считает путь относительно каталога версии, `build_filter_graph()` собирает `ass=…:fontsdir=…`, `docker/Dockerfile` копирует `assets/` · проверено: `twitch_clip-10` → 1080×1920, 60 fps, 26.4 с, 19.4 МБ, `published`, кадр на 8-й секунде просмотрен (medium-начертание, тонкий кант, текст под видео); 359 тестов и Ruff зелёные · не проверено: пересборка Docker-образа (демон не запущен), вёрстка на других гарнитурах · следующий шаг: заменить заглушки реальными ключами (Telegram/Twitch/R2), затем S3-08
2026-12-02 · окно поиска клипов (уточнение U-10) · agent (WorkBuddy) · по просьбе заказчика окно поиска расширено с 24 ч до недели: `parser.lookback_hours` 24 → 168 в `core/config.py` и `config.example.yaml`, SPEC §3.1 обновлён, ожидание в `test_config.py` добавлено · заодно зафиксирован разрыв: фильтры, клиент Helix, карточка кандидата и TTL готовы, но в планировщике зарегистрированы только `disk_check` и `candidate_ttl_scan`, поэтому живой бот в Twitch не ходит — заведена задача S2-06 (поллер + `parser.languages`) · проверено: `test_config.py` и `test_filters.py` зелёные, Ruff чистый · следующий шаг: S2-06, затем реальные ключи
2026-12-02 · ссылка на клип в карточке (доработка S2-03) · agent (WorkBuddy) · по просьбе заказчика админ получает прямую ссылку на клип: в `format_card()` вместо скрытого анкора «Ссылка на клип» печатается сам URL (виден и копируется, остаётся кликабельным), в `build_keyboard()` добавлен ряд с URL-кнопкой «🎬 Открыть на Twitch», `send_candidate()` передаёт `clip_url` · ссылка по-прежнему проходит через `_safe_clip_url()`: только http/https, небезопасные схемы не попадают ни в текст, ни в кнопку · проверено: 25 тестов карточек и полный прогон зелёные, Ruff чистый · не проверено: вёрстка в живом Telegram (карточки шлёт ещё не подключённый поллер, S2-06) · следующий шаг: S2-06
2026-12-02 · S2-07 (фильтр сексуального контента) · agent (WorkBuddy) · заказчик: нагота и «стрипуха» запрещены, остальное 18+ (преступления, жестокость) разрешено, кнопка бана канала не нужна · добавлены `parser.title_blocklist` (стоп-лист подстрок, причина `blocked_keyword`, правится из TG), `parser.sexual_filter` (`block_threshold` 0.6 / `review_threshold` 0.3), модуль `parser/nsfw.py` с `OnnxSexualChecker` (224×224, ImageNet-нормализация, 2 или 5 классов, сумма hentai/porn/sexy), `select_candidates(sexual_filter=…)` с `FilterResult.flagged`, `CandidateCard.warning` для пометки в карточке, extra `[nsfw]` · отказ модели не блокирует клип (`None` = проверка не выполнялась) · проверено: 384 теста и Ruff зелёные, отдельно 15 тестов `test_nsfw.py` · не проверено: реальная модель `models/nsfw.onnx` (в репозиторий не входит), подключение к поллингу (S2-06) · следующий шаг: S2-06
2026-12-03 · S2-08 (язык речи + очистка журнала) · agent (WorkBuddy) · по просьбе заказчика добавлены: очистка `clips`/`events` старше `parser.journal_retention_days: 7` задачей `journal_cleanup` и предварительная проверка языка речи — `yt-dlp -g`, 10 с из середины через ffmpeg, `faster-whisper tiny.detect_language()`, отказ до отправки карточки админам. Исправлены два найденных при валидации дефекта: иной формат временных меток в SQL очистки и неверная сигнатура `detect_language()` (возвращает 3 значения) / отсутствие `ffmpeg_binary` в `DownloadConfig`. · проверено: 410 pytest, Ruff чистый, модель `tiny` загружена в кэш Hugging Face · не проверено: живой клип с реальной речью (бот остановлен) · следующий шаг: запустить бота и посмотреть первые карточки с новым фильтром
2026-12-03 · hotfix S2-08 (ошибка `cannot run yt-dlp`) · agent (WorkBuddy) · бот был запущен как `.venv312/Scripts/python.exe -m shorteditor.bot`, поэтому каталог `Scripts` не попал в `PATH`: `asyncio.create_subprocess_exec("yt-dlp", …)` падал с WinError 2, а исключение из `_media_url()` не перехватывалось и роняло весь `parser_poll`. `run_command()` теперь резолвит бинарь через `shutil.which()` и каталог интерпретатора; `AudioLanguageDetector.detect()` и `ClipPoller.__call__()` перехватывают ошибки языковой проверки и продолжают тик. · проверено: `yt-dlp --version` через `run_command()` из venv без активации, 413 pytest и Ruff зелёные, бот перезапущен (`bot_started`, polling активен) · не проверено: живой клип с речью · следующий шаг: дождаться карточек от очередного тика парсера
2026-12-03 · S2-08 (причина пустых карточек) · agent (WorkBuddy) · разбор тика `parser_poll` показал `found=16, accepted=0`: 15 клипов отсекались эвристикой «кириллица в заголовке» хотя речь может быть русской, ещё 4 старых и 1 по стоп-слову. Эвристика понижена до fallback при `language_detection.enabled: false`; основным фильтром стала проверка речи. В лог `parser_poll_succeeded` добавлены `rejection_reasons`. Повторный диагностический прогон: 11 клипов уже в БД (`duplicate`), 4 `too_old`, 1 `blocked_keyword` — новых клипов в категории сейчас нет. · проверено: 414 pytest и Ruff зелёные, бот перезапущен с исправлением · не проверено: живой клип с русской речью · следующий шаг: дождаться появления новых клипов в GTA VI или расширить категории
2026-12-04 · S2-09 (карточки не доходили до админов) · agent (WorkBuddy) · разбор клипа `AbstruseAggressiveTofuTBTacoRight-5wuIPuxm6tOUqzNp`: он был предложен 2026-12-03 в 11:56 МСК и лежит в БД как `sent_to_admin`, но `getChat` для `1389758957` и `1825876129` возвращает `chat not found` — эти админы ни разу не нажали Start, поэтому карточки уходили только одному (`7846135495`). Второй дефект: `existing_clip_ids()` считал `new` дубликатом, поэтому клип, чья карточка не дошла никому, больше никогда не предлагался (в БД застрял `Monsieur Handcock 💀`). Добавлены `bot/admin_health.py` (`find_unreachable_admins`, вызов при старте), лог `candidate_card_delivery_failed` по каждому чату и параметр `existing_clip_ids(..., skip_new=True)` в `select_candidates`. Исправлена пара `chat_id`/`message_id` в `mark_sent_to_admin`: раньше писался `ids[0]` даже если карточку получил другой админ, из-за чего TTL-истечение правила несуществующее сообщение. · проверено: 419 pytest и Ruff зелёные, при старте бот пишет `admin_chat_unreachable` для двух ID · не проверено: доставка после того, как второй и третий админы нажмут Start · следующий шаг: админам `1389758957` и `1825876129` открыть бота и нажать Start
2026-12-04 · S3-08 (субтитры теряли начало ролика) · agent (WorkBuddy) · на клипе «Марио 200» субтитры начинались с 9.84 с при живой речи с 0-й секунды. Причина двойная: `medium` с `condition_on_previous_text=True` иногда пропускает первый сегмент, а гейт качества выбрасывал корректный полный транскрипт `large-v3` из-за `no_speech_prob=0.83` (на громком игровом фоне whisper помечает речь как тишину). Исправлено: провайдер декодирует с `condition_on_previous_text=False`; добавлены `leading_energy_db()`/`starts_late()` (потеря начала при живом звуке — повод для второго прохода, но не повод терять клип) и `covers_audio()` (претензия `high_no_speech_prob` игнорируется, если слова покрывают ролик от начала до конца). Побочно: `TelegramReviewNotifier` и `TelegramNotifier` больше не падают на недоступном админе и пропускают известных недоступных — иначе переход в `sent_for_review` откладывался на 45 с и кнопка «Опубликовать» на уже доставленной карточке отвечала отказом. · проверено: 429 pytest и Ruff зелёные, клип пересобран — 63 слова с 0.00 с, субтитры с 0:00.00, доставлен на модерацию №2 · не проверено: нажатие «Опубликовать» после пересборки · следующий шаг: опубликовать пересобранный ролик
2026-12-04 · S2-10 (админ нажал Start после запуска) · agent (WorkBuddy) · `fringehat` (1825876129) стал доступен, но бот держал его в `skip_ids` с момента старта и продолжал пропускать. Добавлен `AdminReachability` с обновлением на месте, задача `admin_health` каждые 10 минут, логи переходов `admin_chat_reachable`/`admin_chat_lost`; `ClipPoller` тоже пропускает недоступных админов, чтобы не плодить предупреждения на каждой карточке. · проверено: 432 pytest и Ruff зелёные, при старте в логе остался один недоступный админ (1389758957) · не проверено: доставка карточки `fringehat` вживую · следующий шаг: дождаться следующего тика парсера
2026-12-04 · S2-11 (воронка кандидатов) · agent (OpenCode) · по разбору живых логов: `accepted: 0` складывался из настоящих en/es-отказов, пограничных `too_old` и ложного `blocked_keyword`, но два бага делали воронку хуже. (1) Language-отказы не сохранялись, поэтому одни и те же клипы (`en:0.60, en:0.44, es:0.62, en:0.99, en:0.94`) заново скачивались и распознавались каждые 15 минут — теперь `_remember_rejections()` пишет их в `clips` как `rejected` с причиной `language_audio:<lang>:<prob>`, и следующий тик видит дубликат. (2) Два клипа с id 52–54 символа застряли в `new`: `callback_data` 65–67 байт Telegram отвергал (`BUTTON_DATA_INVALID`), а `INSERT OR IGNORE` возвращал `False`, из-за чего поллер не вызывал `_send`. `build_keyboard()` теперь при переполнении переходит на `a:<id>`/`r:<id>` (или отдаёт карточку без кнопок), `parse_callback()` понимает оба формата, роутер ловит `clip:`/`a:`/`r:`; клип в `new` доотправляется. Заодно `sent` в логе больше не всегда 0, добавлен `skipped`. · проверено: 444 pytest, Ruff без замечаний; после рестарта тик 10:01 UTC дал `accepted: 1, sent: 1, failed: 0`, застрявший клип `FantasticTriangularBeaverStrawBeary-vGcBiUD5vgDQg0bb` (52 символа, ранее `BUTTON_DATA_INVALID`) перешёл из `new` в `sent_to_admin` — компактный callback и доотправка из `new` работают вживую · не проверено: политика низкой уверенности языка (`ru:0.49` при пороге 0.5 всё ещё отказ) и границы слов в `title_blocklist` · следующий шаг: S3-09 либо отдельные задачи на языковую политику и блоклист
2026-12-04 · S3-11 (перехват карточки одним админом) · agent (OpenCode) · карточка больше не даёт approve/reject всем сразу: первый нажавший «✋ Взять инициативу» атомарно становится владельцем (`BEGIN IMMEDIATE`, частичный уникальный индекс `idx_clips_active_owner`, повторный перехват другим админом → `ALREADY_TAKEN`, занятый админ → `BUSY`). Владелец получает approve/reject, остальные — подпись «👤 Взял: <имя>» и пустую клавиатуру; все доставленные копии хранятся в `clip_cards` (миграция v6) и обновляются вместе. Через `parser.claim_timeout_minutes` (10) бездействие возвращает клип в очередь, `claim_expiry_scan` каждую минуту снимает просрочку и уведомляет админов. Занятым админам новые карточки не отправляются (`busy_admin_ids`), при полной занятости кандидат остаётся в `new` и повторяется следующим тиком. Модерация №2 уходит только владельцу; publish/reject/revision проверяют `owner_id`, старые карточки без владельца первый нажавший забирает себе. · проверено: `pytest` (полный прогон, включая `tests/unit/test_claims.py`) и Ruff зелёные; логика перехвата, занятости, тайм-аута, чужого нажатия и обновления копий покрыта unit-тестами · не проверено: живой Telegram-клик по новой карточке и фактический рестарт бота на новом коде · следующий шаг: перезапустить бота, нажать «Взять инициативу» на следующей карточке и проверить перехват/тайм-аут вживую
2026-12-04 · S3-09 (контроль размера видео) · agent (WorkBuddy) · задача была сделана на 70–80 %: `_fit_size()` ужимал до 45 МБ двумя проходами `crf +4`, а `TelegramReviewNotifier` отправлял файл документом. Хвосты: (1) пороги разъехались — нотификатор проверял 50 МБ, поэтому файл 46–50 МБ уходил видео вопреки ТЗ; (2) итоговый `crf` и размер оставались только в логах, `meta.json` не писался нигде, хотя шаблон `publish.meta_template` в конфиге уже был; (3) не было теста на «после двух усадок всё ещё больше лимита». Сделано: `_fit_size()` возвращает `FitOutcome` (путь, финальный `crf`, число усадок, размер, `oversized`), рядом с видео пишется `meta.json` (`schema_version: 1`, блок `render` из §3.8 + `size_limit_mb`/`crf_requested`/`crf_step`/`shrink_attempts`/`oversized`), в лог добавлено `render_meta_written`; нотификатор берёт порог из `render.max_size_mb` и клампит его лимитом Bot API `min(…, 50)`; `app.py` передаёт `config.render.max_size_mb`. Тесты: `test_step_shrinks_oversized_render_until_it_fits` и `test_step_gives_up_after_max_shrink_attempts` теперь проверяют `meta.json`, добавлены `test_oversized_render_goes_as_document_and_keeps_status` (2 усадки → документ + «⚠️ Файл больше 1 МБ» + статус `sent_for_review` + `oversized: true`), `test_review_notifier_sends_oversized_file_as_document`, `test_review_notifier_keeps_video_under_limit`, `test_review_notifier_never_exceeds_bot_api_video_limit`. · проверено: 457 тестов зелёные, Ruff без замечаний · не проверено: живой рендер файла 45–50 МБ на реальном ffmpeg и клик по документу в Telegram · следующий шаг: перезапустить бота на новом коде и посмотреть `meta.json` у следующего рендера
2026-12-04 · S3-09 (merge) · agent (OpenCode) · PR [#8](https://github.com/fedorshibeko8-bot/shortEditor/pull/8) смержен в `main` (`d6ca416`), CI `Ruff and pytest` зелёный (27 с). Бот перезапущен на новом коде: остановлены PID 10116 и дубль 6184, запущен один процесс PID 17284 из `.venv312`, `bot_started` в 11:08 UTC. Дублирующая локальная ветка `task/S3-09-video-size` удалена — работа уже была в `task/S3-09-render-size`. · проверено: 457 pytest и Ruff зелёные, PR смержен, polling активен · не проверено: `meta.json` и усадка 45–50 МБ на живом клипе · следующий шаг: S3-10 (валидация готового рендера)
2026-12-05 · U-12 + S6-01…S6-07 (ТЗ локализации EN→RU) · agent (OpenCode) · по ответам заказчика оформлено ТЗ-дополнение `docs/SPEC-DUBBING.md`: `ru` и `en` в одном 7-дневном окне и одном шаблоне GTA VI; для `en` — русские построчные субтитры без караоке, русская озвучка, голос по полу стримера, оригинальная дорожка приглушается (ducking −16 дБ), мат/сленг сохраняются. Добавлен §13 с расчётом ресурсов и цены: Yandex SpeechKit ~70–250 ₽/мес, edge-tts бесплатно, Silero MIT офлайн +1.2–1.7 ГБ диска и до 1.5 ГБ RAM, ElevenLabs $6–22/мес. Зафиксированы U-12 в `docs/SPEC.md` и ADR D-058; заведены S6-01…S6-07 (все `todo`). · проверено: документы согласованы между собой, код не менялся · не проверено: ни один провайдер TTS вживую, стоимости взяты из официальных прайсов на 05.12.2026 · следующий шаг: S3-10/S3-08, затем S6-01 (языковая маршрутизация) силами следующего агента
2026-12-05 · ревью ТЗ дубляжа + D-059 · agent (WorkBuddy) · прочитано ТЗ-дополнение целиком и сверено с кодом; найдено 8 расхождений (язык клипа из `web.py:199` = `languages[0]`, жёсткий `transcribe.language: "ru"`, нет `REVISION → DUBBING`, караоке задаётся глобально, `meta.json` v1, дубляж нельзя подать «вместо 0:a», два источника правды `parser.languages`/`dubbing.source_languages`, PK `dubs`). Спорные места решены заказчиком: sidechain вместо постоянных −16 дБ; порог языка 0.35 + подтверждение по полному Whisper; спайк произношения на 5 фразах до S6-03; правка текста EN разрешена при инварианте «субтитры = озвучка». Внесено в `docs/SPEC-DUBBING.md` (§0.1, §4, §6.4, §6.6, §7.1, §7.3, §7.4, §7.5, §7.6, §9.2, §11), `docs/SPEC.md` (U-12), `docs/DECISIONS.md` (D-059) и приёмку S6-01/S6-03/S6-04/S6-05/S6-06. · проверено: документы согласованы между собой, код не менялся · не проверено: sidechain на реальном клипе, поведение Yandex/edge на мате · следующий шаг: S3-10/S3-08, затем S6-01 с учётом новых пунктов
2026-12-05 · S3-08 (ошибки конвейера) · agent (WorkBuddy) · ретраи и уведомление уже были в `Worker`, не хватало доказательства. Добавлен `tests/integration/test_pipeline_failures.py`: падение `DownloadStep` (yt-dlp недоступен) и падение `RenderStep` (ffmpeg вернул код 1) на реальном `Worker` с `max_attempts=3`. В обоих сценариях клип → `failed`, ровно одно уведомление с текстом ошибки, рабочий каталог очищен, второй клип в очереди доходит до `transcribing` / `sent_for_review`. Найдено: после падения скачивания клип остаётся в `downloading`, поэтому воркер обязан обрабатывать оба статуса — зафиксировано в тесте. · проверено: 483 теста зелёные, Ruff без замечаний · не проверено: живой отказ yt-dlp/ffmpeg на реальном клипе · следующий шаг: S3-10 (валидация рендера)
2026-12-05 · S3-10 (валидация рендера) · agent (WorkBuddy) · добавлен `pipeline/validation.py`: `RenderValidator` проверяет 1080×1920, `h264`/`aac`, наличие аудиодорожки, длительность и SSIM «исходник не покроплен». Кадр — на 25 % длительности, сравнивается верхняя половина вписанного прямоугольника, субтитры ниже и не мешают. Эталон длительности — файл исходника, а не `clips.duration_sec` (Twitch отдаёт целые секунды). Провал удаляет файл, помечает версию `renders.status = failed` и оставляет клип в `rendering` для ретрая; после `max_attempts` — `failed` + уведомление. Если SSIM не измерился, клип не теряется (`render_ssim_unavailable`). Отчёт идёт в `meta.json` (`validation`) и в `renders.video_codec`/`audio_codec`. Новый статус `VALIDATING` не вводился: проверка обязана быть до отправки админу и нечего возобновлять отдельно. · проверено: 483 теста, Ruff чистый, живой SSIM 0.98–0.99 на двух готовых рендерах, 0.66 при подмене на размытый фон; integration-тест на реальном ffmpeg (contain проходит, crop падает, 720×1280 падает) · не проверено: боевой клип с кропом/потерей аудио · следующий шаг: S4-01 (публикация) и S6-01
2026-12-05 · fix (SQLite journal) · agent (WorkBuddy) · локальные прогоны падали ~1 из 6 с `attempt to write a readonly database` на `BEGIN IMMEDIATE` — воспроизводилось на нетронутых тестах в изоляции. Причина: WAL на Windows, гонка за `-shm` при одновременном открытии двух соединений; повтор на том же соединении не помогает, оно уже read-only. Замер: WAL 1/30, DELETE 0/100. База переключена на `journal_mode = DELETE` (применяется при каждом старте, старые WAL-базы конвертируются), `BEGIN IMMEDIATE` обёрнут в `begin_immediate()` с тремя попытками на `SQLITE_READONLY`/`SQLITE_BUSY`. Добавлен тест на режим журнала. · проверено: 484 теста, 8 прогонов подряд без падений, Ruff чистый · не проверено: поведение на сетевом диске · следующий шаг: S4-01 и S6-01
2026-12-05 · U-13 (R2 вычищен из ТЗ) · agent (WorkBuddy) · заказчик напомнил, что публикации в R2 нет — мастер уходит документом в приватный Telegram-канал (D-045, S4-01 закрыт ещё 2026-12-03). В `docs/SPEC.md` R2 заменён на канал в §1.1/§1.2/§1.3/§2.1/§2.2/§3.7/§3.10/§4/§6, §3.8 переписан под фактическое поведение: `sendDocument` + `disable_content_type_detection`, поля `storage_*` в БД, ошибка → `PUBLISH_FAILED` и `sent_for_review`, идемпотентности нет; `meta.json` объявлен локальным sidecar с `render`-блоком, полная схема v1.0 (`channel`/`category`/`clip`/`published_at`) в v1 не заполняется. Добавлено уточнение U-13. В `docs/ARCHITECTURE.md` — схема, модули и контракт `publish(clip_id) -> Publication`. В `docs/DECISIONS.md` D-009 помечен заменённым D-045, из D-010 убран R2. В `PublishConfig` удалены мёртвые R2-поля `key_template`/`meta_template`/`retention_days` (нигде не читались, но вводили в заблуждение) и обновлён `config.example.yaml`. · проверено: 484 теста, Ruff чистый, `grep -i r2` по `src/` пуст · не проверено: живая публикация в канал в этой сессии (код S4-01 не менялся) · следующий шаг: S6-01 (языковая маршрутизация) либо S4-02/S4-03
2026-12-05 · S4-02 (очистка TEMP) · agent (WorkBuddy) · оказалось, что `ClipCleaner` и диск-гард уже работают, но после успешной публикации каталог клипа не удалялся, а флаги `cleanup_temp_after_publish/reject` не читались. `publish_clip` получил `cleaner`, вызываемый только после загрузки мастера в канал; флаги проброшены из конфига через `create_handlers`. При `PUBLISH_FAILED` локальная копия остаётся — это единственный экземпляр файла. Диск-гард (`<10 %`, интервал повтора, чёткое сравнение) уже был покрыт 10 тестами. · проверено: 3 новых теста (`tests/unit/test_review.py`), все 488 тестов зелёные, Ruff чистый · не проверено: ветка флагов в `create_handlers` (нет aiogram-харнесса) и живая очистка на боевом клипе · следующий шаг: S4-03
2026-12-05 · S4-03 (сводка и уведомления) · agent (WorkBuddy) · нашёл реальный простой: в расписании был `daily_digest`, но колбэка не было — сводка не отправлялась ни разу. Добавлен `bot/digest.py` и `repository.digest_counts(hours=24)`: найдено — по `created_record_at`, одобрено — по событиям `status_transition → approved`, опубликовано — по `published_at`, просрочено — отдельно по `rejection_reason='expired'`; сводка зарегистрирована в `jobs`. В подпись карточки после «Опубликовать» добавлена `t.me/c/...` — для этого `ClipRecord` получил `storage_url`. Заодно поправлен комментарий `begin_immediate`: журнал теперь DELETE, а не WAL. · проверено: 4 новых теста (`tests/unit/test_digest.py`), 491 тест зелёный, Ruff чистый · не проверено: живая отправка сводки в 21:00 и ссылки в реальном канале · следующий шаг: S4-04 (E2E и замер), затем S6-01
2026-12-05 · S4-04 (E2E и замер) · agent (WorkBuddy) · добавлен `tests/integration/test_e2e_closed_loop.py`: настоящий ffmpeg-рендер 1080×1920 + `RenderValidator` + `TelegramChannelPublisher`, замокан только `Bot.send_document` — он копирует байты в локальный «канал» и возвращает message_id/file_id. Проверено, что байты совпадают с отвалидированным рендером, `storage_*`/`published_at` записаны, TEMP удалён, БД и соседние файлы целы. Второй тест имитирует смерть процесса на первой попытке рендера: первый `Worker` останавливается, второй подхватывает клип и доводит до `sent_for_review`. Замер: 30-секундный клип — 11.3 с от генерации исходника до published (3-секундный — 6.2 с), машина 16 logical CPU / 23.7 GB; 3–5 видео/день на 2 vCPU / 4 GB **не измерялось**. устаревшее демо-сообщение «R2 появится в S4-01» заменено. · проверено: 2 integration-теста, 493 теста зелёные, Ruff чистый, два офлайн-прогона · не проверено: живой Telegram и целевой VPS · следующий шаг: S6-01
2026-12-05 · S6-01 (языковая маршрутизация) · agent (WorkBuddy) · язык клипа теперь подтверждается по аудио до модерации (порог 0.35) и пишется в `clips.language` (схема v7); `web.py` больше не подставляет `languages[0]`, а мета-метка Twitch не отклоняет клип при включённой аудиодетекции. `Transcriber` принимает язык клипа, полный Whisper перепроверяет его и при расхождении переводит клип в `FAILED` до дубляжа. Добавлен статус `DUBBING` (`transcribing → dubbing → rendering`, `revision → dubbing`), конфиг `dubbing.*` с валидацией, ключи TTS — только в `.env.example`. В логе тика — `languages: {ru,en,other}`. Боевой `config.yaml` оставлен ru-only до готовности перевода/TTS. Таблица `dubs` перенесена на миграцию v8, чтобы не конфликтовать с v7. · проверено: 8 новых тестов, 502 теста зелёные, Ruff чистый · не проверено: живой Whisper-подтверждающий прогон на EN-клипе и реальный TTS · следующий шаг: S6-02 (переводчик)
