# Stage 8.1–8.2 — Data Foundation, Feature Extraction, Worker и Budget Guard

Stage 8.1 добавляет слой хранения, Stage 8.2 — детерминированное извлечение
фактических признаков, durable background worker и persistent Budget Guard.
Система пока **не обнаруживает вирусные паттерны**: OCR, embeddings, тяжёлые
vision-модели, кластеризация, сравнение успешных видео с контрпримерами,
гипотезы и аналитические интерпретации относятся к следующим этапам (8.3+).

Stage 8 не подключён к `MonitorRuntime`, не создаёт новых Telegram-уведомлений
и не блокирует существующий мониторинг Stage 7. Worker не стартует
автоматически: по умолчанию `S8_WORKER_ENABLED=false`, запуск возможен только
явной CLI-командой при включённой конфигурации.

## Миграции и безопасность данных

```powershell
.\.venv\Scripts\python.exe main.py ai backup --kind database --output data\backups\pre_0013.sqlite
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic current      # 0013 (head)
.\.venv\Scripts\python.exe -m alembic check
```

- `0012` (Stage 8.1): nullable `video_metadata_snapshots.description` и
  `topic_categories` (старые строки остаются `NULL`, backfill отсутствует) и
  таблицы `thumbnail_assets`, `video_thumbnail_observations`,
  `video_feature_records`, `analysis_jobs`.
- `0013` (Stage 8.2): таблицы Budget Guard `stage8_budget_reservations` и
  `stage8_budget_events` с CHECK-ограничениями состояний и индексами. Данные
  Stage 1–7 и Stage 8.1 не изменяются.
- `downgrade 0013 → 0012` удаляет только объекты Stage 8.2; `downgrade
  0012 → 0011` удаляет только объекты Stage 8.1 и добавленные колонки.
  Данные Stage 1–7 сохраняются.
- `verify_stage6_backup` продолжает проверять backup-файлы схем `0009–0013`
  (для более старых версий ожидаемый набор таблиц/колонок учитывает версию).
- Рабочую БД и `.env` не трогай без резервной копии и отдельной необходимости;
  миграции/откаты проверяй на временной копии. Реальные платные AI-запросы,
  реальные YouTube API-запросы и реальные Telegram-сообщения в Stage 8 не
  выполняются.

## Архитектура Stage 8.1–8.2

```text
Collector (videos.list snippet)
  ├─ metadata snapshots (description/topic_categories)
  └─ url_observed thumbnail metadata (без скачивания изображений)
        │
        ▼
Stage8Scheduler.enqueue_for_video(...)
  ├─ analysis_jobs: thumbnail_fetch
  └─ analysis_jobs: extract_metadata_features
        │
        ▼
Stage8Worker (claim/lease/fencing token + heartbeat + bounded concurrency)
  ├─ BudgetGuard.reserve(...)  ──► stage8_budget_reservations/events
  ├─ ThumbnailFetchHandler ──► ThumbnailStore.observe(...)
  │      ├─ ThumbnailFetcher: allowlist, streaming limit, Pillow decode
  │      ├─ ThumbnailFileStore: content-addressed файл + SHA-256
  │      └─ enqueue extract_thumbnail_features
  ├─ MetadataFeatureHandler ──► FeatureExtractionService (metadata_text_stats)
  ├─ ThumbnailFeatureHandler ─► FeatureExtractionService
  │      ├─ image_perceptual_hash (dHash 8×8)
  │      └─ image_color_stats (RGB/luma/HSV статистики)
  ├─ FeatureStore.save_feature(...) ──► video_feature_records
  └─ BudgetGuard.commit(...) / release(...)
        │
        ▼
Stage8Worker.complete(...) / fail(...) с fencing token
```

Ни один из шагов не вызывает AI/vision API, Telegram или дополнительные
YouTube API-методы. Collector только сохраняет уже полученные из `videos.list`
`description`, `topicCategories` и `snippet.thumbnails` (URL + width/height).

### Исторические метаданные (8.1)

`Repository.upsert_video` пишет `description`/`topic_categories` в
`video_metadata_snapshots` только при изменении эффективных метаданных:

