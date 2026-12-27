# Operations Runbook — YouTube Discovery Engine

Документ описывает безопасную эксплуатацию уже реализованной системы Stage 1–6.
Архитектура, формулы и полное описание CLI находятся в [README.md](../README.md).

## 1. Безопасный первый запуск

1. Создай окружение и установи зависимости (см. README): `pip install -r requirements-dev.txt`.
2. Скопируй `.env.example` в `.env` только для YouTube-настроек; не коммить `.env`.
3. Проверь конфигурацию без сетевых запросов:
   ```powershell
   .\.venv\Scripts\python.exe main.py migrate
   .\.venv\Scripts\python.exe -m alembic current      # ожидается 0013 (head)
   .\.venv\Scripts\python.exe -m alembic check
   .\.venv\Scripts\python.exe main.py ai config
   .\.venv\Scripts\python.exe main.py ai provider     # AI disabled — это нормально
   .\.venv\Scripts\python.exe main.py stage8 config   # S8_* лимиты; worker выключен
   ```
4. Для первого сбора нужен реальный YouTube API key в окружении/`.env`. Начни с малых
   лимитов: `python main.py queries list`, отключи лишние профили либо задай
   `--max-queries`, `--max-pages`, `--results-per-query`.
5. Выполни сбор и офлайн-расчёты:
   ```powershell
   python main.py discover --max-queries 2 --max-pages 1 --results-per-query 10
   python main.py refresh --video-limit 50 --channel-limit 50
   python main.py analytics
   python main.py trends
   python main.py opportunities
   python main.py report
   ```
6. AI Analyst работает сразу в детерминированном режиме:
   ```powershell
   python main.py ai trend <trend_id>
   python main.py ai opportunity <opportunity_id>
   python main.py ai history
   python main.py ai budget
   ```
7. Перед реальным подключением AI-провайдера прочитай раздел «AI бюджет» и начни с
   `FakeProvider`/локального endpoint или малых `AI_DAILY_MAX_REQUESTS`.

## 2. Ежедневная эксплуатация

Рекомендуемый цикл (запускать вручную или внешним планировщиком, которого нет в проекте):

1. `python main.py discover` — новые видео по активным профилям.
2. `python main.py refresh` — обновление каналов и уже известных видео (создаёт новые
   snapshots; ранее известные метаданные при неполном API-ответе не стираются).
3. `python main.py analytics` — новый `analytics_runs`, `video_metrics`, baselines.
4. `python main.py trends` — новый `trend_runs` (или переиспользование по `run_key`).
5. `python main.py opportunities` — новый `opportunity_runs`.
6. `python main.py report` — сводка и предварительные лиды.
7. `python main.py ai top --limit 5` — анализ лучших возможностей и концепции.
8. `python main.py ai budget` / `python main.py ai usage` — контроль AI-расхода.
9. `python main.py runs --limit 10` — статусы сбора и расход YouTube-квоты.
10. Stage 8 (опционально, локально): `python main.py stage8 enqueue <video_id>` →
    при `S8_WORKER_ENABLED=true` запустить `python main.py stage8 worker` →
    `python main.py stage8 status` / `stage8 budget --events 20`. Worker не
    запускается автоматически, не создаёт Telegram-алертов и по умолчанию не
    делает платных/внешних vision/AI вызовов. Обслуживание thumbnail storage:
    `python main.py stage8 reconcile-thumbnails` (dry-run), затем при
    необходимости `--apply`; подробности — [STAGE8.md](STAGE8.md).

Все команды идемпотентны в рамках своих `run_key`/снимков: повторный расчёт с тем же
`as_of` и неизменными данными переиспользует расчёт; новые данные создают новую историю,
старые записи не перезаписываются.

Для непрерывного локального режима вместо ручного цикла можно запустить
`python main.py monitor` (Telegram-бот, `/start`, `/stop`, `/status`); подробности и
ограничения — в [MONITORING.md](MONITORING.md). Перед запуском мониторинга также
рекомендуется сделать backup БД.

## 3. Резервное копирование

Перед миграцией, изменением схемы или важными экспериментами:

```powershell
python main.py ai backup --kind database --output data/backups/pre_change.sqlite
```

Перед возможным downgrade Stage 6 (только для временной/тестовой БД, не для рабочей):

```powershell
python main.py ai backup --kind stage6 --output data/backups/stage6_backup.sqlite
```

Backup создаётся через SQLite online backup API: WAL-содержимое включается в копию,
исходные `-wal`/`-shm` не удаляются. Проверяются `integrity_check`, schema version,
схема таблиц/колонок/индексов/FK/UNIQUE/CHECK (для Stage 6), количество строк и SHA-256
контрольные суммы. Backup не перезаписывается без явного `--overwrite`.

## 4. Восстановление

Downgrade рабочей БД запрещён. Для восстановления:

1. Останови все процессы CLI, которые могут писать в БД.
2. Сделай копию текущего файла БД, если она ещё нужна для разбора.
3. Проверь backup отдельно (не изменяя его):
   ```powershell
   python -c "from discovery.ai import verify_stage6_backup; print(verify_stage6_backup(r'data/backups/pre_change.sqlite'))"
   ```
4. Восстанови копию на **отдельный** путь (например, `data/restored.sqlite`), проверь
   `PRAGMA integrity_check` и `PRAGMA foreign_key_check`, затем при необходимости
   укажи `DATABASE_PATH=data/restored.sqlite` в окружении для запуска на восстановленной
   копии. Замену рабочего файла выполняй только после проверки копии и наличия свежего
   backup.
5. После восстановления выполни `python main.py migrate` и `python main.py runs`.

## 5. Проверка состояния БД

```powershell
.\.venv\Scripts\python.exe -m alembic current
.\.venv\Scripts\python.exe -m alembic check
.\.venv\Scripts\python.exe main.py runs --limit 5
.\.venv\Scripts\python.exe main.py ai budget
.\.venv\Scripts\python.exe main.py stage8 status
.\.venv\Scripts\python.exe main.py stage8 budget --events 10
```

Дополнительно можно проверить SQLite напрямую:

```powershell
python -c "import sqlite3; c=sqlite3.connect(r'data/discovery.db'); print(c.execute('PRAGMA integrity_check').fetchone()); print(c.execute('PRAGMA foreign_key_check').fetchall())"
```

Если `alembic check` сообщает о расхождениях — не запускай downgrade рабочей БД; сначала
сделай backup и разбери причину на временной копии.

## 6. Контроль квоты YouTube

- Локальный guard: `SEARCH_DAILY_LIMIT` (по умолчанию 100 вызовов `search.list` в
  тихоокеанские сутки) и `GENERAL_DAILY_LIMIT` (10000 единиц `videos.list` +
  `channels.list`). Учитываются все HTTP-попытки, включая retry.
- Сброс квоты YouTube — полночь `America/Los_Angeles` (PST/PDT); счётчики
  `collection_runs` хранятся по `started_at` запуска.
- Ограничение является предварительным и **внутрипроцессным**: при одновременном запуске
  нескольких процессов возможна гонка; межпроцессная атомарность квоты YouTube не
  поддерживается. Не запускай несколько `discover`/`refresh` одновременно.
- Расход смотри в `python main.py runs --limit 10` (`search.list`, `videos.list`,
  `channels.list`). При `QuotaExceededError` запуск останавливается; дождись сброса
  квоты или уменьши лимиты/число профилей.
- Реальные запросы к YouTube API в тестах и аудите не выполняются.

## 7. Контроль AI-бюджета

- По умолчанию AI выключен; `ai budget` показывает нулевой расход и лимиты.
- `AI_*` переменные (включая `AI_API_KEY`) `AIConfig` читает только из process
  environment, а не из `.env`; в `.env.example` они приведены как справка. Проверяй
  конфигурацию командой `python main.py ai config`.
- Daily (UTC): 50 requests / 200000 input tokens / 100000 output tokens. Per-run:
  10 / 50000 / 25000. Денежный лимит по умолчанию отсутствует.
- Переменные лимитов и цен — см. README раздел «Настройка AI Analyst». Цены и валюта
  должны быть заданы только вместе; иначе конфигурация отклоняется, а неизвестная
  стоимость не выдумывается.
