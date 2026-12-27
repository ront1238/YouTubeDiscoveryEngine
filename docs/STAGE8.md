# Stage 8.1 — Data Foundation для Viral Pattern Intelligence

Stage 8.1 добавляет только слой хранения и базовые операции. Он не реализует OCR,
embeddings, визуальные модели, кластеризацию, гипотезы, worker-процессы, новые
Telegram-уведомления и не подключается к `MonitorRuntime`.

## Миграция

```powershell
.\.venv\Scripts\python.exe main.py ai backup --kind database --output data\backups\pre_0012.sqlite
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic current      # 0012 (head)
.\.venv\Scripts\python.exe -m alembic check
```

- `0012` добавляет nullable `video_metadata_snapshots.description` и
  `topic_categories`; старые строки не получают выдуманных значений.
- Новые таблицы: `thumbnail_assets`, `video_thumbnail_observations`,
  `video_feature_records`, `analysis_jobs`. В `analysis_jobs` есть
  `lease_token` (fencing token), в `video_thumbnail_observations` — `final_url`,
  в `video_feature_records` — `thumbnail_observation_id` и
  `strict_as_of_eligible`.
- `downgrade 0012 → 0011` удаляет только объекты Stage 8.1 и добавленные колонки;
  таблицы и данные Stage 1–7 сохраняются.
- Старые backup-файлы схем `0009–0011` продолжают проверяться
  `verify_stage6_backup`; backup схемы `0012` также поддерживается.

## Исторические метаданные

`Collector` уже запрашивает `snippet` в существующем `videos.list`. Парсер теперь
сохраняет `snippet.thumbnails` (вариант, URL, width/height) в `VideoData.thumbnail_urls`,
но не скачивает изображения. `Repository.upsert_video`:

- пишет `description`/`topic_categories` в `video_metadata_snapshots` только при
  изменении эффективных метаданных;
- пишет `url_observed` в `video_thumbnail_observations` только для новых или
  изменившихся вариантов URL-метаданных;
- не удаляет известные значения при отсутствии полей в неполном ответе API;
- различает для `topic_categories` три состояния: поле отсутствует (`None`,
  сохраняется известное значение), присутствует пустым (`()` — не стирает ранее
  известный непустой список, но фиксирует известную пустоту, если значения не было),
  присутствует с данными (подтверждённая замена);
- не делает дополнительных запросов к YouTube и не меняет квоту.

Исторический запрос `as_of` должен фильтровать snapshots по `captured_at <= as_of`;
старые записи и отсутствующие поля трактуются как `NULL`/unknown.

## Thumbnail storage

Классы и функции: `discovery.vision.thumbnails` (`ThumbnailStore`,
`ThumbnailFetcher`, `ThumbnailFileStore`, `validate_thumbnail_url`).

### Безопасность загрузки

- Только HTTPS, только хосты `i.ytimg.com`, `img.youtube.com`, `i1.ytimg.com` …
  `i9.ytimg.com`.
- Путь только вида `/vi/<video_id>/<name>.(jpg|jpeg|png|webp)` (также `vi_webp`,
  `an_webp`, `vi_live`); `<video_id>` обязан совпадать с анализируемым видео.
- Запрещены userinfo, нестандартные порты, фрагменты, whitespace/control characters,
  lookalike-домены и произвольные пути.
- Редиректы не выполняются автоматически: каждый `Location` повторно проверяется по
  allowlist, лимит редиректов настраивается.
- `Content-Type` обязателен и должен быть `image/jpeg`, `image/png` или `image/webp`;
  фактический формат, сигнатура, chunk’и и данные полностью проверяются через
  **Pillow 13.0.0**. SVG/GIF, анимированные и multi-frame файлы отклоняются.
- Размер ограничен дважды: по `Content-Length` (если есть) и фактическим чтением
  streaming-ответа (не более `S8_THUMBNAIL_MAX_BYTES + 1` байт).
- Изображение дважды открывается Pillow: `verify()` проверяет целостность контейнера
  (CRC/chunk’и), затем свежий `load()` полностью декодирует пиксели. Файл без scan
  data, IDAT, image bitstream или с повреждёнными/обрезанными данными получает
  `invalid_image` и не сохраняется как asset.
- До декодирования проверяются ширина, высота и число пикселей. Встроенные защиты
  Pillow (`Image.MAX_IMAGE_PIXELS`, запрет `LOAD_TRUNCATED_IMAGES`) не отключаются;
  предупреждение Pillow о decompression bomb escalate-ится в ошибку. По умолчанию
  допустимо не более 4096×4096 и 4 000 000 пикселей (верхняя граница конфигурации —
  16 000 000).
