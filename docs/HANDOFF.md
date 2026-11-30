# HANDOFF — текущее состояние проекта

**Обновлено:** 2026-11-30
**Обновил:** agent (OpenCode)
**Ветка:** `task/S3-06-render` (от `main`); PR ещё не открыт

## 1. Что это за проект

Telegram-бот ищет Twitch-клипы ≤ 60 сек, передаёт их админу на одобрение, монтирует вертикальное видео 1080×1920 с русскими субтитрами и загружает мастер в Cloudflare R2.
Полное ТЗ: `docs/SPEC.md` v1.2. Целевой объём — 3–5 видео/день на 2 vCPU / 4 GB.

## 2. Статус

| Задача/компонент | Состояние |
|---|---|
| CR-001, S0-04, S1-01…S1-08 | **done** |
| Этап 2 «Парсер» (S2-01…S2-05) | **done**, этап закрыт |
| S3-01 — Скачивание клипа | **done**, PR [#3](https://github.com/fedorshibeko8-bot/shortEditor/pull/3) смержен в `main` (`b1fb860`) |
| S3-02 — Извлечение аудио | **done**, смержено в `main` (PR [#4](https://github.com/fedorshibeko8-bot/shortEditor/pull/4)) |
| S3-03 — Транскрипция | **done**, смержено в `main` (merge `6d789a6`), CI зелёный |
| S3-04 — Постобработка текста | **done**, смержено в `main` (merge `2733b42`), CI зелёный |
| S3-05 — Генератор `.ass` | **done**, смержено в `main` (merge `45c6069`), CI зелёный |
| S3-06 — Рендер одним проходом | **done**, ветка `task/S3-06-render` (PR ещё не открыт) |
| Этап 3 «Конвейер» | начат: 6 из 10 задач |
| S3-07 и далее | не начаты |
| Тесты / lint | **288 passed** локально (Python 3.15.2), Ruff без замечаний |
| CI на PR #3 | **зелёный** (`Ruff and pytest (Python 3.11)`, 25 s) |
| Docker-образ | **собран и проверен** (2026-11-30): `yt-dlp 2026.11.23`, `ffprobe 5.1.9`, фильтр `ass`/libass, `Montserrat ExtraBold`, `import shorteditor.pipeline.download` |

## 3. Что добавлено в S3-01…S3-06

- `src/shorteditor/pipeline/render.py` (S3-06):
  - `resolve_fps` — `fps: auto` наследует исходник до 60; `downsample_60fps_to_30` включает 30 для 60-fps исходников; явное число из конфига имеет приоритет;
  - `build_filter_graph` — `split` → blur-копия на весь кадр (`scale` cover + `crop` + `gblur`/`boxblur`) → исходник целиком (`scale` contain) → `overlay` → `ass=subtitles.ass`; при выключенном blur — `pad` чёрным;
  - `build_render_command` / `build_shrink_command` — чистые функции, тестируются без ffmpeg;
  - `FfmpegRenderer` — `ffprobe` fps, один проход ffmpeg (`libx264`, preset/crf/audio из конфига, `+faststart`), повторное сжатие `crf += 4` на готовом файле;
  - `RenderStep` — `rendering`: транскрипт из БД → `postprocess` → `.ass` → рендер → контроль `max_size_mb` → `sent_for_review`;
  - файлы: `data/rendered/<clip_id>/render.mp4` и `subtitles.ass`.
- `RenderConfig`: `directory`, `ffmpeg_binary`, `ffprobe_binary`, `timeout_seconds`, `downsample_60fps_to_30` (добавлены в `config.example.yaml`).
- `run_command` принимает `cwd` — ffmpeg запускается из каталога клипа, поэтому `ass=subtitles.ass` не требует экранирования пути.

- `src/shorteditor/pipeline/subtitles.py` (S3-05):
  - `format_ass_time` — `h:mm:ss.cc` с округлением до сантисекунд;
  - `sanitize_text` / `prepare_text` / `escape_text` — вырезают эмодзи и глифы вне шрифта, схлопывают пробелы, нейтрализуют `{ } \` (ASS не умеет их экранировать надёжно);
  - `group_lines` — пачки до `max_lines` строк, внутри события строки разделяются `\N`;
  - `build_ass` — `[Script Info]` с `PlayResX/Y`, стили `Default` и (при хуке) `Hook`, события `Dialogue`; karaoke-режим ставит `{\kNN}` перед каждым словом, `lines` — обычный текст; позиция `\an5\pos(540,1152)` из `margin_v_percent`, хук — слой 1 с `\an8`;
  - `write_ass` — UTF-8-запись с созданием каталога.
- `SubtitlesConfig.karaoke_highlight_color` — цвет уже пропетых слов (пусто = `primary_color`), добавлен в `config.example.yaml`.

- `src/shorteditor/pipeline/text.py` (S3-04):
  - `SubtitleLine(words, text)` с `start`/`end` из первого и последнего слова;
  - `normalize_word` — сравнение без регистра, пунктуации и пробелов;
  - `remove_fillers` — удаляет одиночные и многословные филлеры («как бы»), остальные слова сохраняют исходные таймкоды;
  - `collapse_repeats` — убирает подряд идущие повторы/заикания, оставляя первое слово;
  - `split_into_lines` — жадное разбиение по границам слов с лимитами `max_chars_per_line` (25) и `max_words_per_line` (6); слово длиннее лимита остаётся отдельной строкой, дефисы и эмодзи не разрезаются;
  - `postprocess(words, ...)` — филлеры → повторы → строки.
- `SubtitlesConfig.fillers` — настраиваемый список филлеров (дефолт в `core.config.DEFAULT_FILLERS`), добавлен в `config.example.yaml`.

- `src/shorteditor/pipeline/transcribe.py` (S3-03):
  - `Word(start, end, text)`, `SegmentQuality(start, end, avg_logprob, no_speech_prob)`, `Transcription(words, segments)`;
  - `TranscriptionProvider` — асинхронный интерфейс `transcribe(audio, *, model, language, initial_prompt, word_timestamps)`, подменяется stub'ом в тестах;
  - `FasterWhisperProvider` — ленивый импорт `faster_whisper`, кеш моделей по имени, `device`/`compute_type` из конфига; сам ASR выполняется в `asyncio.to_thread`;
  - `Transcriber.transcribe(audio) -> list[Word]` — ровно один fallback `medium → large-v3` по триггеру §3.4 (менее 5 слов, >30 % сегментов с `avg_logprob < -1.0`, >30 % с `no_speech_prob > 0.6`, распознанная речь < 30 % длительности аудио); повторный провал → `TranscriptionError`;
  - `glossary` применяется к тексту слов без изменения таймкодов; `initial_prompt` и язык уходят в провайдер;
  - `words_to_json`/`words_from_json` — формат `transcript_json`;
  - `TranscribeStep` — worker-шаг `transcribing`: берёт готовый WAV из `data/audio/<clip_id>/`, при отсутствии извлекает из `data/downloads/<clip_id>/source.mp4`, переиспользует сохранённый транскрипт без повторного ASR, сохраняет `transcript_json` и переводит клип в `rendering`.
- `ClipRepository.save_transcript` / `load_transcript` — чтение и запись `clips.transcript_json`.
- `TranscribeConfig` дополнен `device` (cpu) и `compute_type` (int8); `faster-whisper` вынесен в extra `asr`, Dockerfile ставит `.[asr]`, поэтому локальная установка на Python 3.15 не требует ctranslate2.
- `run_command` теперь запускает процессы с `stdin=DEVNULL`: в этой среде наследованный невалидный stdin давал нестабильный `WinError 6/50` при spawn (проявлялось в тестах ffmpeg/таймаута).
- `tests/unit/test_transcribe.py` — 20 тестов: конфиг, fallback (один раз, пороги, тот же fallback-модель), glossary, JSON, WAV, провайдер с fake-моделью, шаг worker'а и хранение транскрипта.

- `src/shorteditor/pipeline/audio.py` (S3-02):
  - `FfmpegAudioExtractor` — `ffmpeg -hide_banner -loglevel error -nostdin -y -i <mp4> -vn -ac 1 -ar 16000 -c:a pcm_s16le <wav>`;
  - `audio_path(directory, clip_id)` — детерминированный `data/audio/<clip_id>/audio.wav`;
  - после запуска проверяется RIFF/WAVE-заголовок, 1 канал и 16 кГц; при любой ошибке файл удаляется;
  - шаг **пока библиотечный**: статус `transcribing` общий для извлечения аудио и ASR, поэтому в worker он подключается вместе с S3-03.
- `src/shorteditor/core/config.py` — секция `audio`: `directory`, `ffmpeg_binary`, `timeout_seconds` (120); добавлена в `config.example.yaml`.
- `tests/unit/test_audio.py` — 11 тестов, включая интеграционный с настоящим ffmpeg (пропускается, если бинарника нет).

- `src/shorteditor/pipeline/download.py`:
  - `ClipFetcher` / `VideoProbe` — Protocol-интерфейсы, чтобы подменять внешние бинарники заглушками;
  - `YtDlpFetcher` — `yt-dlp --no-playlist --no-progress --no-part --no-warnings -f "best[ext=mp4]/best" -o <path> <url>`; ненулевой код возврата или отсутствие файла → `DownloadError` с хвостом stderr;
  - `FfprobeProbe` — один вызов `ffprobe` в JSON-режиме: требует непустой список видео-потоков и положительную `format.duration`;
  - `run_command` — `asyncio.create_subprocess_exec` + `wait_for`, по таймауту процесс убивается, наружу уходит `DownloadError`;
  - `DownloadStep` — шаг worker'а: `approved` → `downloading`, загрузка (или повторное использование уже валидного файла при возобновлении), `downloading` → `transcribing`.
- Рабочий каталог — `data/downloads/<clip_id>/source.mp4`; при **любой** ошибке каталог клипа удаляется целиком, чтобы следующая попытка начиналась с чистого листа.
- Ретраи не дублируются внутри шага: их считает worker (`attempt_count`, `queue.max_attempts` = 3), а шаг восстанавливается из статуса `downloading`. Терминальный `failed` и уведомление админу — как раньше, в `core/worker.py`.
- `src/shorteditor/core/config.py` — новая секция `download`: `directory`, `timeout_seconds` (300), `yt_dlp_binary`, `ffprobe_binary`, `ffprobe_timeout_seconds` (30). Секция добавлена и в `config.example.yaml`.
- `src/shorteditor/storage/repository.py` — `ClipRecord` и `get_clip()` (нужны `clip_url` и текущий статус). Миграций не потребовалось.
- `pyproject.toml` — зависимость `yt-dlp>=2024.1,<2027` (в образ попадает через `pip install .`).
- `src/shorteditor/bot/app.py` — `BotApplication._pipeline_handlers()` собирает `DownloadStep` и `TranscribeStep` и регистрирует их для `approved`/`downloading` и `transcribing`; worker стартует **всегда**, а `worker_handlers` из аргументов переопределяют встроенные.

## 4. Что НЕ проверено

- Реальные `yt-dlp` (2026.11.23) и `ffprobe` (ffmpeg 9.0.2) проверены вручную: публичный MP4 скачан через `YtDlpFetcher` (2,8 МБ, 5,76 с) и принят `FfprobeProbe`, а заведомо битый файл отвергнут самим ffprobe. Живой клип именно с Twitch не скачивался — проверена общая цепочка, не экстрактор Twitch.
- Docker-образ собран и проверен 2026-11-30 (`shorteditor:dev`): `yt-dlp 2026.11.23`, `ffprobe 5.1.9`, фильтр `ass` (libass), `fc-match "Montserrat ExtraBold"` резолвится в `Montserrat-ExtraBold.ttf`, `import shorteditor.pipeline.download` проходит, запуск без env — `exit 1` с перечнем переменных.
- Тесты в контейнере: `python:3.11-slim` (копия дерева с `chmod 644` для `.py` из-за артефакта bind-mount) → Ruff чистый, `287 passed + 1 skipped` (интеграционные тесты ffmpeg пропущены — в slim-образе нет бинарников). Локально — 288 passed.
- S3-05: сгенерированный `.ass` прогнан через `ffmpeg -vf ass=...` (libass, ffmpeg 9.0.2) без ошибок парсинга; как выглядят строки на реальном кадре и не перекрывает ли хук субтитры — не смотрели.
- S3-06: реальный рендер проверен на синтетическом 1-секундном клипе 320×240/30 fps: выход 1080×1920, 30 fps, файл валиден; живой Twitch-клип 30–60 с не рендерился, время и качество на 2 vCPU неизвестны. Команда сжатия `crf+4` проверена только stub-рендерером, не реальным ffmpeg.
- Извлечение аудио проверено только на синтетическом сэмпле (1 с синуса); живой клип Twitch не обрабатывался.
- Живой клип именно с Twitch не скачивался; проверена общая цепочка yt-dlp → ffprobe, а не экстрактор Twitch.
- Живой Telegram (polling, карточки, кнопки), как и раньше, не проверялся.
- S3-03: реальная модель faster-whisper не запускалась (модели не скачивались, `faster-whisper` ставится extra `asr`), качество распознавания и время на 2 vCPU неизвестны; fallback проверен только stub-провайдером.
- S3-04: список филлеров и правило схлопывания повторов проверены на синтетике; на живой русской речи (слова-паразиты, оговорки) не калибровались, ложные удаления возможны.
- Образ с `.[asr]` не пересобирался: установка faster-whisper/ctranslate2 в Dockerfile добавлена, но фактическая сборка и размер образа не проверены.
- Сквозной конвейер доходит до `sent_for_review`: worker обрабатывает `approved`/`downloading`/`transcribing`/`rendering`; дальше клип ждёт модерацию №2 (S3-07), поэтому готовое видео в Telegram не отправляется и публикации нет.
- `data/downloads/` не чистится после успешного рендера/публикации — очистка появится вместе с публикацией (S4-02), до этого каталог растёт.

## 5. Следующий шаг

**S3-07 · Модерация №2 и переделка** (`src/shorteditor/bot/handlers/review.py`) — первая свободная задача. Открыть `docs/TASKS.md` (карточка S3-07 и история), затем `docs/SPEC.md` §3.7 и `docs/ARCHITECTURE.md`. Нужно: после `rendering` → `sent_for_review` отправить админу готовый ролик с кнопками «Опубликовать» / «На переделку» / «Отказ»; переделка — правка текста субтитров (≤ 1000 символов, число слов должно совпадать с транскриптом), karaoke on/off, хук; после правки — `revision` → `rendering` без повторного ASR (транскрипт уже в `clips.transcript_json`); отказ → `rejected`; версии рендера сохраняются. Учесть, что `RenderStep` сейчас пишет `data/rendered/<clip_id>/render.mp4` и перезаписывает его — для версий понадобится суффикс/каталог.

## 6. Окружение этой сессии

- Windows, рабочий каталог `C:\Users\Lenovo\Desktop\shortEditor`.
- Python 3.15.2, без `.venv`; пакет не установлен, тесты идут через `pythonpath = ["src"]` из `pyproject.toml`. Прод-образ и CI — Python 3.11.
- Docker Desktop + Engine 29.9.3 работает; образ `python:3.11-slim` доступен.
- ⚠️ Артефакт Windows bind-mount: в контейнере с примонтированным рабочим каталогом Ruff падает с `EXE002` (все файлы выглядят исполняемыми). Обход: `cp -r /src/. /app/ && find /app -type f -name '*.py' -exec chmod 644 {} +`, затем `pip install -q --no-cache-dir '.[test,dev]'`, `python -m ruff check .`, `python -m pytest -q`.
- Локально есть `ffmpeg`/`ffprobe` (интеграционный тест аудио не пропускается); `yt-dlp` и `faster-whisper` локально не установлены — тесты используют stub'ы, ASR ставится extra `asr`.
- ⚠️ `pwsh` в этой среде периодически не спавнится: `Отказано в доступе (os error 5)`; команду нужно просто повторить. Из-за невалидного наследуемого stdin `asyncio.create_subprocess_exec` иногда падал с `WinError 6/50` — поэтому `run_command` запускает процессы с `stdin=DEVNULL`.
- GitHub Copilot CLI недоступен: `Access denied by policy settings`; задачи ведутся вручную агентом OpenCode.
- `gh` авторизован как `fedorshibeko8-bot`, push в `fedorshibeko8-bot/shortEditor` работает.

## 7. Как проверить, что проект «жив»

```powershell
python -m pytest
python -m ruff check .
```

Ожидаемо: `288 passed`, Ruff без замечаний.

---

_Шаблон для следующего обновления (не удалять):_
```
Обновлено: <дата> · <агент> · ветка <branch>
Сделано: <ID> — <кратко>
Осталось: <ID> — с чего продолжить, какой файл открыть первым
Блокеры: <...>
```