- отсутствующее поле (`None`) не затирает известное значение;
- пустой `topicCategories: []` не стирает ранее известный непустой список, но
  для нового/неизвестного видео фиксирует известную пустоту (`[]`, а не `NULL`);
- подтверждённый непустой список заменяет значение новой версией;
- исторические запросы с `as_of` фильтруют снимки по `captured_at <= as_of`;
  старые строки и отсутствующие поля — `NULL`/unknown, не выдуманные нули.

`url_observed` в `video_thumbnail_observations` пишется только для новых или
изменившихся вариантов URL-метаданных; бэкдейтированное наблюдение не
подавляется будущим наблюдением с тем же URL (история остаётся point-in-time).

### Thumbnail storage (8.1)

Классы: `discovery.vision.thumbnails` (`ThumbnailStore`, `ThumbnailFetcher`,
`ThumbnailFileStore`, `validate_thumbnail_url`),
`discovery.vision.images.inspect_image`.

Безопасность загрузки:

- только HTTPS и allowlist YouTube thumbnail hosts (`i.ytimg.com`,
  `img.youtube.com`, `i1.ytimg.com` … `i9.ytimg.com`);
- только путь `/vi/<video_id>/<name>.(jpg|jpeg|png|webp)` (также `vi_webp`,
  `an_webp`, `vi_live`), `<video_id>` совпадает с анализируемым видео;
  запрещены userinfo, нестандартные порты, фрагменты, whitespace/control
  characters, lookalike-домены, произвольные пути;
- редиректы не следуются автоматически: каждый `Location` повторно проверяется
  по allowlist, число редиректов ограничено;
- обязательный `Content-Type` (`image/jpeg`, `image/png`, `image/webp`) должен
  совпадать с фактическим форматом; SVG/GIF/анимированные/multi-frame
  отклоняются;
- лимит размера проверяется по `Content-Length` и фактическим streaming-read
  (не более `S8_THUMBNAIL_MAX_BYTES + 1` байт);
- Pillow 13.0.0 выполняет `verify()` (контейнер/CRC/chunk) и полный `load()`
  (декодирование пикселей); обрезанные/повреждённые файлы получают
  `invalid_image` и не сохраняются как asset;
- ширина/высота/число пикселей проверяются до декодирования; встроенные защиты
  Pillow (`MAX_IMAGE_PIXELS`, запрет `LOAD_TRUNCATED_IMAGES`) не отключаются,
  decompression bomb warning считается ошибкой; значения по умолчанию —
  4096×4096 и 4 000 000 пикселей;
- статусы ошибок: `blocked_url`, `missing`, `http_error`, `network_error`,
  `unsupported_mime`, `invalid_image`, `too_large`.

Content-addressed хранение:

- SHA-256 считается по фактическим байтам ответа;
- путь `<storage_dir>/<sha[0:2]>/<sha[2:4]>/<sha256>.<ext>`; внутри
  репозитория разрешены только `data/` или `media/` (внешняя директория тоже
  допустима); `data/thumbnails` и временные файлы игнорируются Git;
- запись атомарная (`.tmp` + `fsync` + `os.replace` + best-effort `fsync`
  каталога); проверка SHA-256 при чтении потоковая, без загрузки файла целиком
  в память;
- `thumbnail_assets` — уникальные активы; `video_thumbnail_observations` —
  неизменяемая история (`url_observed`, `available`, `not_modified`, ошибки);
  `source_url` — запрошенный URL, `final_url` — после проверенных редиректов;
- файл пишется до коммита метаданных; asset и observation коммитятся одной
  SQLite-транзакцией. Мутации файла и коммит сериализованы advisory lock-файлом
  рядом с каталогом хранения (`.thumbnails.lock`), чтобы `reconcile()` не удалил
  файл между проверкой и коммитом `observe()`. При падении между записью файла
  и коммитом остаётся инертный orphan-файл, который переиспользуется повтором
  или удаляется `reconcile()` после grace period;
- `304` принимается только после реально отправленного условного запроса
  (`If-None-Match`/`If-Modified-Since`) и повторной проверки файла/SHA-256;
  иначе это `http_error`/повторный unconditional GET, `not_modified` без
  подтверждённого asset не создаётся;
