# HANDOFF — текущее состояние проекта

**Обновлено:** 2026-11-30
**Обновил:** lead (DSH)
**Ветка:** `task/S3-01-download` (от `main`); PR ещё не открыт

## 1. Что это за проект

Telegram-бот ищет Twitch-клипы ≤ 60 сек, передаёт их админу на одобрение, монтирует вертикальное видео 1080×1920 с русскими субтитрами и загружает мастер в Cloudflare R2.
Полное ТЗ: `docs/SPEC.md` v1.2. Целевой объём — 3–5 видео/день на 2 vCPU / 4 GB.

## 2. Статус

| Задача/компонент | Состояние |
|---|---|
| CR-001, S0-04, S1-01…S1-08 | **done** |
| Этап 2 «Парсер» (S2-01…S2-05) | **done**, этап закрыт |
| S3-01 — Скачивание клипа | **done**, PR [#3](https://github.com/fedorshibeko8-bot/shortEditor/pull/3) смержен в `main` (`b1fb860`) |
| Этап 3 «Конвейер» | начат: 1 из 10 задач |
| S3-02 и далее | не начаты |
| Тесты / lint | **192 passed** локально (Python 3.12.10) и **192 passed в `python:3.11-slim`**, Ruff без замечаний |
| CI на PR #3 | **зелёный** (`Ruff and pytest (Python 3.11)`, 25 s) |
| Docker-образ | **собран и проверен** (2026-11-30): `yt-dlp 2026.11.23`, `ffprobe 5.1.9`, фильтр `ass`/libass, `Montserrat ExtraBold`, `import shorteditor.pipeline.download` |

## 3. Что добавлено в S3-01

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
- `src/shorteditor/bot/app.py` — `BotApplication._pipeline_handlers()` собирает `DownloadStep` и регистрирует его для `approved` и `downloading`; worker теперь стартует **всегда**, а `worker_handlers` из аргументов переопределяют встроенные.

## 4. Что НЕ проверено

- Реальные `yt-dlp` (2026.11.23) и `ffprobe` (ffmpeg 9.0.2) проверены вручную: публичный MP4 скачан через `YtDlpFetcher` (2,8 МБ, 5,76 с) и принят `FfprobeProbe`, а заведомо битый файл отвергнут самим ffprobe. Живой клип именно с Twitch не скачивался — проверена общая цепочка, не экстрактор Twitch.
- Docker-образ собран и проверен 2026-11-30 (`shorteditor:dev`): `yt-dlp 2026.11.23`, `ffprobe 5.1.9`, фильтр `ass` (libass), `fc-match "Montserrat ExtraBold"` резолвится в `Montserrat-ExtraBold.ttf`, `import shorteditor.pipeline.download` проходит, запуск без env — `exit 1` с перечнем переменных.
- Тесты в контейнере: `python:3.11-slim` → `ruff check .` чистый и `192 passed` (прогон из `git archive`, см. примечание в §6).
- Живой клип именно с Twitch не скачивался; проверена общая цепочка yt-dlp → ffprobe, а не экстрактор Twitch.
- Живой Telegram (polling, карточки, кнопки), как и раньше, не проверялся.
- Сквозной конвейер не работает: после `transcribing` клип останавливается — шага S3-02 ещё нет, worker обрабатывает только `approved`/`downloading`.
- `data/downloads/` не чистится после успешного рендера/публикации — очистка появится вместе с публикацией (S4-02), до этого каталог растёт.

## 5. Следующий шаг

**S3-02 · Извлечение аудио** (`src/shorteditor/pipeline/audio.py`) — первая свободная задача. Открыть `docs/TASKS.md` (карточка S3-02 и история), затем `docs/SPEC.md` §3.3 и `docs/ARCHITECTURE.md`. Вход — `data/downloads/<clip_id>/source.mp4` и статус `transcribing`; выход — WAV 16 kHz mono в `data/audio/`, дальше статус должен вести к ASR (S3-03).

## 6. Окружение этой сессии

- Windows, рабочий каталог `C:\Users\Vladimir\Documents\deepseek-harness\default-workspace`.
- Python 3.12.10, локальный venv `.venv` (в git не попадает).
- ⚠️ pip-кеш на этой машине сломан: `pip install` без флагов виснет после ответа 304 от `pypi.org`. Лечится `--no-cache-dir`. Полезно помнить при следующей установке зависимостей.
- Docker: **работает.** Docker Desktop 4.100.1 + CLI 29.9.3, движок Linux 29.9.3, WSL 3.0.5 (ядро 6.18.58.1-1) поставлен после перезагрузки. Схема установки: `winget install Docker.DockerDesktop` → перезагрузка → `docker desktop stop/start`. Сессия не под админом: установка WSL и подобные действия требуют UAC-подтверждения пользователя.
- ⚠️ Артефакт Windows bind-mount: в контейнере с примонтированным рабочим каталогом Ruff падает с `EXE002` (все файлы выглядят исполняемыми). Поэтому тесты в контейнере гоняются из `git archive HEAD` (корректные права и LF), а не напрямую с монтированием: `git archive --format=tar HEAD -o repo.tar` → `docker run -v ...:/src:ro python:3.11-slim sh -lc "tar -xf /src/repo.tar -C /app && pip install -q --no-cache-dir '.[test,dev]' && python -m ruff check . && python -m pytest"`.
- Локально есть `ffmpeg`/`ffprobe` 9.0.2 из WinGet-пакета.
- `yt-dlp` живёт только в `.venv\Scripts` и не виден в PATH: для ручных прогонов добавлять `.venv\Scripts` в PATH или задавать `download.yt_dlp_binary` абсолютным путём. В контейнере проблемы нет — `pip install .` ставит его в `/usr/local/bin`.
- `gh` авторизован как `fowgsl123-dev`; push в `fedorshibeko8-bot/shortEditor` разрешён (`pull`/`push`/`triage`), `admin`/`maintain` — нет.

## 7. Как проверить, что проект «жив»

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m ruff check .
```

Ожидаемо: `192 passed`, Ruff без замечаний.
Для запуска без установки пакета: `$env:PYTHONPATH='src'` (pytest подхватывает `src` сам через `pythonpath` в `pyproject.toml`).

---

_Шаблон для следующего обновления (не удалять):_
```
Обновлено: <дата> · <агент> · ветка <branch>
Сделано: <ID> — <кратко>
Осталось: <ID> — с чего продолжить, какой файл открыть первым
Блокеры: <...>
```