- Ошибки классифицируются: `blocked_url`, `missing`, `http_error`, `network_error`,
  `unsupported_mime`, `invalid_image`, `too_large`. При любой ошибке asset не
  создаётся, а наблюдение с причиной сохраняется.

### Content-addressed хранение

- SHA-256 считается по фактическим байтам ответа.
- Файл: `<storage_dir>/<sha[0:2]>/<sha[2:4]>/<sha256>.<ext>`.
- Запись атомарная (временный файл в `.tmp` + `fsync` + `os.replace` + best-effort
  `fsync` каталога); один и тот же файл хранится один раз, независимо от URL и
  числа видео.
- Бинарные данные не попадают в SQLite; в БД хранятся только метаданные и ссылки.
- `thumbnail_assets` — уникальные активы; `video_thumbnail_observations` — неизменяемая
  история: `url_observed`, `available`, `not_modified` или ошибка. `source_url`
  хранит запрошенный URL, `final_url` — фактический URL после проверенных редиректов.
- Asset-строка и observation фиксируются **одной SQLite-транзакцией** после записи
  проверенного файла. Падение до коммита оставляет только инертный content-addressed
  файл (или `.tmp`), который повторный `observe()` переиспользует/перезапишет, а
  `reconcile()` сможет безопасно удалить после grace period.
- Повреждённый существующий файл не перезаписывается молча: он переносится в
  `.quarantine/<timestamp>_<id>/...` с `reason.json`, после чего валидные байты
  записываются заново и создаётся корректная observation.
- `ThumbnailStore.reconcile(dry_run=True|False, min_age_seconds=3600)` обнаруживает и
  (при `dry_run=False`) устраняет orphan-файлы, `.tmp`, asset без observation/feature
  и сообщает об observation с отсутствующим/повреждённым файлом. Файлы моложе grace
  period и строки, на которые есть ссылки, не удаляются; история observation не
  переписывается. По умолчанию выполняется только отчёт (`dry_run=True`).

### URL, время и содержимое

- Изменение URL не доказывает изменение изображения: новый URL с теми же байтами
  переиспользует существующий asset (новая observation ссылается на тот же SHA-256).
- Неизменный URL не гарантирует неизменное содержимое: каждый `200 OK` заново
  хешируется; изменившиеся байты создают новый asset и новую observation.
- Условные заголовки `ETag`/`Last-Modified` отправляются только при наличии
  предыдущего наблюдения с тем же запрошенным URL, **не позднее текущего времени**,
  и только если файл предыдущего asset существует и прошёл проверку SHA-256.
- `304 Not Modified` принимается только если реально отправлялся
  `If-None-Match` или `If-Modified-Since`, а предыдущий asset повторно подтверждён
  после ответа. `304` без условных заголовков — `http_error`. Если файл исчез или
  повреждён, выполняется безусловная повторная загрузка; `not_modified` без
  подтверждённого asset не создаётся.
- `as_of`-выборки по наблюдениям используют `observed_at <= as_of`; байты доступны
  только для asset, на который ссылается наблюдение.

### Пример использования

```python
from discovery.database import Database
from discovery.patterns.config import Stage8Config
from discovery.vision.thumbnails import ThumbnailStore

config = Stage8Config()  # по умолчанию data/thumbnails, лимит 2 MiB
with Database("sqlite:///data/discovery.db") as db:
    store = ThumbnailStore(db, config)
    # Только явный вызов для конкретного видео; массового обхода нет.
    observation = store.observe(
        "VIDEO_ID",
        "https://i.ytimg.com/vi/VIDEO_ID/maxresdefault.jpg",
        variant="maxres",
    )
```

## Feature storage

`discovery.patterns.features.FeatureStore` сохраняет результаты будущих алгоритмов:

- `feature_type`, `feature_version`, `algorithm_version`;
- `source_kind` (`thumbnail_asset`, `metadata_snapshot`, `video_snapshot`,
  `content_artifact`, `external`, `manual`), `source_ref`, `source_hash`;
- `thumbnail_asset_sha256` (обязателен и только для `thumbnail_asset`);
- `thumbnail_observation_id` (обязателен для `thumbnail_asset`; ссылка на успешное
  наблюдение того же видео/asset);
- `extracted_at`, `input_as_of`, `strict_as_of_eligible`, `confidence` (NULL или 0…1),
  `result`, `result_hash`, `provenance`.

Ключ дедупликации: `(video_id, feature_type, feature_version, algorithm_version,
source_hash)`. Повторное сохранение с тем же ключом и тем же результатом возвращает
существующую строку; с другим результатом — `FeatureConflictError` (нужно поднять
версию). Старые версии не перезаписываются.

Временная согласованность:

- `input_as_of` не может быть позже `extracted_at`;
- для `thumbnail_asset` `input_as_of` обязателен или по умолчанию берётся время
  первого успешного наблюдения asset; он не может быть раньше первого наблюдения и
  позже извлечения признака; `extracted_at` не может быть раньше связанного
  наблюдения;
- для других источников при неизвестном `input_as_of` запись сохраняется с
  `strict_as_of_eligible=False`: она доступна в обычных запросах, но исключается из
  всех `as_of`-выборок. `as_of` также требует `extracted_at <= as_of` и
  `input_as_of <= as_of`.

## Analysis jobs

`discovery.patterns.jobs.AnalysisJobStore` — хранилище и базовые операции очереди.

Статусы: `pending`, `leased`, `completed`, `failed`, `cancelled`. Поля: `job_type`,
`dedupe_key` (UNIQUE), `payload`, `priority`, `attempts`, `max_attempts`, `created_at`,
`updated_at`, `started_at`, `finished_at`, `next_attempt_at`, `lease_owner`,
`lease_token`, `lease_expires_at`, `last_error`.

- `enqueue(...)` идемпотентен по `dedupe_key`: существующая задача возвращается с
  `created=False`.
- `claim(worker_id)` в `BEGIN IMMEDIATE` сначала восстанавливает истёкшие lease, затем
  захватывает одну due-задачу с максимальным `priority` (далее по `created_at`, `id`).
  Попытка увеличивается при захвате, `started_at` фиксируется один раз. Каждая выдача
  получает новый случайный `lease_token` (fencing token).
- `renew_lease/complete/fail` требуют `lease_token=...` конкретной выдачи этого же
  worker. Просроченный, чужой lease или устаревший/неверный токен отклоняется
  `JobLeaseError`. Даже если тот же `worker_id` повторно получил задачу после
  истечения lease, старое выполнение с прежним токеном не может её изменить.
- Токен очищается при recovery, retry, completion, failure и cancellation.
- `fail(..., retryable=True, lease_token=...)` возвращает задачу в `pending` с backoff
  до исчерпания `max_attempts`; затем или при `retryable=False` — `failed`.
- После аварийного завершения истёкший lease возвращает задачу в очередь (или в
  `failed`, если попытки исчерпаны); повторный захват невозможен двумя worker.
- Worker-процесс, фоновый цикл и интеграция с `MonitorRuntime` не реализованы.

## Конфигурация

Переменные окружения с префиксом `S8_` (в `.env` по умолчанию отсутствуют, менять
`.env` не требуется):

| Переменная | По умолчанию | Назначение |
|---|---:|---|
| `S8_THUMBNAIL_STORAGE_DIR` | `data/thumbnails` | локальный каталог файлов; внутри репозитория разрешён только под `data/` или `media/` |
| `S8_THUMBNAIL_MAX_BYTES` | `2097152` | максимальный размер ответа |
| `S8_THUMBNAIL_MAX_WIDTH` / `MAX_HEIGHT` | `4096` | лимит размеров (максимум `8192`) |
| `S8_THUMBNAIL_MAX_PIXELS` | `4000000` | лимит числа пикселей (максимум `16000000`) |
| `S8_THUMBNAIL_TIMEOUT_SECONDS` | `10` | HTTP timeout |
| `S8_THUMBNAIL_MAX_REDIRECTS` | `3` | число проверяемых редиректов |
| `S8_JOB_LEASE_SECONDS` | `300` | срок lease по умолчанию |
| `S8_JOB_MAX_ATTEMPTS` | `3` | максимум попыток |
| `S8_JOB_RETRY_BASE_SECONDS` | `60` | база backoff |
| `S8_JOB_RETRY_MAX_SECONDS` | `3600` | предел backoff |

## Ограничения Stage 8.1

- Алгоритмы OCR, pHash, image/text embeddings, визуальных категорий, описаний
  изображений и транскриптов не реализованы.
- Нет автоматической загрузки превью, в том числе массовой; Collector не скачивает
  изображения, видео или аудио.
- Нет worker-процесса, планировщика задач, интеграции с мониторингом и новых
  уведомлений.
- Нет UI/CLI для управления очередью и хранилищем (доступ через Python API).
- Старые записи `video_metadata_snapshots` не получают восстановленных description/
  topic_categories; thumbnail-версии до первого наблюдения неизвестны.
- Библиотека Pillow 13.0.0 является обязательной runtime-зависимостью для полной
  проверки декодируемости JPEG/PNG/WebP; она не является AI/vision-моделью.
- `reconcile()` и quarantine-манифесты доступны только через Python API; CLI/UI для
  обслуживания хранилища пока нет. Автоматический периодический reconcile не
  запускается.
- Grace period reconciliation опирается на `mtime` файлов и `created_at` asset; при
  сильном расхождении системных часов файлы могут считаться более «молодыми» и
  сохраняться до следующего запуска.