- повреждённый файл существующего asset не перезаписывается молча: он
  перемещается в `.quarantine/<timestamp>_<id>/...` с `reason.json`, после чего
  может быть восстановлен проверенными байтами.

### Feature storage (8.1)

`discovery.patterns.features.FeatureStore` хранит неизменяемые версионируемые
признаки:

- `feature_type`, `feature_version`, `algorithm_version`;
- `source_kind` (`thumbnail_asset`, `metadata_snapshot`, `video_snapshot`,
  `content_artifact`, `external`, `manual`), `source_ref`, `source_hash`;
- `thumbnail_asset_sha256` и `thumbnail_observation_id` (для
  `thumbnail_asset` обязательны; observation должен подтверждать тот же
  video/asset успешным статусом `available`/`not_modified`);
- `extracted_at`, `input_as_of`, `strict_as_of_eligible`, `confidence` (NULL
  или 0..1), `result`, `result_hash`, `provenance`.

Уникальность: `(video_id, feature_type, feature_version, algorithm_version,
source_hash)`. Повторное сохранение с тем же ключом и результатом идемпотентно;
другой результат для того же ключа — `FeatureConflictError` (нужно поднять
версию признака/алгоритма). Временные правила: `input_as_of <= extracted_at`;
для `thumbnail_asset` `input_as_of` не раньше первого успешного наблюдения
этого asset **для этого видео** и не позже `extracted_at`; `extracted_at` не
раньше связанного observation. Признаки с неизвестным временем источника
хранятся со `strict_as_of_eligible=False` и исключаются из всех `as_of`-
выборок (`extracted_at <= as_of` и `input_as_of <= as_of`).

### Analysis jobs (8.1)

`discovery.patterns.jobs.AnalysisJobStore` — durable очередь в SQLite:

- статусы: `pending`, `leased`, `completed`, `failed`, `cancelled`;
- `enqueue` идемпотентен по `dedupe_key` (UNIQUE); `claim(worker_id)` в
  `BEGIN IMMEDIATE` восстанавливает истёкшие lease, выбирает due-задачу по
  `priority` DESC, `created_at` ASC, `id` ASC и выдаёт новый `lease_token`
  (fencing token), увеличивая `attempts`;
- `renew_lease` / `complete` / `fail` требуют совпадения `worker_id` и
  `lease_token`; проверка выполняется и в Python, и в SQL `WHERE`
  (`status='leased'`, `lease_owner`, `lease_token`, `lease_expires_at > now`).
  Устаревший worker (включая тот же `worker_id` после перевладения) не может
  продлить lease, завершить или провалить новую попытку;
- `fail(..., retryable=True)` возвращает задачу в `pending` с exponential
  backoff (`base * 2^(attempts-1)`, ограничен `max`) до `max_attempts`;
  `retryable=False` сразу переводит в `failed`; после исчерпания попыток
  задача становится `failed` — бесконечного цикла нет;
- истёкший lease при recovery возвращается в `pending` (или `failed`, если
  попытки исчерпаны); `started_at` сохраняет первое время старта.

## Stage 8.2 — Feature Extraction

`discovery.patterns.extractors.FeatureExtractionService` реализует только
локальные, детерминированные, ресурсо-лёгкие и проверяемые алгоритмы. Все они
помечаются в `provenance` как `feature_class="factual"`,
`interpretation=None`; это фактические измерения входа, а не аналитические
ярлыки/гипотезы/оценки виральности.

| `feature_type` | Источник | Версия (по умолчанию) | Что измеряется |
|---|---|---|---|
| `image_perceptual_hash` | `thumbnail_asset` | `dhash64-v1` / `pillow-dhash-8x8-1.0` | 64-битный dHash 8×8 (градиенты соседних пикселей после `L` + resize 9×8 LANCZOS), hex 16 символов |
| `image_color_stats` | `thumbnail_asset` | `color-stats-v1` / `pillow-colorstats-1.0` | ширина/высота/aspect, mean/std RGB, mean/std luma, mean/std HSV-насыщенности (округление 6 знаков) |
| `metadata_text_stats` | `metadata_snapshot` | `text-stats-v1` / `unicode-text-stats-1.0` | char/word/line counts заголовка и описания, количество tags и topic_categories; `NULL` сохраняется как `null`, пустая строка — как 0 |

