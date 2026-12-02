# HANDOFF — текущее состояние проекта

**Обновлено:** 2026-12-01
**Обновил:** agent (WorkBuddy)
**Ветка:** `task/S3-07-review` (от `main`); PR [#5](https://github.com/fedorshibeko8-bot/shortEditor/pull/5) открыт, CI зелёный

## 1. Что это за проект

Telegram-бот ищет Twitch-клипы ≤ 60 сек, передаёт их админу на одобрение, монтирует вертикальное видео 1080×1920 с русскими субтитрами и загружает мастер в Cloudflare R2.
Полное ТЗ: `docs/SPEC.md` v1.2. Целевой объём — 3–5 видео/день на 2 vCPU / 4 GB.

## 2. Статус

| Задача/компонент | Состояние |
|---|---|
| CR-001, S0-04, S1-01…S1-08 | **done** |
| Этап 2 «Парсер» (S2-01…S2-05) | **done**, но поллинг в боте не подключён — см. S2-06 |
| S2-06 — живой поллинг + фильтр `languages` | не начата (найдено 2026-12-02) |
| S3-01 — Скачивание клипа | **done**, смержено в `main` |
| S3-02 — Извлечение аудио | **done**, смержено в `main` |
| S3-03 — Транскрипция | **done**, смержено в `main` |
| S3-04 — Постобработка текста | **done**, смержено в `main` |
| S3-05 — Генератор `.ass` | **done**, смержено в `main` |
| S3-06 — Рендер одним проходом | **done**, смержено в `main` (`2ac36ed`) |
| S3-07 — Модерация №2 и переделка | **done**, PR [#5](https://github.com/fedorshibeko8-bot/shortEditor/pull/5), CI зелёный (Python 3.11, 28 s) |
| Локальный демо-прогон (D-038) | **работает на этой машине**: сквозной цикл до `published`, 2 версии рендера |
| Живой клип Twitch + реальный faster-whisper | **работает**: клип 26 с распознан за ~20 с (58 слов), рендер 1080×1920 с вшитыми субтитрами |
| Субтитры под видео (D-041) | **работает**: текст на размытой полосе под исходником, проверено на 16:9-клипе |
| Шрифт субтитров (D-042) | **работает**: Roboto Medium из `assets/fonts`, обводка 1 px, полный рендер проверен |
| Этап 3 «Конвейер» | 7 из 10 задач |
| S3-08…S3-10 | не начаты |
| Тесты / lint | **359 passed** локально (Python 3.15.2) + CI на 3.11 зелёный, Ruff без замечаний |
| Схема БД | **v4** (`render_options`) |
| Docker-образ | **не пересобирался** в этой сессии: демон Docker не запущен |

## 3. Что добавлено в S3-07

Модерация №2 и переделка. Сквозной конвейер теперь доходит до решения админа.

- `src/shorteditor/bot/review.py` (новый):
  - `publish_clip` / `reject_clip` / `request_revision` — единственные входы для решений админа, работают только из `sent_for_review`; повторное решение идемпотентно (`ALREADY_PROCESSED`), чужая стадия — `INVALID_STATE`;
  - `reject_clip` вызывает `ClipCleaner` (TEMP клипа) и **не** банит автора — в v1 чёрного списка каналов на отказ нет;
  - `toggle_karaoke`, `save_hook`, `save_text_override` — опции переделки; `ensure_text_fits_transcript` делает «сухой прогон» того же пайплайна, что и рендер, поэтому правка с неверным числом слов отклоняется **до** постановки в очередь;
  - `effective_mode` / `effective_hook_text` — разрешение «опция → конфиг».
- `src/shorteditor/pipeline/cleanup.py` (новый): `clip_directory` (защита от `..` и разделителей), `ClipCleaner` — удаляет только `<root>/<clip_id>` в `downloads`/`audio`/`rendered`, ошибки `OSError` логирует и продолжает. S4-02 расширит это до периодической очистки.
- `src/shorteditor/pipeline/text.py`: `MAX_TEXT_OVERRIDE_CHARS` (1000), `TextOverrideError`, `validate_text_override` (нормализация пробелов + лимит), `override_lines` — переносит новый текст на таймкоды постобработанных слов; при несовпадении числа слов бросает ошибку (таймкоды не «досочиняются», SPEC §3.7).
- `src/shorteditor/pipeline/render.py`:
  - `render_version_directory(config, clip_id, version)` → `data/rendered/<clip_id>/v<N>/` (внутри `render.mp4` + `subtitles.ass`);
  - `effective_subtitles_config` (режим, хук) и `build_lines` (postprocess + необязательная правка текста) — чистые функции;
  - `RenderStep` принимает `review_notifier` (протокол `send_for_review(clip_id, video, *, version)`), сам рендерит версию, пишет метаданные в `renders`, **отправляет ролик, и только потом** переводит клип в `sent_for_review`;
  - `_undelivered_render` переиспользует готовую версию, если отправка упала: повторный заход не запускает ffmpeg;
  - `_fit_size` теперь возвращает `(path, crf)`, итоговый crf пишется в `renders`.
- `src/shorteditor/bot/cards.py`: `ReviewAction` (publish/revise/reject/karaoke/text/hook/clearhook/apply/cancel), `build_review_keyboard`, `build_revision_keyboard` (метки отражают текущее состояние), `parse_review_callback`, `format_review_caption`; `callback_data` ограничен 64 байтами — длинный `clip_id` падает с понятной ошибкой.
- `src/shorteditor/bot/notifications.py`: `TelegramReviewNotifier` — `send_video` с подписью и клавиатурой; файл > 50 МБ уходит документом с предупреждением.
- `src/shorteditor/bot/handlers.py`: роутер `review:*` и FSM `ReviewStates` (`awaiting_text`, `awaiting_hook`); текст/хук вводятся сообщением, `/cancel` или команда отменяют; неверный текст не сбрасывает состояние, чтобы можно было прислать снова.
- `src/shorteditor/storage/repository.py`: `RenderOptions`, `RenderRecord`, `save/load/clear_render_options`, `begin_render` (версия = MAX+1), `complete_render`, `mark_render_delivered`, `latest_render`, `list_renders`, `finish_review` (published/rejected + комментарий в версию), `request_revision` (`sent_for_review → revision → rendering` одной транзакцией).
- `src/shorteditor/storage/database.py`: миграция **v4** — таблица `render_options`; маркер v3 теперь пишется явно (раньше версия 3 подразумевалась).
- `src/shorteditor/core/statuses.py`: `RenderStatus` — шкала версии рендера, отдельная от `ClipStatus`.
- `src/shorteditor/bot/app.py`: собирает `TelegramReviewNotifier` и `ClipCleaner`, передаёт их в `RenderStep` и `create_handlers`.
- Тесты: `tests/unit/test_review.py` (12), `tests/unit/test_cleanup.py` (10), плюс новые кейсы в `test_render.py`, `test_cards.py`, `test_text.py`, `test_storage.py`.

### Демо-прогон без Telegram/Twitch/R2 (D-038)

- `src/shorteditor/demo/`: `scripted_asr.ScriptedProvider` (ASR-заглушка на протоколе `TranscriptionProvider`, текст раскладывается по длительности WAV), `console.ConsoleReviewer` (протокол `ReviewNotifier`, карточка печатается в консоль), `source.stage_clip` (копия файла вместо `yt-dlp`), `source.make_sample_clip` (синтетический 12-секундный клип через ffmpeg), `runner.run_demo` (оркестрация + интерактивная модерация).
- `scripts/demo_run.py` — CLI: `--input`, `--text`, `--mode`, `--hook`, `--decision ask|publish|reject`, `--db`, `--workdir`.
- Проверено вручную на этой машине: клип `sample-3` → `published`, `sample-4` → переделка (karaoke off + хук) → `v2` → `published`. Кадр 1080×1920, исходник целиком по центру, размытый фон, субтитры и хук вшиты (кадры проверены визуально).
- **Найден и исправлен реальный дефект (D-039):** `FfmpegRenderer` запускает ffmpeg с `cwd` = каталог версии, но получал относительный путь к исходнику и падал в проде так же, как в демо. Теперь пути приводятся к абсолютным, регрессия закреплена тестом.

### Живой клип Twitch и реальный ASR (D-040)

- Прогнан настоящий клип `t2x2` (GTA V): исходник 2560×1440 HEVC 60 fps 26.4 с → 1080×1920 60 fps 18.96 МБ, весь цикл до `published`.
- Реальный `faster-whisper` `medium`/`ru`: 58 слов на 26.3 с, текст совпадает с речью на слух (включая мат — фильтрации ненормативной лексики в v1 нет, это отдельное решение).
- **Пришлось обойти несовместимость (D-040):** faster-whisper зовёт `av.open(metadata_errors=...)`, PyAV 19 этот аргумент удалил → `TypeError` на любом пути. Теперь `load_wav_samples()` декодирует WAV через stdlib `wave` в `numpy.float32` и whisper получает сэмплы. Заодно выяснилось, что `requests` не объявлен в зависимостях faster-whisper, а `huggingface_hub>=1` его больше не тянет — добавлен в extra `asr`.
- **Размер субтитров уменьшен по просьбе заказчика на ~30 %:** `subtitles.font_size` 68 → 48, `hook.font_size` 56 → 40 (`core/config.py`, `config.example.yaml`). Кадр проверен визуально: две строки, по центру видеообласти, читается.
- Для реального ASR на этой машине создан отдельный venv `.venv312` (Python 3.12): `onnxruntime` не имеет колеса под 3.15. Запуск: `.venv312/Scripts/python.exe scripts/demo_run.py --asr real`.

### Субтитры под исходником (D-041)

- `subtitles.placement: below_video` (новый дефолт): текст на размытой полосе под видео, вплотную к нему, а не поверх картинки. Позиция считается от геометрии исходника: `probe()` → `SourceInfo(fps, width, height)`, `contained_bounds()` → границы вписанного кадра, `subtitle_center_y()` → центр блока: верх отстоит от видео на `gap_px` (40), низ не заходит за `bottom_margin_px` (80).
- `placement: percent` возвращает старое поведение (`margin_v_percent: 60`). Автоматический откат на него же, если под видео меньше 120 px (вертикальные исходники).
- Проверено покадровым рендером 16:9-клипа: видео занимает y 656–1264, блок субтитров — центр 1362 (верх на 1304), кадр просмотрен визуально, на картинку текст не заходит.

### Шрифт и обводка субтитров (D-042)

- Гарнитура по просьбе заказчика — **Roboto Medium** вместо Montserrat ExtraBold/Inter Black; обводка уменьшена с 5 до **1 px**, тень 0.
- Шрифт лежит в репозитории (`assets/fonts/Roboto-Medium.ttf`, Apache 2.0 + `LICENSE.txt`) и подключается через `subtitles.fonts_dir` → `ass=subtitles.ass:fontsdir=…`. Системные шрифты и `fonts.conf` больше не влияют на вёрстку: до этого Montserrat на машине не было и libass молча подставлял системную гарнитуру, поэтому «толщина» в конфиге не совпадала с кадром.
- Путь считается относительно каталога версии (`fonts_dir_argument()`), поэтому в фильтре нет Windows-диска и экранирования; если каталога нет — опция не добавляется и работает старый путь через системные шрифты.
- `docker/Dockerfile` копирует `assets/` в образ — без этого в контейнере шрифт не нашёлся бы.
- Проверено полным прогоном: `twitch_clip-10` → 1080×1920, 60 fps, 26.4 с, 19.4 МБ, `published`; кадр на 8-й секунде просмотрен — medium-начертание, тонкий кант, две строки под видео.

## 4. Что НЕ проверено

- **Живой Telegram не проверялся**: отправка видео, кнопки модерации №2, FSM-ввод текста и хука, удаление панели переделки. Демо-прогон (D-038) проходит через `bot/review.py`, но не через aiogram-хендлеры — вёрстка сообщений и callback-роутинг проверяются только живым ботом.
- **Вторая версия рендера на реальном клипе** не проверялась: версии, применение правки текста/хука/karaoke проверены stub-рендерером, не ffmpeg.
- **Docker-образ не пересобирался** (демон Docker не запущен в этой сессии). CI на GitHub прогнан на Python 3.11 — зелёный (`Ruff and pytest`, 28 s), это закрывает вопрос совместимости с прод-версией Python.
- `python:3.11-slim` и образ `shorteditor:dev` локально не пересобирались; проверены Python 3.15.2 (тесты) и `compileall` на 3.12 (синтаксис).
- **Загрузки в R2 нет**: «Опубликовать» ставит `published` без выгрузки (ADR D-037). До S4-01 `published` означает «одобрено, ждёт выгрузки».
- **Версии не удаляются**: старые `v1…vN` остаются на диске до S4-02.
- Повторная отправка ролика после сбоя между отправкой и сменой статуса может дать дубль сообщения (переход выполняется после отправки — ADR D-036).
- Живой клип Twitch и реальный ASR проверены (см. §3), но **только на CPU этой машины** (модель `medium`, `compute_type` из конфига). Время на 2 vCPU сервера и качество на быстрой речи/шуме не измерялись.
- Флейк окружения: `tests/unit/test_storage.py::test_repository_does_not_double_process_claim` (два параллельных `BEGIN IMMEDIATE`) иногда падает с `attempt to write a readonly database` при полном прогоне. Воспроизводится и без изменений S3-07, отдельно и в повторных прогонах проходит; связан с песочницей/Windows, не с кодом.

## 5. Следующий шаг

**Порядок, согласованный с заказчиком (2026-12-01):** сначала запуск и обкатка на этой машине (сделано — демо-прогон работает), затем замена заглушек реальными данными (Telegram-токен, Twitch-ключи, R2), повторные тесты, затем перенос на сервер.

1. **Обкатка на устройстве.** `python scripts/demo_run.py` (см. README). Заглушки: Twitch, `yt-dlp`, ASR, Telegram, R2.
2. **Замена заглушек.** Нужны: `TELEGRAM_BOT_TOKEN` и `TELEGRAM_ADMIN_ID`, `TWITCH_CLIENT_ID`/`TWITCH_CLIENT_SECRET`, `R2_*` — в `.env` по шаблону `.env.example`; `config.yaml` — из `config.example.yaml`. Живой ASR: `pip install -e '.[asr]'`. После этого `python -m shorteditor.bot` поднимает реального бота; парсер, `yt-dlp` и `faster-whisper` подключаются штатно.
3. **Повторные тесты** после подключения реальных ключей (unit остаются зелёными, добавляется ручная проверка живого Telegram).
4. **Перенос на сервер** — после обкатки; учесть `docker/`, 2 vCPU / 4 GB и `queue.max_concurrent_renders=1`.

**Первая задача разработки — S3-08 · Обработка ошибок конвейера** (`src/shorteditor/pipeline/`, `src/shorteditor/core/`). Открыть `docs/TASKS.md` (карточка S3-08), затем `docs/SPEC.md` §3.4/§3.9 и `core/worker.py`. Нужно: любой шаг → до 3 попыток, затем `failed` + уведомление с текстом ошибки; ошибка не блокирует очередь; integration-тесты «падает скачивание» и «падает рендер». Учесть: ретраи уже считает worker (`attempt_count`, `queue.max_attempts`), шаги должны оставаться идемпотентными при повторном заходе — как `DownloadStep` (переиспользует файл) и `RenderStep` (переиспользует неотправленную версию).

## 6. Окружение этой сессии

- Windows, рабочий каталог `C:\Users\Lenovo\Desktop\shortEditor`.
- Python для тестов: `py -3.15` (3.15.2) — в нём стоят зависимости и `ruff 0.17.3`. `python` в PATH указывает на 3.13.12 **без** зависимостей, поэтому запускать так: `py -3.15 -m pytest`, `py -3.15 -m ruff check .`.
- ⚠️ Песочница блокирует массовое удаление (>50 файлов) в конце прогона pytest, из-за этого пропадает итоговая строка `N passed`. Признак успеха — код возврата 0 и отсутствие `F`/`E` в выводе. `--basetemp` **внутри репозитория** ломает прогон целиком (песочница удаляет каталог при старте) — задавать временный каталог вне проекта.
- Docker Desktop установлен (Engine 29.9.3), но демон не запущен: `docker ps` → `dockerDesktopLinuxEngine ... cannot find the file`. Для проверки образа нужно сначала поднять Docker Desktop.
- Локально есть `ffmpeg`/`ffprobe`; `faster-whisper` стоит только в отдельном venv `.venv312` (Python 3.12, `pip install -e '.[asr]'`), `yt-dlp` локально не установлен.
- `gh` авторизован как `fedorshibeko8-bot`, push в `fedorshibeko8-bot/shortEditor` работает.

## 7. Как проверить, что проект «жив»

```bash
py -3.15 -m pytest -q
py -3.15 -m ruff check .
```

Ожидаемо: 349 тестов без падений (итоговая строка может не напечататься — см. §6), Ruff без замечаний.

---

_Шаблон для следующего обновления (не удалять):_
```
Обновлено: <дата> · <агент> · ветка <branch>
Сделано: <ID> — <кратко>
Осталось: <ID> — с чего продолжить, какой файл открывать первым
Блокеры: <...>
```