- `byte_upper_bound` — консервативная оценка; `provider_tokenizer` требует реального
  tokenizer и без него не работает.
- Ledger `ai_llm_calls` хранит статусы `reserved`, `expired_consumed`, `completed`,
  `failed`, `rate_limited`, `invalid_response`; timeout/network/5xx не возвращают резерв
  автоматически (late response обновляет ту же запись). `ai usage` показывает последние
  записи, `ai budget --run-id <id>` — расход конкретного run.
- Cache hit не тратит бюджет. При превышении лимита/ошибке провайдера анализ
  переключается на детерминированный fallback; причина видна в `ai_errors` и
  `model_metadata`.
- Для локального провайдера сервер нужно запустить самостоятельно; приложение его не
  стартует.

## 8. Диагностика ошибок

| Симптом | Действие |
|---|---|
| `YouTube API key is missing` | Задать `YOUTUBE_API_KEY` в env/`.env` или использовать офлайн-команды |
| `QuotaExceededError` | Проверить `runs`, дождаться Pacific midnight, уменьшить лимиты/профили |
| `AuthenticationError` | Проверить ключ/ограничения ключа в Google Cloud Console (не печатать ключ) |
| `RateLimitError` / `TransientAPIError` | Повтор с backoff уже встроен; проверить сеть/лимиты |
| `AI configuration error` | `python main.py ai config`; проверить `max_output_tokens <= run <= daily`, цены/валюту, URL/модель/ключ |
| Provider timeout/5xx/429 | `python main.py ai usage`; запись будет `expired_consumed`/`rate_limited`; повторить позже или `--regenerate` |
| `BudgetLimitExceeded` | Увеличить лимиты осознанно или использовать детерминированный режим / `--no-concepts` |
| `no such table` / schema mismatch | `python main.py migrate`, `alembic current`, `alembic check` |
| `not found` для trend/opportunity | Сначала выполнить `analytics`, `trends`, `opportunities` на нужном `as_of` |
| Пустые/недостаточные результаты | Проверить coverage/limitations/freshness; недостаток данных не заменяется нулём |

Секреты не должны попадать в терминал, отчёты, логи, issue/экспорт. Если секрет попал в
файл — отозвать/перевыпустить ключ у провайдера и удалить файл.

## 9. Обновление миграций

1. Сделать backup рабочей БД (`ai backup --kind database`).
2. На временной копии выполнить `upgrade_database(url, "head")`, проверить
   `alembic check`, `PRAGMA integrity_check`, `PRAGMA foreign_key_check` и сохранность
   данных Stage 1–5.
3. Проверить `downgrade` только на временной БД (если применимо).
4. Только после успешной проверки применить upgrade к рабочей БД.
5. Не редактировать уже применённые миграции; новые изменения схемы оформлять новой
   миграцией после `0013`. Перед миграцией Stage 8 делай backup; `downgrade 0013 → 0012`
   удаляет только таблицы Budget Guard, `0012 → 0011` — только объекты Stage 8.1.

## 10. Безопасное завершение работы

- CLI-команды синхронные и завершаются после commit; перед остановкой контейнера/машины
  дождись завершения текущей команды, не убивай процесс во время записи snapshots/AI
  ledger.
- Не запускай несколько пишущих CLI-процессов одновременно (SQLite + YouTube quota
  guard не рассчитаны на параллельные writers; AI Budget Guard защищён транзакциями, но
  SQLite всё равно сериализует записи).
- Перед завершением смены можно выполнить `python main.py runs --limit 5`,
  `python main.py ai budget`, `python main.py stage8 status`, убедиться в отсутствии
  неожиданных ошибок и сохранить export/backup результатов, если они нужны.
- Stage 8 worker останавливается Ctrl+C или `request_stop()`: новые задачи не
  выдаются, текущая задача завершается; при аварийном завершении истёкший lease
  восстанавливается при следующем claim, а устаревший процесс не может завершить
  новую попытку или списать бюджет. Не удаляй и не подменяй thumbnail-файлы вручную;
  используй `stage8 reconcile-thumbnails` и `.quarantine`.