- Перед извлечением thumbnail asset проверяется наличие файла, SHA-256,
  соответствие `byte_size`/MIME/format/width/height метаданным и полная
  декодируемость через `inspect_image`; отсутствие/повреждение даёт
  `AssetIntegrityError` (retryable, код причины), признаки не пишутся.
- Отсутствие доступного источника (нет `available`/`not_modified` observation
  или нет metadata snapshot на момент `extracted_at`) возвращает
  `ExtractionOutcome(status="skipped_missing_source")`; выдуманных признаков и
  записей не создаётся.
- `metadata_text_stats` использует только metadata snapshot с
  `captured_at <= extracted_at`; `input_as_of = captured_at`,
  `source_hash` — SHA-256 канонического JSON фактического содержимого полей.
- `image_*` используют конкретное доступное наблюдение на момент
  `extracted_at`; `source_hash = asset_sha256`, `input_as_of` определяется
  первым успешным наблюдением этого asset для видео.
- `provenance` содержит версии, параметры, `pillow_version`, id наблюдения/
  snapshot, `feature_class` и отметку статуса vision-адаптера.
- Повторное извлечение идемпотентно. После изменения
  `feature_version`/`algorithm_version` создаются новые строки (старые
  сохраняются), `ExtractionVersions.feature_set_key()` меняется и может
  использоваться в dedupe key задач.
- Тяжёлый/GPU/внешний vision-адаптер выключен по умолчанию
  (`S8_VISION_ADAPTER_ENABLED=false`, `DisabledVisionAdapter`). Если адаптер
  включён конфигурацией, но недоступен, извлечение продолжается локальными
  детерминированными признаками (`unavailable_fallback`/`disabled_fallback`);
  фиктивных результатов адаптера не сохраняется. Платные вызовы по умолчанию
  запрещены также Budget Guard (`vision_calls=0`, `paid_cost_micros=0`).

## Stage 8.2 — Background Worker

`discovery.patterns.worker.Stage8Worker` и
`discovery.patterns.handlers` (`build_default_handlers`).

Встроенные типы задач:

- `thumbnail_fetch` — payload `video_id`, `variant` (по умолчанию `maxres`),
  опционально `source_url`, `url_observation_id`, `run_id`, `observed_at`.
  Вызывает `ThumbnailStore.observe`; при `available`/`not_modified`
  автоматически ставит `extract_thumbnail_features`. `missing`/`network_error`/
  `http_error` retryable; `blocked_url`/`too_large`/`unsupported_mime`/
  `invalid_image` — non-retryable;
- `extract_thumbnail_features` — payload `video_id`, опционально
  `observation_id`, `variant`, `extracted_at`;
- `extract_metadata_features` — payload `video_id`, опционально
  `snapshot_id`, `extracted_at`.

Поведение:

- claim/lease/fencing token — через `AnalysisJobStore`; heartbeat-поток
  периодически продлевает и lease задачи, и TTL резерва Budget Guard
  (`heartbeat_interval` = `S8_WORKER_HEARTBEAT_SECONDS` или
  `min(lease, reservation_ttl)/3`, не более 60 секунд);
- перед выполнением handler резервирует ресурсы в Budget Guard
  (`job:<id>:<lease_token>`); при успехе фактические расходы коммитятся, при
  ошибке/отмене резерв освобождается; при отказе бюджета задача падает
  retryable и журналируется `denied` (с ограничением `max_attempts`);
- перед коммитом расхода worker проверяет, что его fencing token всё ещё
  активен; устаревший worker не может списать бюджет или завершить новую
  попытку;
- Параллелизм ограничен (`S8_WORKER_MAX_CONCURRENCY`, 1–16): внутренние
  потоки обрабатывают не более N задач одновременно; claim атомарен, одна
  задача не обрабатывается дважды;
- graceful stop: `request_stop()` (или Ctrl+C в CLI) прекращает выдачу новых
  задач, дожидается завершения in-flight задач и не теряет целостность; задача
  остаётся leased/pending до корректного завершения/восстановления;
- recovery зависших lease происходит при следующем claim; зависшая задача
  возвращается в очередь (или `failed` после исчерпания попыток);
- неожиданные исключения ограничены `max_attempts`, ошибки классифицируются в
  `last_error`; неизвестные типы задач не забираются worker'ом по умолчанию;
- worker не импортирует и не блокирует `MonitorRuntime`, не запускает
  Telegram-уведомления и не запускается автоматически.

## Stage 8.2 — Persistent Budget Guard

`discovery.patterns.budget.BudgetGuard` хранит состояние в
`stage8_budget_reservations` и `stage8_budget_events`.

Ресурсы (целые единицы, дневной период UTC `YYYY-MM-DD`):
`tasks`, `image_fetches`, `image_decodes`, `vision_calls`,
`paid_cost_micros`. Лимиты по умолчанию:

| Ресурс | Лимит/сутки |
|---|---:|
| `tasks` | 1000 |
| `image_fetches` | 500 |
| `image_decodes` | 1000 |
| `vision_calls` | 0 |
| `paid_cost_micros` | 0 |

Все лимиты настраиваются `S8_BUDGET_MAX_*_PER_DAY`. Нулевые `vision_calls` и
`paid_cost_micros` означают, что любые платные/внешние vision/AI операции
отклоняются по умолчанию.

Разделение состояния:

- `consumed` — фактические расходы (`committed`/`consumed` записи);
- `active_reserved` — живые непросроченные резервы;
- `expired_reserved` — просроченные резервы (отчёт/аудит, не уменьшают остаток
  и не считаются активными);
- `available = limit - consumed - active_reserved`.

Операции:

- `reserve(key, resources, job_id=..., lease_token=..., ttl_seconds=...)` —
  атомарная проверка остатка и создание `active` резерва; повтор того же
  ключа/параметров идемпотентен, конфликт параметров — `BudgetConflictError`;
  отказ (`BudgetExceeded`) не создаёт резерв, но пишет событие `denied` с
  причиной/остатками;
- `commit(key, actual_resources=..., lease_token=...)` — перевод в
  `committed` с фактическим расходом (можно меньше резерва; разница
  освобождается; больше резерва запрещено); повтор идемпотентен; повторное
  списание невозможно;
- `release(key, reason=..., lease_token=...)` — освобождение активного резерва;
  повтор и `expired` идемпотентны; `committed` освободить нельзя;
- `renew(key, ttl_seconds=..., lease_token=...)` — продление активного резерва;
  просроченный/неактивный резерв не продлевается;
- `consume(key, resources, ...)` — атомарная запись уже понесённого фактического
  расхода с идемпотентностью по ключу;
- `expire_reservations()` / ленивое истечение при каждой операции; истечение
  пишет событие `expired`;
- `status()` возвращает `limits`, `consumed`, `active_reserved`,
  `expired_reserved`, `available`, `reservation_counts`;
- `list_reservations`, `list_events` и CLI `stage8 budget` дают прозрачный
  журнал решений (`reserved`, `denied`, `committed`, `released`, `expired`,
  `renewed`, `consumed`).

Все мутации выполняются в `BEGIN IMMEDIATE` на отдельном соединении, поэтому
конкурентные worker'ы не могут переподписаться на один остаток или дважды
списать один резерв. Привязка к `lease_token` (если задана при резерве)
защищает от операций устаревшего worker'а.

## Интеграция

`Stage8Scheduler` (`discovery.patterns.pipeline`) связывает уже собранные данные
Collector с очередью: `enqueue_for_video(video_id, variants=("maxres",),
priority=...)` находит последние `url_observed` наблюдения и metadata snapshot
и ставит `thumbnail_fetch` + `extract_metadata_features` (идемпотентно по
dedupe key). `thumbnail_fetch` после успешной загрузки сам ставит
`extract_thumbnail_features`.

Проверенная цепочка:
`Collector → URL/метаданные в SQLite → Stage8Scheduler → analysis_jobs →
Stage8Worker → ThumbnailStore/FeatureExtractionService → video_feature_records`
с резервированием/списанием в Budget Guard на каждом шаге. Worker и CLI Stage 8
не вызывают YouTube API, платные AI/vision API и Telegram; Collector не делает
дополнительных запросов.

## Конфигурация (`S8_*`)

Значения читаются из process environment и `.env` (`.env` не изменяется
кодом); все лимиты/таймауты валидируются Pydantic.

| Переменная | По умолчанию | Назначение |
|---|---:|---|
| `S8_THUMBNAIL_STORAGE_DIR` | `data/thumbnails` | каталог файлов; внутри репозитория только `data/` или `media/` |
| `S8_THUMBNAIL_MAX_BYTES` | `2097152` | максимум байт одного изображения |
| `S8_THUMBNAIL_MAX_WIDTH` / `MAX_HEIGHT` | `4096` | максимум сторон (≤8192) |
| `S8_THUMBNAIL_MAX_PIXELS` | `4000000` | максимум пикселей (≤16000000) |
| `S8_THUMBNAIL_TIMEOUT_SECONDS` | `10` | HTTP timeout |
| `S8_THUMBNAIL_MAX_REDIRECTS` | `3` | максимум проверяемых редиректов |
| `S8_JOB_LEASE_SECONDS` | `300` | lease задачи |
| `S8_JOB_MAX_ATTEMPTS` | `3` | максимум попыток |
| `S8_JOB_RETRY_BASE_SECONDS` | `60` | base backoff |
| `S8_JOB_RETRY_MAX_SECONDS` | `3600` | предел backoff |
| `S8_WORKER_ENABLED` | `false` | разрешение CLI-запуска worker; автоматически не запускается |
| `S8_WORKER_POLL_INTERVAL_SECONDS` | `1.0` | пауза при отсутствии задач |
| `S8_WORKER_MAX_CONCURRENCY` | `1` | одновременные задачи (1–16) |
| `S8_WORKER_HEARTBEAT_SECONDS` | `null` | период heartbeat; по умолчанию `min(lease, reservation_ttl)/3` (≤60s) |
| `S8_BUDGET_MAX_TASKS_PER_DAY` | `1000` | лимит задач/сутки UTC |
| `S8_BUDGET_MAX_IMAGE_FETCHES_PER_DAY` | `500` | лимит загрузок изображений |
| `S8_BUDGET_MAX_IMAGE_DECODES_PER_DAY` | `1000` | лимит декодирований изображений |
| `S8_BUDGET_MAX_VISION_CALLS_PER_DAY` | `0` | внешние/тяжёлые vision вызовы (0 = запрещены) |
| `S8_BUDGET_MAX_PAID_COST_MICROS_PER_DAY` | `0` | платные расходы в микроединицах (0 = запрещены) |
| `S8_BUDGET_RESERVATION_TTL_SECONDS` | `600` | TTL резерва |
| `S8_VISION_ADAPTER_ENABLED` | `false` | опциональный тяжёлый адаптер (в 8.2 не реализован) |

## Запуск, остановка и диагностика

```powershell
# Показать безопасную конфигурацию без БД/сети
.\.venv\Scripts\python.exe main.py stage8 config
# Поставить задачи для уже собранного видео (dry local, без сети/API)
.\.venv\Scripts\python.exe main.py stage8 enqueue VIDEO_ID --variant maxres
# Статус очереди и бюджета
.\.venv\Scripts\python.exe main.py stage8 status
.\.venv\Scripts\python.exe main.py stage8 budget --events 20
# Worker запускается только при явном включении
$env:S8_WORKER_ENABLED = "true"
.\.venv\Scripts\python.exe main.py stage8 worker --once
.\.venv\Scripts\python.exe main.py stage8 worker --max-jobs 100
# Ctrl+C останавливает выдачу новых задач и завершает текущую
```

- Worker не стартует из `migrate`, `discover`, `refresh`, `run`, `monitor` или
  при импорте модуля; без `S8_WORKER_ENABLED=true` CLI возвращает код 2 и не
  создаёт БД.
- `--once` обрабатывает не более одной задачи; `--max-jobs N` ограничивает
  число обработанных задач; `--concurrency`, `--poll-interval`, `--worker-id`
  переопределяют параметры на запуск.
- Диагностика: `stage8 status` (счётчики `pending`/`leased`/`completed`/
  `failed`/`cancelled` и бюджет), `stage8 budget --events N` (журнал решений,
  включая `denied`/`expired`), `analysis_jobs.last_error`, `stage8
  reconcile-thumbnails` (dry-run по умолчанию). Секреты/`.env` в вывод не
  попадают.

## Обслуживание thumbnail storage и восстановление после отказов

```python
from discovery.patterns.config import Stage8Config
from discovery.database import Database
from discovery.vision.thumbnails import ThumbnailStore

with Database("sqlite:///data/discovery.db") as db:
    store = ThumbnailStore(db, Stage8Config())
    report = store.reconcile(dry_run=True, min_age_seconds=3600)
    # после проверки отчёта:
    applied = store.reconcile(dry_run=False, min_age_seconds=3600)
```

CLI: `python main.py stage8 reconcile-thumbnails` (dry-run),
`python main.py stage8 reconcile-thumbnails --apply`.

- По умолчанию `dry_run=True`: только отчёт, ничего не удаляется.
- `dry_run=False`: повреждённые файлы referenced-asset перемещаются в
  `.quarantine/...` с `reason.json` (никогда не перезаписываются молча);
  orphan-asset без observation/feature старше grace period удаляется вместе с
  файлом; orphan-файлы и `.tmp` старше grace period удаляются; свежие файлы
  сохраняются для in-flight записей; quarantined-копии не трогаются.
- Метаданные asset-строки не удаляются, если на них ссылаются observation/
  feature (FK `RESTRICT`); история observation неизменяема.
- Восстановление: после quarantine/пропажи файла создай/повтори
  `thumbnail_fetch` (новый dedupe key при необходимости) — `ThumbnailStore`
  обнаружит непригодный asset, выполнит unconditional GET и запишет
  проверенные байты; затем перезапусти feature extraction. Повреждённый asset
  даёт retryable ошибку handler'а и не оставляет фиктивных признаков.
- Падение worker'а/процесса: истёкший lease восстанавливается при следующем
  claim; старый worker не может завершить/продлить новую попытку или списать
  бюджет из-за fencing token. После перезапуска используй те же БД/каталог
  хранения; завершённые задачи и фактические расходы сохраняются, повторный
  вызыватель с тем же dedupe key не создаёт дубль.
- Истечение резерва бюджета: резерв переходит в `expired`, не уменьшает
  доступный остаток и виден в журнале; повторная задача создаёт новый резерв
  с новым `lease_token`. Повреждённый/незавершённый orphan-файл безопасно
  переиспользуется повтором или очищается reconcile после grace period.
- При исчерпании дневного лимита `BudgetExceeded`/`denied` не создаёт
  фиктивных результатов; задачи переводятся в retryable/failed согласно
  `max_attempts`; лимиты можно осознанно поднять в `S8_*` на следующий UTC-день
  или изменить конфигурацию.

## Ограничения Stage 8.1–8.2

- Не реализованы OCR, embeddings, тяжёлые vision/GPU модели, кластеризация,
  поиск вирусных паттернов, сравнение с контрпримерами, гипотезы и
  аналитические оценки; признаки носят фактический характер.
- `dHash`/цветовые статистики зависят от версии Pillow/параметров; версия
  библиотеки и алгоритма фиксируются в provenance, а при изменении алгоритма
  нужно поднять `feature_version`/`algorithm_version` (старые строки
  сохраняются).
- Budget Guard считает лимиты по UTC-дням; запросы `vision_calls` и
  `paid_cost_micros` по умолчанию всегда запрещены. Это локальный SQLite-
  guard, не распределённый биллинг.
- Worker — локальный CLI-процесс с потоками (не daemon/OS-сервис); внешний
  планировщик не реализован. Он не интегрирован в `MonitorRuntime` и не
  генерирует Telegram-уведомления.
- Загрузка изображений выполняется только явным вызовом
  `ThumbnailStore.observe`/worker-задачей; Collector сам изображения не
  скачивает. Реальные YouTube/AI/Telegram запросы в тестах и аудите не
  выполняются.
- Следующий логический этап — Stage 8.3: сравнение успешных видео с
  контрпримерами и формирование обоснованных гипотез на основе накопленных
  фактических признаков (в рамках этой миссии не реализуется).
