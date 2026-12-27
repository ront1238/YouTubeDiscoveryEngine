# YouTube Discovery Engine — этапы 1–7 + Stage 8.1–8.2

Локальное Python-приложение для сбора публичных данных YouTube через YouTube Data API v3,
накопления истории статистики в SQLite, расчёта динамики роста видео, обнаружения
формирующихся тематических трендов, оценки перспективности входа в контентные
направления, AI Analyst анализа и непрерывного локального мониторинга с Telegram-алертами.

Текущее состояние: Stages 1–7, Stage 8.1 (Data Foundation) и Stage 8.2
(Feature Extraction, Background Worker, Budget Guard) реализованы. Схема БД —
Alembic `0013` (head). Stage 8 добавляет фундамент для будущего Viral Pattern
Intelligence: исторические description/topicCategories, локальное
content-addressed хранилище превью, версионируемые фактические признаки,
очередь analysis jobs, durable worker и persistent Budget Guard. Система пока **не
обнаруживает вирусные паттерны**: OCR, embeddings, тяжёлые vision-модели,
кластеризация, гипотезы и аналитические интерпретации не реализованы (Stage 8.3+).
Worker не запускается автоматически (`S8_WORKER_ENABLED=false`), не подключён к
`MonitorRuntime` и не создаёт Telegram-уведомлений.
AI Analyst
работает детерминированно без AI-ключей и может быть дополнительно подключён к
OpenAI-compatible или локальному провайдеру через явную конфигурацию окружения. AI
отключён по умолчанию, платные запросы автоматически не выполняются. `python main.py
monitor` запускает непрерывный локальный мониторинг с Telegram-ботом (`/start`, `/stop`,
`/status`, `/help`, `/last`, `/stats`); всё хранение и вычисления остаются на компьютере
пользователя. Web Dashboard и автоматический scheduler не реализованы.

> `rapid_growth` / `accelerating` / `outlier`, `Trend Score`, `Opportunity Score`,
> `Priority Score` и Telegram-алерты — разные отдельные сигналы; ни один из них не
> является прогнозом виральности, дохода или вероятностью успеха.

## Возможности

### Collector (этап 2, сохранён)

- Поисковые профили в БД (`search_queries`), управление через CLI: фраза, язык, регион,
  период публикации, порядок, категория, тип контента, активность.
- Пагинация `search.list` через `nextPageToken`, лимит страниц, защита от повторного токена.
- Один `video_id` получает детали не более одного раза за запуск; все находки по разным
  запросам сохраняются в `video_search_hits`.
- Пакетные `videos.list` / `channels.list` по 50 ID.
- Сохраняются `duration`/`duration_seconds`, `default_language`, `default_audio_language`,
  `category_id`, `live_broadcast_content`, `definition`, `has_captions`,
  `licensed_content`, `embeddable`, `tags`, `topic_categories`, `format`,
  `format_is_estimate`.
- Эвристический формат: `short_candidate`, `long_form`, `unknown`.
- Надёжный API-клиент: bounded retry с exponential backoff, 429/5xx/сеть/некорректный JSON,
  классификация ошибок, немедленная остановка при `quotaExceeded`/неверном ключе.
- Предварительный локальный учёт квот: отдельно `search.list` и общий бюджет
  `videos.list` + `channels.list`, счётчики в `collection_runs`.
- Независимое обновление отслеживаемых каналов (`channels`); `refresh` обновляет каналы
  и известные видео; частично неудачные запуски получают статус `partial`.
- API-ключ редактируется в ошибках, результатах, БД, CLI и `repr` клиента.

### Analytics Engine (этап 3)

- Velocity по фактическим интервалам между snapshots: прирост, просмотры в час/сутки,
  средняя скорость за период, окна `1h`, `6h`, `24h`, `7d`, изменение скорости.
- Acceleration по трём последним наблюдениям: изменение velocity, относительное изменение,
  ускорение по времени и направление `accelerating` / `stable` / `decelerating` / `unknown`.
- Channel Baseline по сопоставимым публикациям: медианы просмотров и просмотров в сутки,
  MAD, логарифмические значения, возраст публикаций, размер выборки, отдельно по форматам.
- Outlier Score относительно других публикаций того же канала и формата (leave-one-out),
  робастный z-score на `log10(views_per_day + 1)` с медианой и MAD.
- Data Confidence 0–1: количество наблюдений, временной охват, свежесть, полнота,
  аномалии счётчиков; коды причин недостаточности.
- Viral Detection: `rapid_growth`, `accelerating`, `outlier`, `insufficient_data`.
- Все расчёты сохраняются в `analytics_runs`, `video_metrics`, `channel_baselines`;
  сырые snapshots не перезаписываются.
- История метаданных видео (`video_metadata_snapshots`): `format`, языки, длительность,
  `category_id`, `title`, `tags`, `channel_id`. Новая версия пишется только при изменении
  эффективных метаданных.
- `as_of`-расчёты используют последнюю версию метаданных с `captured_at <= as_of` и
  не видят будущих snapshots или будущих метаданных; `report` и `analytics` работают
  без API-ключа.

### Trend Discovery Engine (этап 4)

- Тематические группы по метаданным: нормализованные заголовки, ключевые слова и фразы,
  нормализованные теги, категория, формат, язык, длительность; защита от групп по одному
  общему слову; минимум видео и независимых каналов.
- Оконные метрики `24h`, `7d`, `30d`: текущее окно против предыдущего равного окна —
  публикации, скорость публикаций, уникальные/новые каналы, концентрация каналов,
  медиана просмотров в сутки, медиана velocity, high-velocity/high-acceleration/outlier
  счётчики, распределения по форматам и языкам.
- Channel Spread, Outlier Density, Recency, Content Growth, View Growth, Data Confidence.
- Trend Score 0–100: взвешенная сумма нормализованных компонентов 0–100; отсутствующие
  необязательные компоненты исключаются с перенормировкой весов, а не заменяются нулём;
  обязательные компоненты при недостатке данных дают `trend_score = NULL` и статус
  `insufficient_data`.
- Статусы: `emerging`, `growing`, `established`, `declining`, `insufficient_data`.
- Хранение: `trend_runs`, `trends`, `trend_group_videos`, `trend_score_history`;
  идемпотентный `run_key` по `as_of`, параметрам и input-fingerprint.
- CLI `trends`: список, фильтры status/language/format, сортировка, детали трейда с
  видео, каналами, компонентами, окнами и историей Trend Score. Работает без API-ключа.

### Opportunity Engine (этап 5)

- Отдельная `OpportunityConfig`: все веса, пороги категорий, confidence caps, пороги
  классификации каналов и масштабы сигналов настраиваются и сохраняются в
  `opportunity_runs.parameters`.
- Opportunity Score 0–100: `trend_momentum` (20%), `competition_level` (20%),
  `newcomer_success` (20%), `entry_accessibility` (15%), `market_stability` (10%),
  `data_confidence` (15%). Отсутствующие необязательные компоненты исключаются с
  перенормировкой весов, а не заменяются нулём.
- Potential Score и Evidence Confidence разделены: Potential — привлекательность по
  имеющимся сигналам A–E; Evidence Confidence — качество данных 0–100. Низкая
  достоверность ограничивает итоговый Opportunity Score (caps 70/55) или даёт
  `opportunity_score = NULL` и категорию `insufficient_data`. Неподтверждённый Potential
  Score явно помечается `(unconfirmed)` и не выдаётся за рекомендацию.
- Неполный набор компонентов ограничивает сопоставимость: `component_weight_coverage`
  (сумма declared weights доступных компонентов) задаёт `coverage_cap = 100*coverage`,
  а категория `exceptional` требует полного покрытия компонентов.
- Категории: `exceptional`, `high`, `moderate`, `low`, `insufficient_data` (пороги
  настраиваются).
- Competition Analyzer: концентрация просмотров и доли топ-3 считаются по приросту
  просмотров за один настраиваемый период (`competition_views_window_days=30`) по
  историческим video snapshots, а не по накопленным lifetime views. Число каналов/видео,
  доли топ-3 в публикациях, HHI по period views (сырой и нормализованный), медиана
  просмотров на видео (lifetime — только диагностика), распределение period views по
  каналам, небольшие каналы, динамика новых участников, исторические channel snapshots
  (subscribers/total views/growth).
- Newcomer Analyzer: взаимоисключающие категории `verified_new`, `small_channel`,
  `recently_observed`, `unknown`; отдельная статистика по каждой категории. Дата
  создания канала берётся из исторических `channel_metadata_snapshots <= as_of`;
  отсутствие возможности измерить успех (`NULL`) отделено от измеренного нулевого успеха
  и не считается негативным сигналом.
- Entry Accessibility использует только наблюдаемые метаданные (форматы, длительность,
  частота публикаций, разнообразие форматов, успешные небольшие авторы). Техническая
  сложность/стоимость производства явно помечается `unknown` и не выводится из названия
  или тегов.
- Market Stability оценивает окна 24ч/7д/30д, повторяемость роста, retention 30д,
  признаки резкого затухания; свежий всплеск без истории ограничивается cap.
- Data Confidence учитывает наблюдения, полноту истории, свежесть snapshots, число
  независимых каналов, полноту метаданных, channel snapshots и evaluability, с
  причинами и caps.
- Хранение: `opportunity_runs`, `opportunities`, `opportunity_score_history`;
  идемпотентный `run_key` по `as_of`, параметрам, fingerprint и Trend Run.
- CLI `opportunities`: список, сортировка, фильтр по категории, limit, `as_of`, детали
  с компонентами, конкурентным анализом, статистикой новичков, Data Confidence,
  причинами низкой оценки и историей Opportunity Score. Работает без API-ключа.

### AI Analyst (этап 6)

- **Evidence Builder**: для тренда или возможности собирает `EvidenceBundle` строго по
  `as_of`: trend/opportunity информацию, video/channel samples, исторические метаданные
  и статистику, analytics metrics, независимые каналы, source snapshot IDs, freshness,
  completeness, limitations и детерминированный SHA-256 fingerprint. Текущие метаданные
  не подставляются вместо отсутствующих исторических; описания видео исключены из MVP;
  недостаток данных фиксируется явно, NULL не заменяется нулём.
- **Metadata Intelligence**: детерминированный анализ заголовков (длина, вопросы, числа,
  эмоциональность, структура, title angles, повторяющиеся токены/фразы), длительности,
  форматов/Shorts, языка/категорий, cadence, распределения каналов, repeat success и
  source diversification. Паттерн подтверждается только при `n >= 5`,
  `supporting_channels >= 2` и ненулевом `pattern_support`; иначе `insufficient_data`.
  Видео с недостаточной историей/низким `data_confidence` не используются для
  относительных success-меток.
- **Confidence System**: раздельно считаются Evidence Confidence (переиспользует Stage 5
  Opportunity Evidence Confidence или fallback по data confidence/coverage/completeness/
  freshness), Pattern Support (`prevalence`, `sample_adequacy`, `channel_diversity`,
  `effect_strength` с перенормировкой доступных весов), Grounding Validity
  (verified=1.0, unverified=0.50, invalid=0.0; invalid в знаменателе),
  Hypothesis Confidence (0.40/0.35/0.25 + caps) и Priority Confidence (0.30/0.25/0.25/0.20).
- **Grounding Engine**: независимо проверяет существование evidence, тип источника,
  bindings/числа/единицы и семантическую подмену (например, рост просмотров не
  подтверждает рост аудитории). LLM не может самостоятельно выставить verified,
  confidence или grounding validity; invalid claims остаются в `claims`, но не попадают
  в подтверждённые проекции.
- **Multi-Source Pattern Discovery**: детерминированный Union-Find с фиксированными
  порогами Jaccard 0.30 / containment 0.60, Unicode NFKC/casefold и CJK bigrams;
  target=5, formula `clamp((C-1)/(5-1), 0, 1)`, защита от дублирующихся источников.
- **Trend Explainer**: детерминированное объяснение (что происходит, метрики, повторяющиеся
  характеристики, независимые каналы, сильнейшие паттерны, возможные объяснения,
  альтернативные гипотезы, ограничения, что проверить); LLM может добавлять только
  grounded интерпретацию и гипотезы/рекомендации, не новые факты. Без LLM доступен
  полноценный детерминированный отчёт.
- **Concept Generator + OriginalityGuard + Idea Prioritizer**: оригинальные концепции из
  наблюдаемых паттернов без копирования видео; `production_method` остаётся `unknown`,
  аудитория — гипотеза, `audience_fit = NULL`, нет прогнозов просмотров/дохода/RPM/
  стоимости/вероятности успеха. OriginalityGuard (NFKC, casefold, n-граммы, Jaccard/
  containment, порог, минимальный корпус 5) выдаёт только предупреждение о текстовом
  сходстве. Priority Score использует pattern_alignment 0.25, pattern_quality 0.20,
  originality_differentiation 0.20, audience_fit 0.15, evidence_quality 0.10,
  uncertainty_data_gaps 0.10; при отсутствии обязательного компонента score = NULL,
  иначе веса доступных компонентов нормализуются, coverage уменьшается. Категории:
  `test_first >= 75`, `consider >= 50`, `deprioritize < 50`, `insufficient_data`.
  Stage 5 Opportunity Score передаётся только как `market_context`.
- **AI Provider Layer**: `DisabledProvider` (по умолчанию, без сети), `FakeProvider`
  (тесты/офлайн), `OpenAICompatibleProvider` (configurable base_url/model/timeout/retry,
  SecretStr key, structured JSON validation, sanitized errors), `LocalProvider` (не
  запускает сервер сам). Секреты не попадают в repr, ошибки, request hashes, cache keys,
  экспорт и логи.
- **Budget Guard**: persistent ledger в `ai_llm_calls`, атомарная транзакция SQLite
  `BEGIN IMMEDIATE`; daily limits 50 запросов / 200000 input / 100000 output; per-run
  10 / 50000 / 25000; UTC; денежный лимит только при явных ценах и валюте. Резерв до
  отправки, `expired_consumed` при timeout/network/5xx без автоматического возврата,
  идемпотентные late/duplicate callbacks, exact overrun, переходы между UTC-днями,
  ledger сохраняется после удаления run. Поддерживаются `byte_upper_bound` (default) и
  реальный `provider_tokenizer` без приблизительной подмены.
- **Persistence, cache, regeneration**: `run_key` не включает `attempt`; семантические
  параметры, target, as_of, алгоритм и evidence fingerprint входят в ключ. Cache hit не
  расходует AI-бюджет. Regeneration увеличивает `attempt`, сохраняет старую историю
  analyses и priority/similarity history концепций. Хранятся provenance, snapshot IDs,
  версии, провайдер/модель (если использовалась), token usage, budget info, limitations;
  полные prompts/responses по умолчанию не сохраняются.
- **CLI**: `ai config`, `ai provider`, `ai trend`, `ai opportunity`, `ai top`,
  `ai concepts`, `ai regenerate-concepts`, `ai history`, `ai list-concepts`, `ai budget`,
  `ai usage`, `ai export`, `ai backup`. CLI честно показывает deterministic/hybrid режим,
  cache reuse, errors fallback, NULL/insufficient_data и не печатает секреты.
- **Экспорт**: JSON и Markdown с summary, facts, patterns, hypotheses, evidence,
  confidence, limitations, concepts, priorities, similarity warnings, источниками данных,
  датой, версией алгоритма, моделью и token usage (если были).
- **Content Intelligence**: только интерфейс (`discovery/ai/content.py`) для будущих
  пользовательских/лицензированных материалов; анализ аудио/видео/кадров/сцен и
  неофициальные транскрипты не реализованы.

### Локальный непрерывный мониторинг + Telegram (этап 7)

- `python main.py monitor` — локальный процесс без VPS/облака: проверяет конфигурацию,
  Telegram `getMe`, доступность YouTube API (один `videos.list`-запрос с учётом
  локального quota guard), выводит конфигурацию без токена, запускает long polling и
  ждёт `/start` (или стартует сразу при `MONITOR_ENABLED_BY_DEFAULT=true` на чистой БД).
- Цикл: `discover` → `refresh` → `analytics` → `trends` → `opportunities` → Alert
  Engine → Telegram → ожидание `MONITOR_INTERVAL_MINUTES` (по умолчанию 30 минут).
  Следующий цикл не запускается, пока предыдущий не завершён; экземпляр защищён
  межпроцессным lock-файлом.
- Telegram-команды: `/start`, `/stop`, `/status`, `/help`, `/last`, `/stats`. Бот
  работает в отдельном long-polling потоке: команды доступны во время цикла, `/stop`
  останавливает мониторинг, но оставляет бота доступным. Управление разрешено только
  `TELEGRAM_ALLOWED_CHAT_IDS`; остальные обновления игнорируются. Обработанные
  `update_id` хранятся в БД и не исполняются повторно после перезапуска.
- Alert Engine использует **только** готовые строки Stage 3–6: Viral Video Alert
  требует подтверждённого `rapid_growth`, достаточной `data_confidence` и порога
  velocity; Emerging Trend Alert — статуса тренда, Trend Score и confidence;
  Opportunity Alert — категории, Opportunity Score и Evidence Confidence. Пороги,
  примеры и частота повторных уведомлений настраиваются в `.env`. Популярность сама
  по себе не является подтверждённой вирусностью; отсутствие данных показывается как
  «н/д» и не считается негативным сигналом.
- Защита от дублей: `monitor_alert_state` хранит последний успешно отправленный
  показатель по каждому `alert_key`, `monitor_alerts` — полную историю доставок
  (включая pending/ошибки). Повторное уведомление возможно только после cooldown и
  существенного изменения показателей. Временная ошибка Telegram оставляет доставку
  pending с exponential backoff; после рестарта старые алерты не отправляются заново.
- Состояние в БД: `monitor_state`, `monitor_cycles`, `monitor_alerts`,
  `monitor_alert_state`, `telegram_updates` (миграция `0011`). После аварийного
  завершения незавершённый цикл помечается `interrupted`, активное состояние и история
  сохраняются; `/stop` сохраняет остановленное состояние.
- Квота YouTube: используется существующий `QuotaManager`; local preflight учитывает
  дневные поисковые и общие вызовы, при исчерпании сбор приостанавливается, а в
  Telegram один раз за quota-день отправляется предупреждение. Offline-этапы и алерты
  по уже собранным данным продолжают работать. Один `search.list` расходует поисковый
  bucket, `videos.list`/`channels.list` — общий.
- Тесты мониторинга используют только fake/mock Telegram и YouTube API; реальные
  сообщения и YouTube-квота в тестах не расходуются. Подробная инструкция по созданию
  бота, Chat ID, настройкам и эксплуатации — в [docs/MONITORING.md](docs/MONITORING.md).

### Stage 8.1–8.2 — Data Foundation, Feature Extraction, Worker & Budget Guard

- **Исторические метаданные:** `video_metadata_snapshots` хранит nullable `description`
  и `topic_categories`; новые версии создаются только при фактическом изменении.
  Старые строки остаются `NULL` (неизвестно), отсутствующие поля API не затирают
  известные значения. Collector не делает дополнительных запросов: `snippet.thumbnails`
  уже приходит в существующем `videos.list`.
- **Thumbnail storage:** `thumbnail_assets` + `video_thumbnail_observations` + локальные
  файлы `data/thumbnails/aa/bb/<sha256>.<ext>` (внутри репозитория разрешены только
  `data/` или `media/`; внешняя директория тоже допустима). URL, время наблюдения,
  фактические байты и SHA-256 разделены; `source_url` — запрошенный URL, `final_url` —
  после проверенных редиректов. Разрешены только HTTPS URL ожидаемых YouTube thumbnail
  hosts, JPEG/PNG/WebP с полной проверкой декодируемости через Pillow 13.0.0, лимиты
  размера/пикселей и streaming-read. Файл пишется атомарно (`fsync` + rename), asset и
  observation коммитятся одной транзакцией. `304` принимается только после реально
  отправленного условного запроса и повторной проверки файла/SHA-256; повреждённый
  asset изолируется в `.quarantine` с `reason.json`, затем перезагружается.
  `ThumbnailStore.reconcile()` обнаруживает orphan-файлы/.tmp/asset без ссылок и
  observation с отсутствующим файлом (по умолчанию dry-run). Collector только
  записывает URL-метаданные; загрузка выполняется отдельно и только по явному вызову.
- **Feature storage:** `video_feature_records` — неизменяемые версионируемые результаты
  (`feature_type`, `feature_version`, `algorithm_version`, источник, `extracted_at`,
  `input_as_of`, `strict_as_of_eligible`, confidence, result/result_hash, provenance,
  ссылка на thumbnail asset и конкретное наблюдение). Для `thumbnail_asset` обязательны
  `thumbnail_observation_id` и временная согласованность с первым наблюдением; признаки
  с неизвестным временем источника хранятся, но помечаются
  `strict_as_of_eligible=False` и исключаются из `as_of`-выборок. Алгоритмы
  OCR/embeddings/визуальных классификаторов/гипотез не реализованы.
  `FeatureStore` идемпотентен, версионируем и хранит provenance/result_hash;
  `input_as_of` для thumbnail-признака ограничен первым наблюдением asset для
  конкретного видео.
- **Analysis jobs:** `analysis_jobs` — durable очередь с dedupe key, приоритетом,
  попытками, `next_attempt_at`, lease владельцем/сроком и fencing token
  `lease_token`. Каждый `claim()` выдаёт новый токен; `renew_lease/complete/fail`
  требуют его, проверка входит и в SQL `WHERE`, поэтому даже тот же `worker_id`
  не может изменить новую попытку старым выполнением. `AnalysisJobStore`
  использует `BEGIN IMMEDIATE`.
- **Feature Extraction (8.2):** только детерминированные локальные фактические
  признаки: `image_perceptual_hash` (dHash 8×8), `image_color_stats`
  (RGB/luma/HSV статистики), `metadata_text_stats` (фактические счётчики текста/
  метаданных). Перед извлечением проверяются файл/SHA-256/полная декодируемость
  изображения; отсутствие источника даёт явный `skipped_missing_source`, а не
  выдуманные признаки. В `provenance` есть версии, параметры, `pillow_version`,
  id observation/snapshot и `feature_class="factual"`,
  `interpretation=None`. Тяжёлый/внешний vision-адаптер выключен по умолчанию
  (`DisabledVisionAdapter`), платные вызовы запрещены.
- **Background Worker (8.2):** `Stage8Worker` с claim/lease, heartbeat (продлевает
  lease задачи и TTL резерва бюджета), retries с backoff, recovery истёкших
  lease, ограниченным параллелизмом (1–16), приоритетами, graceful stop без
  потери целостности, классификацией ошибок и защитой от бесконечных циклов
  (`max_attempts`). Встроенные задачи: `thumbnail_fetch`,
  `extract_thumbnail_features`, `extract_metadata_features`. Устаревший worker
  не может списать бюджет или завершить новую попытку. Worker не блокирует
  `MonitorRuntime`, не стартует автоматически и запускается только явной
  CLI-командой при `S8_WORKER_ENABLED=true`.
- **Budget Guard (8.2):** persistent таблицы `stage8_budget_reservations` и
  `stage8_budget_events`; атомарные `reserve/commit/release/renew/consume`,
  истечение резервов, идемпотентность, защита от повторного списания,
  конкурентная безопасность (`BEGIN IMMEDIATE`) и журнал решений (включая
  `denied`). Раздельно ведутся `consumed`, `active_reserved`,
  `expired_reserved`, `available = limit - consumed - active_reserved`.
  Лимиты по умолчанию: `tasks=1000`, `image_fetches=500`, `image_decodes=1000`,
  `vision_calls=0`, `paid_cost_micros=0` (дневной UTC-период); все настраиваются
  через `S8_BUDGET_MAX_*_PER_DAY`.
- **Интеграция:** `Stage8Scheduler` ставит задачи по уже собранным Collector
  `url_observed`/metadata snapshots; `thumbnail_fetch` после успешной загрузки
  сам ставит `extract_thumbnail_features`; проверена цепочка
  `Collector → Thumbnail Storage → Feature Extraction → Analysis Jobs → Worker
  → Feature Storage → Budget Guard` на синтетических данных без реальных
  YouTube/AI/Telegram запросов. Collector по-прежнему не скачивает изображения и
  не делает дополнительных API-вызовов.
- Подробности, конфигурация `S8_*`, запуск/остановка, обслуживание thumbnail
  storage и восстановление после отказов: [docs/STAGE8.md](docs/STAGE8.md).
  Миграции — `0012` и `0013`.

## Установка (Windows PowerShell)

```powershell
cd D:\YouTubeDiscoveryEngine
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements-dev.txt
Copy-Item .env.example .env
notepad .env
```

В `.env` вставь ключ в `YOUTUBE_API_KEY`. Для офлайн-команд (`migrate`, `report`,
`runs`, `queries`, `analytics`, `trends`, `opportunities`) ключ не нужен.
Runtime-зависимости находятся в `requirements.txt` (SQLAlchemy, Alembic, Pydantic
Settings, requests, Pillow 13.0.0, tzdata).

## Быстрый старт

CLI автоматически применяет миграции перед выполнением команды.

```powershell
python main.py migrate                  # миграции; текущая ревизия 0013
python main.py queries list             # поисковые профили
python main.py discover                 # сбор новых видео и каналов
python main.py refresh                  # известные каналы + видео
python main.py channels                 # только отслеживаемые каналы
python main.py analytics                # расчёт и рейтинг аналитики (офлайн)
python main.py trends                   # обнаружение и просмотр трендов (офлайн)
python main.py opportunities            # Opportunity Score и разбор (офлайн)
python main.py report                   # последний запуск + аналитика + предварительные лиды
python main.py runs --limit 10          # история запусков и расход квоты
python main.py run                      # discover, refresh, analytics, report (нужен ключ)

# Stage 7: локальный непрерывный мониторинг + Telegram (нужны ключи и токен)
python main.py monitor                  # long polling; /start запускает циклы, /stop останавливает

# Stage 6 AI Analyst (детерминированный режим работает без AI-ключа)
python main.py ai config                # проверка конфигурации и лимитов (без секретов)
python main.py ai provider              # готовность провайдера без сетевого запроса
python main.py ai trend 1               # анализ конкретного тренда
python main.py ai opportunity 1         # анализ конкретной возможности
python main.py ai top --limit 5         # несколько лучших возможностей
python main.py ai concepts --trend-id 1 # генерация концепций
python main.py ai regenerate-concepts --trend-id 1
python main.py ai history               # история анализов
python main.py ai list-concepts         # сохранённые концепции
python main.py ai budget                # фактический расход/резервы бюджета
python main.py ai usage                 # ledger вызовов LLM
python main.py ai export --analysis-id 1 --format markdown --output reports/analysis_1.md
python main.py ai backup --kind database --output data/backups/manual.sqlite

# Stage 8 (локально; worker выключен по умолчанию и не создаёт Telegram-алертов)
python main.py stage8 config            # безопасная конфигурация S8_* без БД/сети
python main.py stage8 enqueue VIDEO_ID --variant maxres
python main.py stage8 status            # очередь analysis_jobs + бюджет
python main.py stage8 budget --events 20
python main.py stage8 reconcile-thumbnails          # dry-run отчёт
$env:S8_WORKER_ENABLED = "true"
python main.py stage8 worker --once     # одна задача; без флага CLI откажет
python main.py stage8 worker --max-jobs 100
```

Для команд `ai trend/opportunity/top` можно передавать `--as-of ISO8601`, `--regenerate`,
`--no-concepts`, `--max-concepts N`. Полная последовательность первого запуска и
ежедневная эксплуатация описаны в [docs/OPERATIONS.md](docs/OPERATIONS.md), а настройка
Telegram-бота и мониторинга — в [docs/MONITORING.md](docs/MONITORING.md).

Если PowerShell блокирует активацию: `.\.venv\Scripts\python.exe main.py analytics`.

## Настройка API-ключа

1. Открой Google Cloud Console, создай проект и включи YouTube Data API v3.
2. Создай API key, по возможности ограничь его YouTube Data API v3.
3. Скопируй `.env.example` в `.env` и укажи `YOUTUBE_API_KEY`.
4. Не публикуй `.env` и не включай подробное DEBUG-логирование HTTP-библиотек.

Приложение не создаёт и не перезаписывает `.env` автоматически.

## Поисковые профили

Миграция `0003` создаёт 12 стартовых англоязычных профилей (бывшие запросы MVP).
Их можно менять, отключать и удалять без редактирования кода.

```powershell
python main.py queries add --query "ai tools" --language en --region US `
  --published-within-days 7 --order viewCount --category-id 28 `
  --content-type short_candidate
python main.py queries add --query "документальные истории" --language ru --region RU --order relevance
python main.py queries add --query "anime recap" --language ja --region JP --content-type long_form
python main.py queries edit 13 --query "new phrase" --language none --region none `
  --published-within-days 30 --order relevance --content-type long_form
python main.py queries disable 13
python main.py queries enable 13
python main.py queries delete 13
python main.py queries list --active
```

| Поле | Смысл |
|---|---|
| `--query` | Поисковая фраза (`q`) |
| `--language` | `relevanceLanguage`, например `en`, `ru`, `pt-br` |
| `--region` | `regionCode`, две буквы ISO 3166-1 |
| `--published-within-days` | Относительное окно `publishedAfter`; иначе `LOOKBACK_DAYS` |
| `--order` | `date`, `rating`, `relevance`, `title`, `videoCount`, `viewCount` (алиасы `video_count`, `view_count`) |
| `--category-id` | `videoCategoryId`, если применимо |
| `--content-type` | `any`, `short_candidate`, `long_form` |
| `--inactive` | Добавить отключённым |

`content_type`:

- `any` — без фильтра, включая `unknown`;
- `short_candidate` — к API добавляется грубый `videoDuration=short` (<4 мин), затем
  локально остаются только `short_candidate`;
- `long_form` — локально остаются только `long_form`;
- `unknown` не проходит фильтры `short_candidate`/`long_form` и не считается длинным.

`MAX_SEARCH_QUERIES` ограничивает число активных профилей за `discover` (по умолчанию 12,
по возрастанию `id`). Удаление профиля сохраняет историю `search_runs` (текст запроса
остаётся, `search_query_id = NULL`).

## Запуск сбора и лимиты

```powershell
python main.py discover --max-queries 4 --max-pages 3 --results-per-query 25
python main.py refresh --video-limit 200 --channel-limit 100
python main.py channels --limit 100
python main.py run --max-queries 4 --video-limit 200 --channel-limit 100
```

- `discover` идёт по активным профилям до `MAX_PAGES_PER_QUERY` / `--max-pages`; новые для
  запуска `video_id` собираются в батчи по 50 и запрашиваются один раз.
- `refresh` сначала обновляет до `CHANNEL_REFRESH_LIMIT` отслеживаемых каналов, затем до
  `REFRESH_VIDEO_LIMIT` известных видео (самые старые `updated_at`), в одном запуске.
- `channels` обновляет только `channels.tracked = 1`; новые каналы отслеживаются по
  умолчанию. Отключение — через `Repository.set_channel_tracked`.
- Удалённые/приватные/недоступные объекты не выдумываются: растёт `items_skipped`.
- Незавершённые из-за ошибок запуски сохраняют уже собранные данные и получают `partial`.

## Классификация формата

YouTube Data API не даёт надёжного признака Shorts/ориентации. Используется только
эвристика длительности:

- `unknown` — длительность отсутствует/не разобрана;
- `short_candidate` — `duration_seconds <= SHORT_MAX_SECONDS` (по умолчанию 180);
- `long_form` — `duration_seconds > SHORT_MAX_SECONDS`.

Сохраняются исходная строка `duration`, `duration_seconds`, `format`,
`format_is_estimate = 1`. `short_candidate` не утверждается как точный Shorts.
При отсутствии длительности в обновлении известный `format` не затирается.

## Аналитика роста

### Команда

```powershell
python main.py analytics
python main.py analytics --period-days 14 --min-confidence 0.6 --limit 20
python main.py analytics --format short_candidate --language en --sort velocity
python main.py analytics --format long_form --sort acceleration
python main.py analytics --sort outlier
python main.py analytics --as-of 2026-01-01T12:00:00Z --period-days 7
```

| Параметр | Смысл |
|---|---|
| `--period-days` (`--period`) | Период анализа в днях, по умолчанию 30 (1–3650) |
| `--min-confidence` | Минимальный Data Confidence для вирусных флагов, по умолчанию 0.5 |
| `--limit` | Количество строк в выдаче/секции |
| `--format` | `all`, `short_candidate`, `long_form`, `unknown` |
| `--language` | Фильтр по `default_language` / `default_audio_language` (`en` также соответствует `en-US`) |
| `--sort` | `velocity`, `acceleration`, `outlier`; NULL-значения всегда в конце |
| `--as-of` | Точка расчёта ISO 8601; используются только snapshots с `captured_at <= as_of` |

`report` принимает те же `--period-days`, `--min-confidence`, `--format`, `--language`,
`--as-of`, `--limit` и печатает секции:

1. самые быстрорастущие видео (`rapid_growth`);
2. видео с ускорением роста (`accelerating`);
3. аномальные публикации относительно канала (`outlier`);
4. объекты с недостаточной историей/низким confidence;
5. прежний блок предварительных лидов.

Одно видео может входить в несколько секций. Для каждого результата печатаются название,
канал, формат, язык, возраст, просмотры, прирост за период, число наблюдений, дата
последнего наблюдения, velocity (текущая/средняя/24h), acceleration и направление,
Outlier Score и флаг, Data Confidence, причины и сигналы. Вместо отсутствующих значений
выводится `n/a`; причины — `data reasons`, `windows`, `acceleration reason`,
`outlier reason`.

### Velocity

Для view-known snapshots в периоде (`captured_at` в `[as_of - period_days, as_of]`):

- `velocity_per_hour` — скорость последнего соседнего валидного интервала:
  `(views_2 - views_1) / elapsed_hours`;
- `velocity_per_day = velocity_per_hour * 24`;
- `average_velocity_per_hour` — `(last_views - first_views) / elapsed_hours` за период,
  только если **все** соседние интервалы периода валидны;
- `views_delta` — фактическая разница последнего и первого известного просмотра за период
  (может быть отрицательной при аномалии, но скорость тогда NULL);
- `latest_interval_hours`, `latest_interval_views_delta` — последний валидный интервал.

Окна `1h`, `6h`, `24h`, `7d` используют view-known snapshots внутри
`[as_of - window, as_of]`. Скорость окна — средняя между самым ранним и самым поздним
наблюдением внутри окна; фактический `elapsed_hours` сохраняется в `windows` JSON.

Правила:

- нужны минимум два view-known наблюдения;
- `elapsed_hours <= 0` (одинаковые timestamps) — интервал исключается, скорость NULL,
  причина `insufficient_time_span`;
- уменьшение счётчика — интервал исключается, скорость NULL, причина
  `anomalous_counter_change`; отрицательный органический рост не выдумывается;
- если уменьшение произошло в одном из соседних интервалов, затронутое окно и средняя
  скорость за период не рассчитываются; последний валидный интервал после аномалии
  может быть показан отдельно;
- пропущенные `view_count` не превращаются в ноль; интервалы строятся по известным
  значениям, а пропуск отмечается в confidence.

Важно: velocity — **средняя скорость между моментами наблюдений**. Она не означает, что
просмотры росли равномерно внутри интервала; мгновенная скорость между наблюдениями
неизвестна.

### Acceleration

Используются три последних view-known наблюдения в периоде: `p0 → p1 → p2`:

- `v1 = (views1 - views0) / dt1`, `v2 = (views2 - views1) / dt2`;
- `velocity_change = v2 - v1`;
- `relative_velocity_change = (v2 - v1) / |v1|`, если `v1 > 0`; при `v1 = 0` — NULL;
- `acceleration_per_hour2 = (v2 - v1) / interval_hours`, где `interval_hours` — время
  между серединами двух интервалов: `(t2 - t0) / 2`;
- направление:
  - при `v1 > 0`: `accelerating`, если relative > +0.10; `decelerating`, если < −0.10;
    иначе `stable`;
  - при `v1 = 0`: `v2 > 0` → `accelerating`; `v2 = 0` → `stable`.

Если наблюдений меньше трёх, timestamps совпадают или счётчик уменьшается, ускорение
NULL, направление `unknown`, причина в `acceleration_reason`. Флаг `accelerating`
выставляется только при достаточном Data Confidence.

### Channel Baseline

Для каждого канала и формата (`long_form` и `short_candidate`; `unknown` и видео без
известных метаданных в сравнениях не участвуют) строится baseline по сопоставимым
публикациям на момент `as_of`:

- метаданные видео известны на `as_of` (`metadata_known = TRUE`);
- формат — `long_form` или `short_candidate`;
- опубликованы не позже `as_of`, возраст `> 0` и `<= baseline_window_days` (365);
- существует snapshot `<= as_of`;
- в последнем snapshot есть `view_count` (NULL не заменяется нулём);
- возраст считается `(as_of - published_at) / 86400`, `views_per_day = views / age_days`.

Минимум выборки — `min_baseline_publications = 5`. Для выборки сохраняются:

- `median_views`, `median_views_per_day`;
- `median_log10_views_per_day`, `mad_views`, `mad_views_per_day`,
  `mad_log10_views_per_day`;
- `median_age_days`, `min_age_days`, `max_age_days`;
- `sample_size`, `sample_video_ids`, `sample_snapshot_ids`;
- `calculated_at` (дата обновления baseline), `as_of`, `window_start`.

Baseline хранится в `channel_baselines` и привязан к `analytics_runs`. Он включает все
подходящие публикации канала/формата (включая целевое видео). Для Outlier Score целевое
видео исключается из peer-выборки (leave-one-out), поэтому для Outlier нужно минимум
5 **других** сопоставимых публикаций (обычно 6 публикаций в группе).

### Outlier Score

Для целевого видео:

- `x = log10(views_per_day + 1)`;
- метаданные целевого видео известны на `as_of`, формат — `long_form` или
  `short_candidate`;
- peer-выборка: тот же исторический `channel_id`, тот же исторический `format`,
  `video_id != target`, возраст в пределах baseline window, известные views, не менее
  5 peers;
- `score = 0.6745 * (x - median_peer_log10) / MAD_peer_log10`.

Интерпретация: чем выше score, тем сильнее видео превосходит типичные публикации
канала того же формата. `outlier = TRUE` при `score >= 3.5` и достаточном confidence.
Score может быть отрицательным (ниже медианы), но флаг тогда FALSE.

Если peer-выборка меньше 5, `score = NULL`, причина
`insufficient_baseline_sample`. Если `MAD == 0`, `score = NULL`, причина `zero_mad`:
нулевая вариативность не превращается в бесконечно высокий выигрыш. Прочие причины NULL:
`missing_metadata_at_as_of`, `unknown_format`, `missing_channel`,
`missing_publication_date`, `no_snapshots`, `missing_views`, `non_positive_age`,
`outside_baseline_window`. `long_form` и `short_candidate` никогда не смешиваются;
видео с `format = unknown` или без исторических метаданных исключаются из сравнений
и baseline-выборок (включая peer-выборки других видео).

### Data Confidence

Confidence — качество исходных данных, **не** вероятность вирусности. Он не входит в
Opportunity Score (которого на этом этапе нет).

Компоненты и веса:

- snapshot count (view-known): 0 → 0, 1 → 0.25, 2 → 0.5, 3 → 0.7, 4 → 0.85, ≥5 → 1.0,
  вес 0.30;
- временной охват `span_hours / 24` (не больше 1), вес 0.20;
- свежесть: `max(0, 1 - age_of_latest_snapshot / 24h)`, вес 0.25;
- полнота: доля period snapshots с известным `view_count`, вес 0.10;
- отсутствие уменьшений счётчика: `1 - 0.5 * decreases`, но 0 при <2 наблюдениях, вес 0.15.

Ограничения (caps), применяются минимумом:

| Условие | Причина | Cap |
|---|---|---|
| view-known snapshots < 2 | `insufficient_snapshots` | 0.25 |
| span < `min_observation_span_hours` (1h) или одинаковые timestamps | `insufficient_time_span` | 0.40 |
| последний snapshot старше `stale_after_hours` (24h) | `stale_data` | 0.45 |
| есть уменьшение счётчика | `anomalous_counter_change` | 0.60 |
| есть snapshot с `view_count = NULL` | `missing_metrics` | 0.75 |
| нет исторической версии метаданных на `as_of` | `missing_metadata` | 0.40 |

Если данных нет, confidence = 0. Причины сохраняются в `confidence_reasons`,
компоненты и cap — в `confidence_components`. Большие легитимные скачки просмотров
вверх не считаются ошибкой данных; аномалией считаются уменьшение счётчика и
некорректный временной интервал.

### Viral Detection

Предварительные флаги (не единый Opportunity Score):

- `insufficient_data`: `confidence < min_confidence` **или** одновременно нет velocity
  и Outlier Score. Все остальные флаги тогда NULL, метка `insufficient_data`;
- `rapid_growth`: при достаточном confidence и наличии velocity —
  `velocity_per_hour >= rapid_velocity_per_hour` (по умолчанию 100 просмотров/час).
  Абсолютное число просмотров само по себе не используется;
- `accelerating`: при достаточном confidence и известном направлении —
  `direction == "accelerating"`;
- `outlier`: при достаточном confidence и известном score — `score >= 3.5`.

Флаги и метки (`viral_labels`: `rapid_growth`, `accelerating`, `outlier`,
`insufficient_data`) сохраняются в `video_metrics`. Если confidence ниже порога,
числовые velocity/outlier могут оставаться видимыми, но вирусные флаги не выдаются.

### Историческая точность и as_of

- Все запросы к snapshots ограничены `captured_at <= as_of`; будущие наблюдения не
  попадают ни в velocity/confidence, ни в baseline peers, ни в legacy-отчёт.
- `as_of` не может быть позже момента расчёта; каждый пересчёт создаёт новый
  `analytics_runs` и новые строки `video_metrics`; старые расчёты не перезаписываются.
- `source_snapshot_ids` хранит ID собственных snapshots видео, использованных в расчёте
  (snapshots периода + последний snapshot `<= as_of`); `peer_snapshot_ids` — ID последних
  snapshots peers, использованных в Outlier; `channel_baselines.sample_snapshot_ids` —
  ID snapshots выборки baseline.
- `calculated_at` — реальное время расчёта, `as_of` — момент, на который рассчитаны
  показатели.
- Метаданные видео выбираются из `video_metadata_snapshots`:
  - при явном `as_of` — последняя версия с `captured_at <= as_of` (порядок
    `captured_at`, затем `id`); более поздние версии не видны;
  - если версии на `as_of` нет — текущие метаданные **не подставляются**:
    `metadata_known = FALSE`, `metadata_snapshot_id = NULL`, `format = 'unknown'`,
    `title` / языки / `category_id` / `duration_seconds` / `channel_id` неизвестны,
    причина `missing_metadata`, confidence cap 0.40, видео исключается из baseline и
    Outlier с причиной `missing_metadata_at_as_of`;
  - при обычном расчёте без `as_of` берётся последняя доступная версия;
  - только для старых видео, у которых истории метаданных нет вообще, обычный расчёт
    без `as_of` использует текущую строку `videos` для совместимости
    (`metadata_known = TRUE`, `metadata_snapshot_id = NULL`); исторический расчёт с
    `as_of` этот fallback никогда не применяет.
- В `video_metrics` сохраняются `metadata_snapshot_id` и `metadata_known`; при смене
  формата/metadata создаётся новая версия, старые расчёты и их `metadata_snapshot_id`
  не меняются.
- Миграция `0005` не создаёт фиктивную историю для существующих видео: первая версия
  появится только при следующем обновлении их метаданных.

## Trend Discovery Engine (этап 4)

### CLI

```powershell
python main.py trends
python main.py trends --as-of 2026-01-01T12:00:00Z
python main.py trends --sort score --limit 20
python main.py trends --status growing
python main.py trends --language en --format short_candidate
python main.py trends --sort content_growth --limit 10
python main.py trends --trend-id 3          # детали без пересчёта
```

| Параметр | Смысл |
|---|---|
| `--as-of ISO8601` | Исторический cutoff; все видео, snapshots и metadata snapshots только `<= as_of` |
| `--limit N` | Количество трендов в списке |
| `--status` | `emerging`, `growing`, `established`, `declining`, `insufficient_data` |
| `--language` | Фильтр по распределению языков текущего primary-окна (`en` также соответствует `en-US`) |
| `--format` | `all`, `short_candidate`, `long_form`, `unknown` по распределению форматов текущего окна |
| `--sort` | `score`, `content_growth`, `view_growth`, `channel_spread`, `outlier_density`, `recency`, `confidence`; NULL всегда в конце |
| `--trend-id ID` | Показать сохранённый тренд: видео, каналы, компоненты, окна, историю Trend Score |

Обычный `trends` рассчитывает новый `trend_runs` (или переиспользует существующий при
совпавшем `run_key`) и выводит список. Повторный расчёт с тем же `as_of`, параметрами и
неизменными входными данными возвращает существующий run без дубликатов. `--trend-id`
только читает БД. API-ключ не требуется.

### Тематические группы

Входные данные (строго на `as_of`): `title`, `tags` из исторической версии метаданных,
`category_id`, `default_language` / `default_audio_language`, `format`,
`duration_seconds`, `channel_id`, `published_at`, а также результаты Analytics Engine.

Ограничения кандидатов:

- видео опубликовано в `[as_of - lookback_days, as_of]` (по умолчанию 60 дней — нужны
  для сравнения текущего и предыдущего 30-дневного окна);
- есть metadata snapshot с `captured_at <= as_of` и `channel_id`; иначе видео
  исключается (`excluded_missing_metadata` / `excluded_missing_channel`);
- есть хотя бы один группировочный сигнал (заголовок после нормализации, теги или
  категория); иначе `excluded_no_grouping_signals`.

Нормализация заголовка: NFKC + casefold, токенизация Unicode-слов, удаление стоп-слов
(английский, русский, испанский, немецкий, французский, португальский, итальянский +
настраиваемые `extra_stopwords`) и технического шума (`official`, `video`, `shorts`,
`hd`, `4k`, `live`, `subscribe` и т.п.). Для CJK-строк используются символьные биграммы.
Ключевые фразы — биграммы соседних значимых токенов.

Теги нормализуются так же: casefold, удаление стоп-слов/шума, каноническое значение
вида `"ai tools"`; шумовые теги вроде `"official video"` отбрасываются.

Два видео соединяются ребром, если:

```text
title_units = shared_unigrams + 2 * shared_phrases
title_signal = title_units >= min_title_signal_units (2)
tag_signal   = shared_tags >= 2  OR  (shared_tags >= 1 AND shared title terms >= 1)
semantic     = title_signal OR tag_signal
```

Одно общее слово (`title_units = 1`) без тегов не создаёт ребро, даже при совпадении
категории, формата, языка и длительности. Бонусы за категорию, формат, язык и близкую
длительность (`duration_tolerance_ratio`, 25%) добавляются только при наличии
семантического сигнала:

```text
score = keyword_weight*uni + phrase_weight*phr + tag_weight*tags
        + category_bonus + format_bonus + language_bonus + duration_bonus
edge accepted if semantic and score >= min_edge_score (2.5)
```

Группы — связные компоненты графа принятых рёбер. Группа сохраняется, только если в ней
не менее `min_videos_per_trend` (3) видео и не менее `min_channels_per_trend` (2)
независимых каналов. Один канал с 20 похожими роликами группу не образует.

`trend_key` — hash от top-`signature_terms` (5) общих терминов; `label` — первые три
термина. Для каждого участника сохраняются `matched_keywords`, `matched_tags`,
`matched_signals` и максимальный `similarity_score` с другим участником группы.
Сходство основано только на метаданных; это **не** утверждение о сходстве содержания
видео, копировании или причинно-следственной связи.

### Окна и метрики группы

Окна: `24h`, `7d`, `30d`; для каждого считается текущее окно `(as_of - W, as_of]` и
предыдущее `(as_of - 2W, as_of - W]`. `primary_window` по умолчанию `7d`.

Для каждого окна сохраняются:

- `videos`, `channels`, `new_channels` (каналы без публикаций группы до начала окна);
- `publication_growth` (абсолютный), `publication_growth_ratio`;
- `publication_rate_per_day` и изменение скорости публикаций к предыдущему окну;
- `channel_growth` и `channel_growth_ratio`;
- `median_views_per_day` (медиана `latest_views / age_days` по видео окна) и изменение
  медианы;
- `median_velocity_per_hour` и изменение медианы velocity;
- `high_velocity_videos` (`rapid_growth = TRUE`), `high_acceleration_videos`
  (`accelerating = TRUE`);
- `outlier_videos`, `outlier_evaluable_videos`, `outlier_density`;
- `max_channel_share`, `channel_hhi`;
- `format_distribution`, `language_distribution`;
- `median_age_hours`, `last_24h_share`.

Метрики хранятся в `trends.windows`; итоговые значения primary-окна дублируются в
отдельных колонках (`videos_count`, `channels_count`, `publication_growth`, ...,
`format_distribution`, `language_distribution`).

### Channel Spread

```text
channel_scale = min(1, current_channels / spread_channel_target)     # target = 5
new_ratio     = min(1, new_channels / current_channels)
diversity     = clamp(1 - channel_hhi, 0, 1)
spread_score  = 100 * (0.40*channel_scale + 0.25*new_ratio + 0.35*diversity)
```

Веса настраиваются (`spread_*_weight`). 20 видео одного канала дают `channel_scale=0.2`,
`diversity=0`, поэтому их Channel Spread существенно ниже, чем у 15 видео от 10
независимых каналов. Учитываются новые каналы и рост их числа; выводы о копировании
не делаются.

### Trend Score 0–100

Компоненты (каждый нормализован в 0–100):

| Компонент | Формула / смысл | Вес по умолчанию |
|---|---|---:|
| `content_growth` | `p > 0`: `50 + 50*clamp((c-p)/p, -1, 1)`; `p=0, c>0`: `100*c/(c+5)`; `c=0`: 0 | 0.20 |
| `view_growth` | по медиане views/day: `prev>0`: `50 + 50*clamp((cur-prev)/prev,-1,1)`; `prev=0, cur>0`: `100*cur/(cur+100)` | 0.20 |
| `channel_spread` | формула выше | 0.20 |
| `outlier_density` | `100 * min(1, outlier_density / 0.5)` | 0.15 |
| `recency` | `100*(0.6*clamp(1 - median_age_hours/168,0,1) + 0.4*last_24h_share)` | 0.10 |
| `data_confidence` | `100 * mean(data_confidence)` видео текущего primary-окна | 0.15 |

`c` / `p` — число публикаций в текущем/предыдущем primary-окне.

```text
Trend Score = Σ(component_score_i * weight_used_i), 0 <= Trend Score <= 100
```

Правила:

- Обязательные компоненты: `content_growth`, `channel_spread`, `recency`,
  `data_confidence`. Если текущее окно пусто, confidence ниже `min_data_confidence`
  (0.35) или обязательный компонент отсутствует — `trend_score = NULL`, статус
  `insufficient_data`.
- `view_growth` и `outlier_density` необязательны: при отсутствии истории они
  **исключаются**, а веса доступных компонентов перенормируются к 1. В
  `explanation.missing_components` и `weights.used` это явно фиксируется; ноль вместо
  отсутствия данных не подставляется.
- Веса задаются в `TrendConfig` (6 полей `weight_*`) и нормируются; сохраняются
  `weights.declared` и `weights.used`.
- В `explanation` сохраняются score, basis и raw-детали каждого компонента,
  `weight_declared`, `weight_used`, `weighted_points`, `missing_components`,
  `score_missing_reasons`, `state_logic`, `limitations`. Trend Score воспроизводим из
  сохранённых компонентов.
- `Data Confidence` видео — вход, а не вероятность вирусности; Trend Score — отдельный
  показатель и не является Opportunity Score.

Статусы (пороги конфигурируемые):

- `insufficient_data` — score NULL / нет текущих публикаций / низкий confidence;
- `declining` — публикаций в primary-окне меньше, чем в предыдущем, либо итоговый score
  ниже `emerging_min_score` (45) при отсутствии условий других статусов;
- `emerging` — предыдущее primary-окно пусто (нет базы для роста), а группа активна;
- `established` — в текущем 30d-окне не менее 8 публикаций, в предыдущем 30d-окне они
  есть, retention ≥ 0.8 и score ≥ 50;
- `growing` — публикаций больше, чем в предыдущем окне, score ≥ 55 и Content Growth ≥ 50.

### Параметры TrendConfig

Все пороги и веса находятся в `TrendConfig` и сохраняются в `trend_runs.parameters`:
`lookback_days=60`, `min_videos_per_trend=3`, `min_channels_per_trend=2`,
`min_title_signal_units=2`, `min_shared_tags_for_signal=2`, `min_edge_score=2.5`,
веса сигналов, бонусы, `duration_tolerance_ratio=0.25`, `primary_window="7d"`,
веса Trend Score, `emergence_scale_publications=5`, `view_growth_scale_views_per_day=100`,
`outlier_density_full=0.5`, `recency_24h_weight=0.4`, `spread_channel_target=5`,
`min_data_confidence=0.35`, `emerging_min_score=45`, `growing_min_score=55`,
`established_min_score=50`, `established_min_publications_30d=8`,
`established_min_retention_ratio=0.8`, аналитические пороги
`min_video_confidence=0.5`, `outlier_threshold=3.5`, `rapid_velocity_per_hour=100`.

### Историческая точность трендов

- В `TrendEngine.calculate(as_of)` видео с `published_at > as_of` исключаются;
  Analytics Engine получает явный `as_of`, поэтому video snapshots и metadata snapshots
  с `captured_at > as_of` не используются.
- Текущие метаданные видео и текущие сведения о каналах не подставляются: группировка
  идёт только по metadata snapshots `<= as_of`; каналы представлены историческим
  `channel_id` из metadata snapshot.
- В `trend_runs` сохраняются `as_of`, `calculated_at`, `algorithm_version`,
  `parameters`, `input_fingerprint`, `videos_used`, `snapshot_ids` (source + peer
  snapshots видео), `metadata_snapshot_ids`, счётчики и `limitations`.
- В `trend_group_videos` сохраняются исторические `title`, `published_at`, формат,
  языки, категория, длительность, `metadata_snapshot_id`, `video_snapshot_ids` и
  метрики Analytics Engine на `as_of`; детали тренда не зависят от текущих метаданных.
- `run_key = sha256(as_of, algorithm_version, parameters, input_fingerprint)`;
  `input_fingerprint` строится только по релевантным данным `<= as_of`
  (видео с `published_at <= as_of`, video snapshots и metadata snapshots `<= as_of`).
  Повторный расчёт за прошлую дату переиспользует существующий run и не видит
  добавившиеся позже данные; новые будущие данные не меняют старый run.
- Каждый новый расчёт создаёт новые `trend_runs`/`trends`/`trend_score_history`;
  старые записи не перезаписываются. `trend_score_history` хранит score, статус,
  компоненты, веса, объяснение и ограничения для каждого обнаруженного тренда.

## Opportunity Engine (этап 5)

### CLI

```powershell
python main.py opportunities
python main.py opportunities --as-of 2026-01-01T12:00:00Z
python main.py opportunities --sort score --limit 20
python main.py opportunities --category high
python main.py opportunities --sort confidence --limit 10
python main.py opportunities --opportunity-id 3   # детали без пересчёта
```

| Параметр | Смысл |
|---|---|
| `--as-of ISO8601` | Исторический cutoff для Trend/Analytics/Opportunity расчёта |
| `--limit N` | Количество opportunities в списке |
| `--category` | `exceptional`, `high`, `moderate`, `low`, `insufficient_data` |
| `--sort` | `score`, `potential`, `confidence`, `trend_momentum`, `competition_level`, `newcomer_success`, `entry_accessibility`, `market_stability`, `data_confidence`; NULL всегда в конце |
| `--opportunity-id ID` | Показать сохранённую возможность: компоненты, веса, конкурентный анализ, статистику новичков, Entry Accessibility, Market Stability, Data Confidence, ограничения и историю Opportunity Score |

Обычный `opportunities` вызывает `TrendEngine.calculate(as_of)` (повторный расчёт с теми
же данными переиспользует существующий `trend_runs`), затем считает Opportunity Score.
Повторный вызов с теми же `as_of`, параметрами и неизменными входными данными
переиспользует `opportunity_runs` по `run_key` без дубликатов. `--opportunity-id` только
читает БД. API-ключ не требуется.

### OpportunityConfig и компоненты

Веса по умолчанию: `trend_momentum` 0.20, `competition_level` 0.20,
`newcomer_success` 0.20, `entry_accessibility` 0.15, `market_stability` 0.10,
`data_confidence` 0.15. Все компоненты нормализованы в 0–100; **больше = выгоднее для
нового автора**. Для `competition_level` хранимая оценка — это доступность входа
(`100 - competition_pressure`), сырое давление сохраняется в `raw_metrics`.

A. **Trend Momentum** — взвешенная сумма доступных подсигналов (веса 0.30/0.15/0.15/
0.15/0.10/0.15, отсутствующие исключаются с перенормировкой):

- `trend_score` — существующий Trend Score как агрегатная база;
- `publication_change` по primary-окну: `c=0,p=0 → NULL`; `c=0 → 0`;
  `p=0,c>0 → 100*c/(c+5)`; иначе `50+50*clamp((c-p)/p,-1,1)`;
- `view_change` по медиане views/day: `prev>0 → 50+50*clamp((cur-prev)/prev,-1,1)`;
  `prev=0,cur>0 → 100*cur/(cur+100)`; оба 0 → 50; иначе NULL;
- `velocity` = `100*v/(v+100)`, где `v` — медиана velocity/hour текущего primary-окна;
- `acceleration` = `50+50*(accelerating-decelerating)/known` по видео текущего окна;
- `recency` = `recency_score` тренда.

Trend Score используется как одна агрегатная база, а не копируется покомпонентно:
добавлены изменение темпа публикаций, изменение просмотров, уровень скорости, широта
ускорения и актуальность, чтобы отличать ускоряющийся тренд от устаревшего всплеска.

B. **Competition Level** — `100 - competition_pressure`, где pressure 0–100:
`hhi_weight=0.25` (нормализованный HHI по просмотрам), `top3_views=0.20`,
`top3_publications=0.15`, `publication_volume=0.20` (`min(1, rate/day / 5)`),
`channel_count=0.10` (`min(1, channels / 20)`), `rate_growth=0.10`
(`min(1, max(0, publication_rate_change_ratio))`). Недоступные подсигналы (например,
нет известных просмотров) исключаются с перенормировкой. Большое число каналов имеет
малый вес: концентрация просмотров и публикаций важнее.

```text
period_views(video) = latest_views - baseline_views,
    baseline_views = последний view snapshot с captured_at <= as_of - 30d,
    latest_views   = последний view snapshot с captured_at <= as_of;
    если baseline нет, берутся два snapshot внутри окна и delta нормируется
    на полную длину окна (span >= competition_min_views_span_hours = 1h);
    иначе period views = NULL (lifetime views не подставляются).

HHI = Σ (channel_period_views_i / total_period_views)^2
HHI_norm = (HHI - 1/n) / (1 - 1/n), n > 1; для n = 1 → 1
top3_views_share = Σ(top-3 channel period views) / total_period_views
top3_publication_share = Σ(top-3 channel publications) / known-channel videos
```

Неизвестные period views/подписчики не заменяются нулями; HHI и доли считаются только по
известным положительным period totals. Накопленные lifetime views сохраняются только как
диагностика (`lifetime_known_views`, `median_lifetime_views_per_video`) и не участвуют в
концентрации. `CompetitionAnalyzer` также сохраняет число каналов и независимых авторов,
видео, распределение по каналам, количество небольших каналов, динамику новых участников
(current/previous окно) и channel snapshots (subscribers, total views,
subscriber/total_views growth). Отсутствие period-view истории даёт `NULL` для
view-концентрации и перенормировку весов, а не подмену lifetime views.

C. **Newcomer Success** — использует **только** `verified_new` и `small_channel`;
`recently_observed` и `unknown` в компонент не входят. Подсигналы: доля каналов с
Outlier-видео (`target 0.50`, вес 0.30), доля Outlier-видео среди evaluable
(`target 0.25`, 0.25), доля каналов с повторяющимися Outlier-видео (`>=2`, `target
0.20`, 0.20), динамика медианы views/day current vs previous primary-окна (0.15),
присутствие каналов (`min(1, channels/3)`, 0.10). Если eligible-каналов нет или нет ни
одного evaluable Outlier-показателя, компонент `NULL` (`no_verified_new_or_small_channels`
/ `newcomer_performance_unavailable`) и веса перенормируются. Наличие канала без результата
не считается успехом; отсутствие возможности измерить (NULL, недостаточно peer-видео для
Outlier baseline) отделено от измеренного нулевого успеха (`outlier_rate = 0.0`) и
попадает в `unavailable_signals`, а не в `negative_signals`.

D. **Entry Accessibility** — только наблюдаемые метаданные: длительность
(`<=10 мин → 100`, `>=60 мин → 0`, линейно между; вес 0.30), фокус формата
`100*max(shorts_share, long_share)` среди `short_candidate`/`long_form` (0.20),
разнообразие форматов — нормированная энтропия по двум форматам (0.10), частота
публикаций `100*clamp(1 - rate_per_day/5, 0, 1)` (0.15), успешные небольшие/новые авторы
`100*min(1, successful_channels/2)` (0.25). `short_candidate` — эвристика по
длительности, не подтверждённый Shorts. Техническая сложность и стоимость производства
всегда `production_complexity = "unknown"` с ограничениями
`production_complexity_unknown` и `production_cost_not_inferred_from_title_or_tags`;
выводы по названию/тегам не делаются.

E. **Market Stability** — окна 24ч/7д/30д. Для каждого окна направление = знак суммы
изменения публикаций и медианы views/day; `consistency = 100*clamp(0.5 + 0.5*
(positive-negative)/known, 0, 1)` (вес 0.35). `retention_30d = 100*(0.6*pub_ret +
0.4*views_ret)` (0.35), где `pub_ret = clamp(cur30/prev30,0,1)` при `prev30>0`, иначе
`cur30/(cur30+5)`; `views_ret = clamp(cur_views/prev_views,0,1)`. `non_fade =
100*(1 - fade_risk)` (0.30); fade_risk — среднее доступных сигналов: падение 24ч
публикаций (0.30), падение publication rate (0.25), падение velocity/доля
decelerating (0.25), замедление 7d-темпа относительно 30d (0.20). Если в предыдущих
окнах нет активности, итог ограничивается `stability_no_history_cap = 40`; при
`fade_risk >= 0.50` итог ограничивается `non_fade` (явные признаки резкого затухания).

F. **Data Confidence (Evidence Confidence)** — 0–1, затем 0–100. Компоненты:
наблюдения (0.20: `0.6*mean(depth_score) + 0.4*min(1, view_obs/(2*n))`, где
depth_score = 0/0.25/0.5/0.7/0.85/1 для 0/1/2/3/4/≥5 наблюдений), свежесть (0.15:
`max(0, 1 - age_hours/24)`), история (0.15: `0.5*min(1, mean_span_hours/24) + 0.5*
window_history`), независимые каналы (0.15: `min(1, channels/3)`), полнота метаданных
(0.15: известные поля / 6), channel data (0.10: `0.5*channel_snapshot_coverage +
0.5*channel_creation_date_coverage`), evaluability (0.10: доля видео с вычисленным
Outlier-флагом и analytics confidence).

Caps (применяется минимум): нет view-наблюдений `no_view_observations` 0.10; всего <2
наблюдений `insufficient_observations` 0.20; менее половины видео имеют ≥2 наблюдения
`partial_observation_depth` 0.50; последний snapshot старше 24ч `stale_snapshots` 0.45;
метаданные <50% `missing_metadata` 0.40; <2 независимых каналов
`few_independent_channels` 0.35; нет активности в предыдущих окнах `limited_history`
0.50; нет channel snapshots `missing_channel_snapshots` 0.75; нет дат создания каналов
`missing_channel_creation_dates` 0.80.

### Potential Score, Evidence Confidence и итоговый Opportunity Score

```text
Potential Score  = Σ(component_i * weight_used_i) по доступным A–E,
                   веса A–E (0.20,0.20,0.20,0.15,0.10) перенормируются на доступные.
Evidence Confidence = 100 * data_confidence (0..100)
Raw blended = Σ(component_i * weight_used_i) по всем доступным компонентам,
              declared weights (0.20,0.20,0.20,0.15,0.10,0.15) перенормируются
              только при отсутствии необязательных компонентов.
component_weight_coverage = Σ declared_weight доступных компонентов (0..1)
coverage_cap = 100 * component_weight_coverage
opportunity_score = min(Raw blended, confidence_cap, coverage_cap), 0..100
```

- Обязательные компоненты по умолчанию: `trend_momentum`, `competition_level`,
  `data_confidence`; минимум доступных potential-компонентов — 2. Иначе
  `opportunity_score = NULL`, категория `insufficient_data`, причины в
  `explanation.insufficient_reasons`.
- Evidence Confidence < 0.50 → cap 55; < 0.65 → cap 70. Evidence Confidence < 0.30 →
  `opportunity_score = NULL` и `insufficient_data`. Potential Score в этом случае
  помечается `potential_score_is_confirmed = false`,
  `potential_score_status = indicative_only_insufficient_evidence`, выводится как
  `(unconfirmed)` и не показывается как подтверждённая рекомендация.
- Coverage cap и `exceptional`: пропуск необязательного компонента перенормирует веса, но
  `coverage_cap` не даёт неполному набору компонентов превысить доступную долю веса;
  `exceptional` дополнительно требует полного покрытия компонентов
  (`exceptional_requires_full_coverage = true`). Это снижает несопоставимость групп с
  разным числом доступных компонентов; `component_weight_coverage`, `weights_used`,
  `coverage_cap` и `coverage_cap_applied` сохраняются в объяснении.
- Категории: `exceptional` (score ≥80, confidence ≥0.70, полное покрытие компонентов),
  `high` (≥65 и ≥0.55), `moderate` (≥45 и ≥0.40), иначе `low`; `insufficient_data` при
  NULL score или confidence <0.30. Все пороги и веса настраиваются в `OpportunityConfig`.
- В `explanation` сохраняются объявленные и использованные веса (общие и potential),
  нормализованные компоненты с raw-деталями, причины отсутствия компонентов,
  `raw_blended_score`, confidence caps, coverage cap, положительные/отрицательные/
  недоступные сигналы, ограничения и пороги. Отсутствующие данные не заполняются нулями.

### Классификация каналов (Newcomer Analyzer)

Категории взаимоисключающие, приоритет: `verified_new` → `small_channel` →
`recently_observed` → `unknown`.

- `verified_new` — дата создания канала известна из последнего
  `channel_metadata_snapshots` с `captured_at <= as_of`, не позже `as_of`, и возраст
  ≤ `verified_new_max_age_days` (180). Дата создания никогда не выводится из даты первой
  публикации видео или первого появления в базе. Для legacy-каналов без metadata history
  явный исторический `as_of` считает дату неизвестной (текущая строка `channels` не
  подставляется); обычный расчёт без `as_of` сохраняет legacy-fallback на текущую строку
  только при полном отсутствии истории. Миграция `0008` не создаёт фиктивную историю
  задним числом: первая версия появляется при следующем обновлении канала.
- `small_channel` — есть channel snapshot с `captured_at <= as_of` и известным
  `subscriber_count <= small_channel_max_subscribers` (100 000, явный настраиваемый
  порог). Без subscriber snapshot канал не считается маленьким, NULL не заменяется нулём.
- `recently_observed` — канал впервые появился в нашей базе (min из `channels.created_at`,
  первых channel/video metadata snapshots ≤ `as_of`) не позднее
  `recently_observed_max_days` (30) назад. Это **не** подтверждённо новый канал.
- `unknown` — данных недостаточно/не соответствует порогам.

Для каждой категории отдельно считаются каналы, видео, медиана просмотров, Outlier-видео,
доля успешных видео (`outlier == True` относительно собственного baseline канала/формата),
доля успешных каналов, каналы с повторяющимися Outlier-публикациями (≥2), динамика
views/day current vs previous и медианы. Категории не смешиваются в одну метрику.

### Историческая точность и provenance Opportunity Engine

- `OpportunityEngine.calculate(as_of)` вызывает Trend Engine с тем же `as_of`; видео с
  `published_at > as_of`, video snapshots/metadata snapshots с `captured_at > as_of`,
  channel snapshots и channel metadata snapshots с `captured_at > as_of` не используются.
  Metadata канала (`title`, `published_at`, `country`) ищется в
  `channel_metadata_snapshots <= as_of`; ретроактивное изменение `channels.published_at`
  после `as_of` не меняет исторический Opportunity Score и fingerprint.
- В `opportunity_runs` сохраняются `as_of`, `calculated_at`, `algorithm_version`,
  `trend_run_id`, `analytics_run_id`, `parameters`, `input_fingerprint`, `trend_ids`,
  `snapshot_ids` (video snapshots), `metadata_snapshot_ids`, `channel_snapshot_ids`,
  `channel_metadata_snapshot_ids`, счётчики и `limitations`. В `opportunities` —
  `trend_id`, `trend_key`, label, scores, components, declared/used weights,
  explanation, raw metrics (включая полный конкурентный и newcomer-анализ) и
  limitations.
- `run_key = sha256(as_of, algorithm_version, parameters, input_fingerprint)`;
  `input_fingerprint` включает `trend_run.run_key`, `explicit_as_of`, релевантные
  channel rows (`created_at <= as_of`), channel metadata snapshots и channel snapshots
  только `<= as_of`. Повторный расчёт идемпотентен; новые будущие данные не меняют
  прошлый run; разные параметры создают отдельный run.
- `opportunity_score_history` хранит score, potential, confidence, категорию,
  компоненты, веса, объяснение и ограничения для каждой opportunity; история по
  `trend_key` позволяет отслеживать изменение Opportunity Score во времени.
- `channel_metadata_snapshots` — отдельная история версий метаданных каналов (по аналогии
  с `video_metadata_snapshots`), записывается Repository при изменении эффективных
  метаданных (`title`, `published_at`, `country`), дедуплицируется по значению и не
  перезаписывает прошлые версии.

## Настройка AI Analyst (этап 6)

AI отключён по умолчанию (`AI_ENABLED=false`, effective provider `disabled`) и не
выполняет сетевых запросов. Детерминированные Evidence Builder, Metadata Intelligence,
Trend Explainer, Concept Generator и экспорт работают без ключей и без затрат.

Секреты читаются только из переменных окружения (не из `.env`, не из БД и не из
репозитория), хранятся как `SecretStr` и редактируются в ошибках/логах/`repr`.

```powershell
# OpenAI-compatible провайдер (пример переменных окружения, не коммитить секреты)
$env:AI_ENABLED="true"
$env:AI_PROVIDER="openai_compatible"   # disabled | openai_compatible | local
$env:AI_BASE_URL="https://your-provider.example/v1"
$env:AI_API_KEY="<your-key>"
$env:AI_MODEL="<your-model>"
$env:AI_ANALYSIS_LANGUAGE="en"         # ru | en | trend
$env:AI_CONCEPT_LANGUAGE="en"          # ru | en | trend | same_as_analysis

# Локальный OpenAI-compatible endpoint (сервер не запускается автоматически)
$env:AI_PROVIDER="local"
$env:AI_BASE_URL="http://127.0.0.1:11434/v1"
$env:AI_MODEL="local-model"
```

Проверка без сетевого запроса:

```powershell
python main.py ai config
python main.py ai provider
```

### Бюджеты AI

Значения по умолчанию (UTC):

| Лимит | Daily | Per-run |
|---|---:|---:|
| Requests | 50 | 10 |
| Input tokens | 200000 | 50000 |
| Output tokens | 100000 | 25000 |
| Cost | не задан | не задан |

Дополнительные переменные: `AI_DAILY_MAX_REQUESTS`, `AI_DAILY_MAX_INPUT_TOKENS`,
`AI_DAILY_MAX_OUTPUT_TOKENS`, `AI_RUN_MAX_REQUESTS`, `AI_RUN_MAX_INPUT_TOKENS`,
`AI_RUN_MAX_OUTPUT_TOKENS`, `AI_MAX_OUTPUT_TOKENS` (обязательно
`max_output_tokens <= run_max_output_tokens <= daily_max_output_tokens`),
`AI_TIMEOUT_SECONDS`, `AI_MAX_RETRIES`, `AI_TEMPERATURE`,
`AI_BUDGET_TIMEZONE` (по умолчанию `UTC`), `AI_TOKEN_RESERVATION_MODE`
(`byte_upper_bound` по умолчанию или `provider_tokenizer` только с реально переданным
tokenizer), `AI_INPUT_OVERHEAD_TOKENS`, `AI_ORIGINALITY_SIMILARITY_THRESHOLD` (0.30),
`AI_ORIGINALITY_MIN_CORPUS` (5).

Денежный лимит включается только при явном указании всех трёх параметров:
`AI_PRICE_INPUT_PER_MILLION`, `AI_PRICE_OUTPUT_PER_MILLION`, `AI_COST_CURRENCY`;
дополнительно можно задать `AI_DAILY_MAX_COST` и `AI_RUN_MAX_COST`. Без цен/валюты
стоимость не выдумывается и остаётся `NULL` (`cost_status=not_configured`).

Budget Guard хранит ledger в `ai_llm_calls`: перед каждым запросом резервирует бюджет
в атомарной SQLite-транзакции (`BEGIN IMMEDIATE`), повторные/параллельные процессы не
могут превысить лимит. Timeout/network/5xx после возможной отправки переводят запись в
`expired_consumed` (резерв не возвращается автоматически); поздний ответ обновляет ту
же запись и фиксирует overrun. Cache hit бюджет не расходует.

### Экспорт и backup

```powershell
python main.py ai export --analysis-id 1 --format json --output reports/analysis_1.json
python main.py ai export --run-id 1 --format markdown --output reports/analysis_1.md
python main.py ai backup --kind database --output data/backups/manual.sqlite
python main.py ai backup --kind stage6 --output data/backups/stage6_before_downgrade.sqlite
```

`ai backup` не выполняет downgrade и не изменяет рабочую БД; backup проверяется на
SQLite integrity, schema version, полную схему таблиц/колонок/индексов/FK/UNIQUE/CHECK,
количество строк и контрольные суммы. Восстановление и безопасный порядок операций:
см. [docs/OPERATIONS.md](docs/OPERATIONS.md).

## Настройка мониторинга (этап 7)

Мониторинг использует официальный Telegram Bot API long polling и существующие
YouTube-настройки/лимиты. Токен и Chat ID задаются в `.env` или process environment;
токен не выводится в CLI, логах, состоянии и ошибках. Управление принимается только от
`TELEGRAM_ALLOWED_CHAT_IDS`.

```powershell
# .env (не коммитить)
TELEGRAM_BOT_TOKEN=123456789:replace-with-BotFather-token
TELEGRAM_ALLOWED_CHAT_IDS=123456789
# Опционально: только для Telegram (http/https/socks5/socks5h), пусто = напрямую
TELEGRAM_PROXY_URL=
MONITOR_INTERVAL_MINUTES=30
MONITOR_ENABLED_BY_DEFAULT=false

python main.py monitor
```

После запуска отправь боту `/start`; `/stop` останавливает циклы, оставляя бота
доступным для команд. При недоступности `api.telegram.org` укажи доступный с этого
компьютера прокси в `TELEGRAM_PROXY_URL` (формат и примеры — в `.env.example` и
[docs/MONITORING.md](docs/MONITORING.md)); прокси применяется только к Telegram.
Основные пороги (полный список — в `.env.example` и
[docs/MONITORING.md](docs/MONITORING.md)):

| Переменная | По умолчанию | Назначение |
|---|---:|---|
| `ALERT_VIRAL_MIN_CONFIDENCE` | 0.60 | минимальная Data Confidence для Viral Alert |
| `ALERT_VIRAL_MIN_VELOCITY_PER_HOUR` | 100 | минимальная velocity/ч |
| `ALERT_TREND_STATUSES` | emerging,growing | статусы трендов для алерта |
| `ALERT_TREND_MIN_SCORE` | 55 | минимальный Trend Score |
| `ALERT_TREND_MIN_CONFIDENCE` | 0.50 | минимальная Data Confidence тренда (0–1) |
| `ALERT_OPPORTUNITY_CATEGORIES` | high,exceptional | категории Opportunity Alert |
| `ALERT_OPPORTUNITY_MIN_SCORE` | 65 | минимальный Opportunity Score |
| `ALERT_OPPORTUNITY_MIN_CONFIDENCE` | 0.55 | минимальная Evidence Confidence (0–1) |
| `ALERT_REPEAT_COOLDOWN_MINUTES` | 360 | минимальный интервал повторного алерта |
| `ALERT_REPEAT_MIN_VIEWS_GROWTH_PCT` | 50 | существенный рост просмотров для повтора |
| `ALERT_REPEAT_MIN_VELOCITY_CHANGE_PCT` | 50 | существенное изменение velocity |
| `ALERT_RETRY_BASE_SECONDS` / `MAX` | 60 / 3600 | backoff повторной отправки Telegram |

Создание бота через BotFather, получение Chat ID, лимиты бесплатной инфраструктуры,
восстановление после перезапуска и troubleshooting: [docs/MONITORING.md](docs/MONITORING.md).

## Надёжность API-клиента

Настраивается через `.env`: `REQUEST_TIMEOUT_SECONDS` (20), `MAX_RETRIES` (3),
`RETRY_BASE_DELAY_SECONDS` (1), `RETRY_MAX_DELAY_SECONDS` (30).

| Ошибка | Когда | Поведение |
|---|---|---|
| `QuotaExceededError` | `quotaExceeded`/`dailyLimitExceeded`, 403 с quota в сообщении, локальный guard | Без повторов; запуск останавливается |
| `AuthenticationError` | `keyInvalid`, `authError`, `accessNotConfigured`, `ipRefererBlocked`, 401, сообщение о неверном key | Без повторов; запуск останавливается |
| `RateLimitError` | 429, `rateLimitExceeded`, `userRateLimitExceeded` | Повтор с backoff |
| `TransientAPIError` | 5xx, сеть, timeout, некорректный JSON | Повтор с backoff |
| `InvalidRequestError` | прочие 4xx | Без повтора |

Каждая HTTP-попытка (включая повторы) проходит quota callback и учитывается. API-ключ
редактируется в исключениях, сохранённых ошибках, CLI и `repr`; исходное исключение
`requests` с URL не прикрепляется.

## Квоты

По умолчанию YouTube: `search.list` — отдельная квота 100 вызовов/сутки (1 за вызов);
остальные методы — 10 000 единиц/сутки; `videos.list`/`channels.list` — по 1 единице.
Сброс — полночь Pacific Time (PST/PDT).

Локальный предварительный guard: `SEARCH_DAILY_LIMIT` (100) и `GENERAL_DAILY_LIMIT`
(10000); перед каждой HTTP-попыткой суммируются счётчики `collection_runs` за текущие
тихоокеанские сутки. Вызов сверх лимита не отправляется. Это не распределённая
блокировка: при одновременных процессах возможна гонка; запуск, пересёкший полночь PT,
учитывается в дне старта.

## Отчёт и статистика запусков

`report` работает без API-ключа: показывает последний collection run, затем секции
аналитики (этап 3), затем прежние предварительные лиды. `runs` показывает историю
запусков сбора и расход квоты. Блок сбора:

```text
Run #12 [discover] status=partial, errors=1
  API attempts: search.list=6, videos.list=4, channels.list=3
  Search: queries=6, pages=8, unique videos found=150
  Results: videos new=40, videos updated=95, channels processed=12, items skipped=15
  Errors:
   - RateLimitError: ...
```

Счётчики (`collection_runs`): `search_list_calls`, `videos_list_calls`,
`channels_list_calls`, `search_queries_processed`, `search_pages_fetched`,
`videos_found`, `videos_new`, `videos_updated`, `channels_processed`, `items_skipped`.
Статусы: `completed`, `partial`, `failed`.

## База данных

SQLite + SQLAlchemy 2.x. Версия схемы — Alembic `0013` (`alembic_version`).

| Таблица | Назначение |
|---|---|
| `channels` | Метаданные канала + `tracked`; счётчиков нет |
| `videos` | Метаданные и признаки видео; счётчиков и `subscriber_count` нет |
| `video_snapshots` | Сырые измерения видео; NULL при отсутствии |
| `channel_snapshots` | Сырые измерения канала; NULL при отсутствии |
| `channel_metadata_snapshots` | История версий метаданных канала: `captured_at`, `title`, `published_at`, `country`, `run_id`; без фиктивной истории для старых строк |
| `video_metadata_snapshots` | История версий метаданных видео: `captured_at`, `format`, языки, `category_id`, `duration_seconds`, `title`, `tags`, `channel_id`, `run_id` |
| `search_queries` | Настраиваемые поисковые профили |
| `search_runs` | Выполнение поискового профиля: запрос, страницы, статус, ошибка |
| `video_search_hits` | Связь «поисковое выполнение → видео» с позицией/страницей |
| `collection_runs` | Запуски сбора, статусы, ошибки, счётчики API |
| `analytics_runs` | Расчёт analytics: `calculated_at`, `as_of`, версия алгоритма, период, порог, параметры |
| `video_metrics` | Расчётные метрики видео, confidence, причины, флаги, source/peer snapshot IDs, `metadata_snapshot_id`, `metadata_known` |
| `channel_baselines` | Baseline канала/формата: медианы, MAD, возраст, выборка, дата обновления |
| `trend_runs` | Запуск поиска трендов: `run_key`, `as_of`, версия, параметры, fingerprint, использованные видео/snapshots, ограничения |
| `trends` | Обнаруженная тематическая группа: ключ, метка, статус, Trend Score и компоненты, объяснение, оконные метрики, распределения |
| `trend_group_videos` | Состав группы и исторические доказательства: видео, канал, метаданные, similarity, matched keywords/tags/signals, метрики Analytics |
| `trend_score_history` | История Trend Score: `trend_key`, `as_of`, score, статус, компоненты, веса, объяснение, ограничения |
| `opportunity_runs` | Запуск Opportunity Engine: `run_key`, `as_of`, версия, `trend_run_id`, `analytics_run_id`, параметры, fingerprint, использованные trend/video/metadata/channel snapshot IDs и `channel_metadata_snapshot_ids`, ограничения |
| `opportunities` | Opportunity для тренда: категория, Opportunity/Potential/Evidence Confidence, компоненты, declared/used weights, объяснение, raw metrics, ограничения |
| `opportunity_score_history` | История Opportunity Score: `trend_key`, `as_of`, score, potential, confidence, категория, компоненты, веса, объяснение |
| `ai_runs` | Stage 6.1: запуск AI Analyst на одну цель (`run_key` + `attempt`, параметры, провайдер/модель, usage, стоимость `Numeric(18,6)`) |
| `ai_analyses` | Stage 6.1: результат анализа (summary, confidence, result, provenance, limitations), 1:1 к `ai_runs` |
| `ai_concepts` | Stage 6.1: канонические концепции с языкозависимым `concept_key`, priority, similarity warning, ручной review |
| `ai_analysis_concepts` | Stage 6.1: связь many-to-many analyses ↔ concepts со снимком на момент анализа |
| `ai_llm_calls` | Stage 6.1: ledger вызовов/резерваций бюджета (reserved/actual usage, статусы, expired_consumed, overrun, reconciliation) |
| `monitor_state` | Stage 7: singleton-состояние мониторинга (active, last/next cycle, ошибки, квота, non-secret настройки) |
| `monitor_cycles` | Stage 7: журнал циклов (статус, counts, quota_exhausted, YouTube/Telegram ошибки, summary) |
| `monitor_alerts` | Stage 7: история и очередь доставок алертов по event/chat (pending/sent, attempts, backoff, ошибки) |
| `monitor_alert_state` | Stage 7: дедупликация по `alert_key` (последний sent, metrics, cooldown, total_sent) |
| `telegram_updates` | Stage 7: обработанные `update_id` Telegram (защита от повторного исполнения команд) |
| `thumbnail_assets` | Stage 8.1: метаданные content-addressed thumbnail-файлов (SHA-256, путь, размер, MIME, размеры) |
| `video_thumbnail_observations` | Stage 8.1: неизменяемая история URL/content наблюдений превью (`url_observed`, `available`, `not_modified`, ошибки) |
| `video_feature_records` | Stage 8.1–8.2: версионируемые признаки с provenance, `input_as_of`, `strict_as_of_eligible`, `result_hash` |
| `analysis_jobs` | Stage 8.1: durable очередь задач с dedupe, приоритетом, lease и fencing token `lease_token` |
| `stage8_budget_reservations` | Stage 8.2: резервы и фактическое потребление Budget Guard (active/committed/released/expired) |
| `stage8_budget_events` | Stage 8.2: append-only журнал решений Budget Guard (reserved/denied/committed/released/expired/renewed/consumed) |
| `alembic_version` | Версия схемы |

Сырые snapshots и расчётные таблицы разделены: analytics только читает snapshots и
пишет в собственные таблицы. Правила снимков этапа 1 сохранены: NULL вместо
неизвестного, нет статистики — нет снимка, один снимок на сущность за запуск,
дедупликация одинаковых значений между запусками (`SNAPSHOT_DEDUP_MINUTES`), UTC.

## Миграции

- `0001` — baseline старого MVP.
- `0002` — нормализованная схема: отдельные снимки, NULL-семантика, `collection_runs`;
  безопасная миграция старой БД, транзакционный DDL.
- `0003` — Stage 2: `search_queries`, `video_search_hits`, расширенные метаданные видео,
  `channels.tracked`, счётчики запусков, поля `search_runs`.
- `0004` — Stage 3: `analytics_runs`, `video_metrics`, `channel_baselines`. Существующие
  таблицы и данные не изменяются; расчётные таблицы создаются пустыми.
- `0005` — Stage 3.1: `video_metadata_snapshots` и поля `video_metrics.metadata_snapshot_id`,
  `metadata_known`. Существующие видео не получают фиктивную историю метаданных;
  существующие строки `video_metrics` сохраняются (`metadata_known = 1` по умолчанию).
- `0006` — Stage 4: `video_metadata_snapshots.tags` (NULL для старых версий, без
  фиктивных тегов) и таблицы `trend_runs`, `trends`, `trend_group_videos`,
  `trend_score_history`. Существующие таблицы и данные не переписываются; новые
  таблицы создаются пустыми.
- `0007` — Stage 5: таблицы `opportunity_runs`, `opportunities`,
  `opportunity_score_history`. Существующие таблицы и данные не переписываются; новые
  таблицы создаются пустыми; миграции `0001–0006` не изменялись.
- `0008` — Stage 5 audit: таблица `channel_metadata_snapshots` (история метаданных
  каналов) и колонка `opportunity_runs.channel_metadata_snapshot_ids`. Существующие
  каналы и расчёты не переписываются; фиктивная история задним числом не создаётся;
  миграции `0001–0007` не изменялись.
- `0009` — Stage 6.1: таблицы `ai_runs`, `ai_analyses`, `ai_concepts`,
  `ai_analysis_concepts`, `ai_llm_calls`. Только новые таблицы Stage 6; таблицы и данные
  Stage 1–5 не изменяются. `downgrade 0009 → 0008` удаляет Stage 6 таблицы/данные, но
  сохраняет Stage 1–5; перед downgrade предусмотрен проверяемый backup
  (`discovery.ai.backup.create_stage6_backup`); миграции `0001–0008` не изменялись.
- `0010` — Stage 6.2/final audit: DB CHECK constraints для ledger и денежных границ
  (`ai_llm_calls`: status, неотрицательность, Numeric(18,6) money range, actual >=
  reserved, overrun consistency, state consistency; `ai_runs.estimated_cost` range).
  Данные и таблицы Stage 1–6 не переписываются; миграции `0001–0009` не изменялись.
- `0011` — Stage 7: новые таблицы `monitor_state`, `monitor_cycles`, `monitor_alerts`,
  `monitor_alert_state`, `telegram_updates`. Существующие таблицы/данные Stage 1–6 не
  изменяются; `downgrade 0011 → 0010` удаляет только таблицы мониторинга, сохраняя
  историю Stage 1–6. Миграции `0001–0010` не изменялись.
- `0012` — Stage 8.1 Data Foundation: nullable `description`/`topic_categories` в
  `video_metadata_snapshots` (старые строки остаются NULL, backfill отсутствует) и
  новые таблицы `thumbnail_assets`, `video_thumbnail_observations`,
  `video_feature_records`, `analysis_jobs`. `downgrade 0012 → 0011` удаляет только
  объекты Stage 8.1 и сохраняет данные Stage 1–7. Миграции `0001–0011` не изменялись.
- `0013` — Stage 8.2 Budget Guard: таблицы `stage8_budget_reservations` и
  `stage8_budget_events` с CHECK-ограничениями и индексами. `downgrade 0013 → 0012`
  удаляет только объекты Stage 8.2, сохраняя Stage 1–7 и Stage 8.1. Миграции
  `0001–0012` не изменялись; backup-файлы схем `0009–0013` проверяются
  `verify_stage6_backup`.

```powershell
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic current      # 0013 (head)
.\.venv\Scripts\python.exe -m alembic check
```

Перед миграцией рабочей базы используй проверяемый backup
(`python main.py ai backup --kind database --output ...` или
`discovery.ai.backup.create_database_backup`). `downgrade` ниже `0010` удаляет CHECK
constraints ledger; ниже `0009` — таблицы AI Analyst; ниже `0008` удаляет историю
метаданных каналов и колонку `channel_metadata_snapshot_ids`; ниже `0007` удаляет
таблицы Opportunity Engine; ниже `0006` удаляет таблицы трендов и колонку
`video_metadata_snapshots.tags`; ниже `0005` — историю метаданных видео и поля
`video_metrics`; ниже `0004` — таблицы аналитики; ниже `0003` — поля/таблицы Stage 2;
ниже `0002` — историю каналов и `collection_runs`. `downgrade` ниже `0013` удаляет
объекты Stage 8.2 Budget Guard; ниже `0012` удаляет объекты Stage 8.1 (миниатюры,
признаки, очередь задач) и новые поля metadata snapshots;
ниже `0011` удаляет таблицы мониторинга (история алертов/состояние мониторинга), ниже `0010` удаляет CHECK
constraints ledger; ниже `0009` — таблицы AI Analyst; ниже `0008` удаляет историю
метаданных каналов и колонку `channel_metadata_snapshot_ids`; ниже `0007` удаляет
таблицы Opportunity Engine; ниже `0006` удаляет таблицы трендов и колонку
`video_metadata_snapshots.tags`; ниже `0005` — историю метаданных видео и поля
`video_metrics`; ниже `0004` — таблицы аналитики; ниже `0003` — поля/таблицы Stage 2;
ниже `0002` — историю каналов и `collection_runs`. Сырые snapshots видео, каналы,
тренды и данные Stage 1–6 при откате Stage 7 сохраняются. Downgrade рабочей БД не
выполняй; проверяй downgrade/upgrade только на временной копии.

## Backup, восстановление и типичные ошибки

- Универсальный backup перед миграцией: `python main.py ai backup --kind database
  --output data/backups/pre_migration.sqlite` (или
  `discovery.ai.backup.create_database_backup`). Проверяются SQLite integrity, schema
  version, таблицы/строки/контрольные суммы; WAL-источник читается через SQLite backup
  API без удаления source sidecars.
- Backup перед downgrade Stage 6: `--kind stage6` / `create_stage6_backup` дополнительно
  проверяет полную схему Stage 6 (`0009`/`0010`): таблицы, колонки/типы, индексы, FK,
  UNIQUE/CHECK, counts/checksums. Фиктивная схема из одних имён таблиц отклоняется.
- Восстановление: остановить CLI-процессы, скопировать backup-файл на отдельный путь,
  открыть его как SQLite БД (проверить `PRAGMA integrity_check` / `foreign_key_check`),
  при необходимости обновить `DATABASE_PATH`; рабочую БД не перезаписывать без
  предварительного backup. Подробнее — `docs/OPERATIONS.md`.
- Типичные ошибки:
  - `YouTube API key is missing` — заполнить `YOUTUBE_API_KEY` в `.env`/env или
    использовать офлайн-команды (`migrate`, `analytics`, `trends`, `opportunities`,
    `report`, `ai ...`);
  - `AI configuration error` — проверить `python main.py ai config`, лимиты
    `max_output_tokens <= run <= daily`, пары цен/валюты, URL/модель/ключ провайдера;
  - provider `rate_limited`/`timeout`/`5xx` — запуск продолжится в deterministic fallback,
    а ledger покажет `rate_limited`/`expired_consumed`; проверить `ai usage`/`ai budget`;
  - `no such table`/schema mismatch — выполнить `python main.py migrate` и
    `alembic current`/`alembic check`;
  - `Trend/Opportunity not found` — сначала выполнить `analytics`, `trends`,
    `opportunities` на нужном `as_of`.

## Ограничения YouTube API и текущей реализации

- YouTube API не даёт надёжного признака Shorts/ориентации; `format` — эвристика по
  длительности. `short_candidate` не является подтверждённым Shorts.
- `defaultLanguage` / `defaultAudioLanguage` — необязательные авторские поля; реальный
  язык аудио/субтитров не определяется.
- `likeCount`, `commentCount`, `subscriberCount` могут отсутствовать/быть скрыты; это
  NULL. `topicDetails.topicCategories` доступен не для всех видео.
- Удалённые/приватные/недоступные видео и каналы отсутствуют в ответах API и считаются
  `skipped`. Максимум 50 ID за `videos.list`/`channels.list`, 50 результатов на страницу
  `search.list`. Доход, RPM, удержание, демография и чужая история просмотров недоступны.
- Analytics:
  - velocity — средняя между наблюдениями; равномерность роста внутри интервала не
    предполагается и не измеряется;
  - порог `rapid_velocity_per_hour` (100/h), стабильный band acceleration (±10%),
    Outlier threshold 3.5, stale 24h, minimum span 1h, baseline window 365 дней,
    минимум 5 публикаций — параметры этапа 3 по умолчанию; они сохраняются в
    `analytics_runs.parameters` и могут быть изменены в `AnalyticsConfig`;
  - Outlier требует минимума 5 peers после leave-one-out (обычно 6 публикаций в группе);
    при `MAD = 0` score NULL;
  - `channel_snapshots` в формулах этапа 3 не участвуют (метрики subscriber/канального
    роста не входят в Stage 3); таблица остаётся источником для следующих этапов;
  - исторический пересчёт (`as_of`) использует snapshots и метаданные только с
    `captured_at <= as_of`; при отсутствии версии метаданных на `as_of` текущие значения
    не подставляются (`metadata_known = FALSE`, `missing_metadata`, cap 0.40);
  - старые видео без истории метаданных получают первую версию только при следующем
    обновлении; обычный расчёт без `as_of` для них использует текущую строку `videos`
    как legacy-fallback, исторический расчёт с `as_of` — никогда;
  - видео с `format = unknown` или без метаданных на `as_of` не участвуют в Channel
    Baseline и Outlier-сравнениях (включая peer-выборки); Velocity/Acceleration для них
    по-прежнему считаются по snapshots;
  - `analytics` и `report` создают новый `analytics_runs` при каждом вызове; старые
    расчёты не перезаписываются, но накопление большого числа запусков потребует
    очистки/архивирования в следующих этапах;
  - `report` вызывает расчёт аналитики и потому пишет в расчётные таблицы (сырые данные
    не меняет);
  - `MAX_SEARCH_QUERIES` берёт первые по `id` активные профили; локальный quota guard —
    предварительный, без межпроцессной атомарности.
- Trend Discovery:
  - группы строятся только по метаданным (заголовок, теги, категория, формат, язык,
    длительность); это не анализ содержания видео, не доказательство копирования и не
    причинно-следственная связь;
  - нормализация без стемминга/лемматизации и без внешних NLP/LLM-библиотек: разные
    словоформы могут не совпасть; для CJK используются символьные биграммы;
  - транзитивная связность графа может объединять видео через цепочку разных сигналов;
    порог `min_edge_score` и семантический gate снижают, но не исключают это;
  - trending-метрики считаются в `lookback_days=60`; более старые публикации в группу
    и сравнение не входят; Trend Score использует primary-окно `7d`, а `24h`/`30d`
    доступны в `windows` и состоянии `established`;
  - `outlier_density` и `view_growth` могут отсутствовать (нет baseline/истории) и тогда
    исключаются из Trend Score с перенормировкой весов; это фиксируется в explanation;
    отсутствие метаданных на `as_of` исключает видео из групп полностью;
  - при `insufficient_data` `trend_score = NULL`, а не 0; статус и причины хранятся в
    `explanation`/`limitations`;
  - группы с числом каналов меньше `min_channels_per_trend` отбрасываются; при
    `min_channels_per_trend=1` Channel Spread всё равно резко снижает вклад одного канала;
  - `trends` создаёт новый `trend_runs` для каждого нового `as_of`/fingerprint/параметров,
    но повторный расчёт с теми же параметрами и неизменными данными переиспользует run;
  - `trend_key` основан на top-сигнатурах; при совпадении ключей внутри одного run
    добавляется суффикс из состава, история по `trend_key` может не связать существенно
    изменившийся состав группы;
  - `channel_snapshots` (subscriber/total views канала) в Stage 4 не используются:
    распространение оценивается по историческим `channel_id` публикаций;
  - накопление большого числа `analytics_runs`/`trend_runs` требует очистки/архивации
    в следующих этапах.
- Opportunity Engine:
  - Opportunity Score — ранжирование по имеющимся сигналам, а не прогноз виральности,
    дохода или гарантия успеха; `outlier`/`rapid_growth` относительно собственного
    baseline канала не гарантируют повторяемость;
  - каналы классифицируются только по доступным данным: дата создания берётся из
    исторических `channel_metadata_snapshots <= as_of`; для legacy-каналов без истории
    явный исторический `as_of` не подставляет текущую строку `channels`, а обычный
    расчёт без `as_of` использует текущую строку только при полном отсутствии истории;
    без subscriber snapshot канал не считается маленьким; порог
    `small_channel_max_subscribers = 100000` — явный конфигурируемый порог, а не
    универсальная истина;
  - `channels.created_at` и `first_observed_at` используются только для категории
    `recently_observed` (первое появление в базе), а не как дата создания канала;
  - `recently_observed` означает первое появление в нашей базе и не равно новому каналу;
    недавно обнаруженные каналы не учитываются в Newcomer Success;
  - Outlier/повторяемость зависят от накопленной истории snapshots и baseline (минимум
    5 peers); у новых каналов и нишевых форматов часто недостаточно данных — тогда
    `newcomer_success = NULL` (недоступность измерения, не неудача), веса перенормируются,
    а Evidence Confidence снижается; перспективный молодой тренд не исключается из
    рейтинга, но ограничивается coverage/confidence caps;
  - Competition view shares/HHI/top-3 считаются только по period views за 30-дневное
    окно (или нормированным двум snapshots внутри окна); при отсутствии period-view
    истории концентрация просмотров = NULL с перенормировкой весов, lifetime views не
    подставляются. Для очень короткой истории (`< competition_min_views_span_hours`)
    period views не экстраполируются;
  - при неполном наборе компонентов `coverage_cap = 100 * component_weight_coverage`
    ограничивает итоговый Opportunity Score, а `exceptional` требует полного покрытия
    компонентов; результаты с разным набором компонентов следует сравнивать с учётом
    `component_weight_coverage`, `weights_used`, `coverage_cap` и Evidence Confidence;
  - Entry Accessibility использует только наблюдаемые метаданные; техническая сложность
    и стоимость производства не выводятся из названия/тегов и остаются `unknown`;
  - `format = short_candidate` — эвристика по длительности, не подтверждённый Shorts;
  - Market Stability опирается на равные окна 24ч/7д/30д; при отсутствии предыдущей
    активности применяется `stability_no_history_cap=40`, при сильном fade risk итог
    ограничивается `non_fade`; это не прогноз будущего спроса;
  - Data Confidence — качество данных, а не вероятность успеха; caps и низкий confidence
    могут сделать `opportunity_score = NULL` даже при высоком Potential Score; такой
    Potential Score помечается `(unconfirmed)` и не является подтверждённой рекомендацией;
  - `opportunities` создаёт новый `opportunity_runs` при каждом новом `as_of`,
    параметрах или fingerprint; старые расчёты не перезаписываются; накопление большого
    числа запусков потребует очистки/архивации в следующих этапах;
  - `Trend Score`/`Opportunity Score` сами по себе не генерируют идеи роликов: это
    задача Stage 6 AI Analyst (Concept Generator на основе метаданных-паттернов);
  - Opportunity Engine теперь передаёт в Data Confidence только snapshots видео
    текущего тренда (устранено O(trends × videos) сканирование и попадание чужих
    snapshot ID в provenance); это не меняет формулу компонента.
- AI Analyst:
  - выводы основаны на метаданных и статистике, а не на содержании видео: сюжет,
    монтаж, визуальная механика, юмор, сценарий и производственный процесс не
    определяются; `production_method` остаётся `unknown`;
  - `audience_fit` остаётся `NULL`, аудитория — только гипотеза;
  - `Priority Score` — приоритет тестирования, не вероятность успеха; ожидаемые
    просмотры, доход, RPM и стоимость не оцениваются;
  - OriginalityGuard сравнивает только текст (n-граммы) и не гарантирует юридическую или
    концептуальную оригинальность;
  - LLM не может назначать себе grounding validity/confidence; при недоступности или
    ошибке провайдера используется детерминированный fallback, а ошибка/бюджетный лимит
    фиксируются в `ai_errors` и model metadata;
  - реальные AI-запросы не выполняются, пока явно не включены `AI_ENABLED=true` и
    валидный провайдер; денежный лимит без явных цен не рассчитывается;
  - локальный quota guard YouTube остаётся предварительным внутри процесса;
    межпроцессная атомарность для YouTube квоты не поддерживается (в отличие от AI Budget
    Guard, который использует SQLite-транзакции).
- Локальный мониторинг + Telegram (Stage 7):
  - мониторинг работает только пока запущен процесс `python main.py monitor` и компьютер
    не спит; VPS/облачный scheduler/Telegram-инфраструктура не используются;
  - Telegram Bot API бесплатен, но требует интернет и валидный токен; при недоступности
    Telegram алерты остаются в очереди `monitor_alerts` и повторяются с backoff, а
    мониторинг продолжает работать;
  - уведомления основаны на метаданных/статистике Stage 3–5, а не на просмотре
    видеоконтента; это не прогноз виральности/дохода;
  - стартовый health-check YouTube расходует один `videos.list` вызов (учитывается в
    `collection_runs` как `monitor_check` и локальном quota guard);
  - SQLite — один writer: не запускай одновременно несколько пишущих CLI-процессов;
    защита от второго `monitor` реализована lock-файлом, но YouTube quota guard не
    распределённый между разными командами;
  - `TELEGRAM_ALLOWED_CHAT_IDS` — единственный барьер доступа к управлению; используй
    приватный чат/личный Chat ID и не добавляй посторонних;
  - `TELEGRAM_PROXY_URL` применяется только к Telegram Bot API (HTTP/HTTPS/SOCKS5);
    прокси должен быть доступен с компьютера мониторинга, его URL/логин/пароль не
    выводятся в CLI/логи/ошибки и не сохраняются в БД;
  - реальные Telegram/YouTube запросы не проверялись live в тестах/аудите: все
    автоматические тесты используют mock/fake API, реальный запуск требует
    пользовательских `TELEGRAM_BOT_TOKEN` и `YOUTUBE_API_KEY`.

## Тестирование

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Тесты работают без сети и реального API-ключа: `FakeClient`/`FakeSession`, временные
SQLite-БД. Покрыты Collector этапа 2 и Analytics этапа 3: velocity на двух/нескольких
snapshots, разные интервалы, окна, одинаковые timestamps, уменьшение счётчика,
acceleration вверх/вниз/stable/unknown, channel baseline и разделение форматов,
Outlier Score, недостаточная выборка, нулевой MAD, Data Confidence и все коды причин,
stale/missing/anomaly, исторический `as_of` без будущих snapshots и метаданных, история
версий метаданных (дедупликация, смена формата без переписывания старых расчётов,
исключение видео без метаданных/с unknown-форматом из сравнений), флаги Viral Detection,
CLI-фильтры/сортировки/пустая БД, миграции `0001→0002→0003→0004→0005→0006`.
Дополнительно покрыты Trend Discovery: нормализация заголовков и тегов, извлечение
ключевых слов/фраз, сравнение похожих видео, защита от одного общего слова, минимальные
размер и число каналов, окна 24h/7d/30d, рост публикаций и просмотров, Channel Spread
(20 видео одного канала против 15 видео 10 каналов), Trend Score и все пять статусов,
недостаточная история, отсутствующие метаданные, исключение будущих video/metadata
snapshots при `as_of`, идемпотентность повторного расчёта, CLI без API-ключа, детали
тренда и миграция `0006`; `alembic check`.
Дополнительно покрыт Opportunity Engine: HHI/концентрация/топ-3 доли и Competition Level,
отсутствующие channel snapshots без подмены нулями, разделение `verified_new` /
`small_channel` / `recently_observed` / `unknown` и приоритеты классификации, Newcomer
Success (включая исключение `recently_observed` и отсутствие evaluable-результатов), Entry
Accessibility (только метаданные, `production_complexity=unknown`), Market Stability
(устойчивый рост vs всплеск без истории vs резкое затухание), Data Confidence и caps,
Trend Momentum, Potential Score, перенормировка весов при отсутствии компонентов,
недостаточная история, ограничение/обнуление итогового балла при низкой достоверности,
исторический `as_of` с исключением будущих video/metadata/channel snapshots, идемпотентность,
история Opportunity Score, миграция `0006 → 0007`, CLI без API-ключа (список, фильтры,
сортировка, детали, пустая БД, некорректные опции).
Дополнительно покрыт аудит Stage 5: period views вместо lifetime views и нормировка
частичного интервала, отсутствие period-view истории без подмены lifetime, разделение
неизмеримого NULL и измеренного нулевого успеха, `unavailable_signals` вместо
негативных сигналов, ретроактивное изменение `channels.published_at` и channel metadata
без влияния на исторический score, отсутствие фиктивной истории каналов, legacy-fallback
только для обычного расчёта, дедупликация `channel_metadata_snapshots`, coverage cap и
ограничение `exceptional` полным покрытием, маркировка неподтверждённого Potential Score,
миграции `0006 → 0007 → 0008`; все тесты без реальных API-запросов.
Stage 6.1 и Stage 6 AI Analyst: конфигурация (disabled по умолчанию, env-only секреты,
лимиты, Decimal-цены), полиморфные claims/JSON roundtrip, строгие projections,
Decimal/Numeric(18,6), BudgetReservation инварианты и DB CHECK, Evidence Builder с
as_of-изоляцией и fingerprint, Metadata Intelligence (n>=5/channels>=2, insufficient
history не подтверждает паттерны), Confidence/Grounding (включая semantic unit abuse и
invalid в знаменателе), Multi-Source (Jaccard 0.30/containment 0.60/CJK), Trend
Explainer, Concept Generator, OriginalityGuard, Idea Prioritizer, провайдеры (Fake,
OpenAI-compatible mock HTTP, Local, Disabled, retry, malformed JSON, redaction), Budget
Guard (конкуренция нескольких SQLite-соединений, UTC rollover, expired/late/duplicate
callbacks, overrun, отсутствие цен, ledger после удаления run), persistence/cache/
regeneration, JSON/Markdown export, CLI, backup/restore.

Финальный аудит Stage 1–6 добавил: полный end-to-end сценарий Collector → mock API → snapshots →
Analytics → Trends → Opportunities → Evidence → Metadata → Multi-Source → Explainer →
Grounding → Concepts → Originality → Priority → persist/cache/regenerate/export/CLI;
regression-тесты на утечку future snapshot IDs/метаданных в Evidence и report,
недостаточную историю success-меток, сохранение метаданных при неполном повторном API-
ответе, backup restore на отдельную БД, multi-connection Budget Guard. Все тесты
используют временные БД и не выполняют реальных YouTube/AI-запросов.

Stage 7 покрыт тестами: миграция `0010 ↔ 0011` с сохранением данных и новые таблицы,
конфигурация/секреты/lock, официальный Telegram-клиент (long polling, errors, redaction),
Alert Engine (Viral/Trend/Opportunity, пороги, unknown vs 0, cooldown/повтор при
существенном изменении), authorization Chat ID, dedupe update_id, команды `/start`,
`/stop`, `/status`, `/help`, `/last`, `/stats` без перезапуска, полный цикл
Collector→Analytics→Trends→Opportunities→Alerts→Telegram на fake API, остановка/запуск
loop, защита от одновременных циклов, повторная отправка после временной ошибки Telegram,
ошибки YouTube API и исчерпание квоты с уведомлением, перезапуск с сохранённой историей
и отсутствием повторной отправки старых находок. Реальные Telegram/YouTube запросы в
тестах не выполняются.

## Структура

```text
main.py                         CLI: сбор, queries, analytics, trends, opportunities, report, runs, ai ...
discovery/
  config.py                     Pydantic Settings
  timeutils.py, redaction.py    UTC и удаление секретов
  collector/                    YouTube API клиент, quota, parsers, Collector
  analytics/
    metrics.py                  Velocity, Acceleration, Data Confidence, Viral flags
    baseline.py                 медианы, MAD, Channel Baseline, Outlier Score
    engine.py                   AnalyticsEngine, AnalyticsConfig, персистентность
    selection.py                фильтры и сортировки выдачи
    report.py                   legacy-лиды (теперь с as_of)
    scoring.py                  старая предварительная эвристика (не Opportunity Score)
  trends/
    config.py                   TrendConfig: все пороги, веса, окна и статусы
    text.py                     нормализация заголовков/тегов, stopwords/noise, keywords/phrases
    grouping.py                 similarity-граф, защита от одного слова, тематические группы
    scoring.py                  окна 24h/7d/30d, компоненты, Trend Score, статусы
    selection.py                фильтры/сортировка списка трендов
    engine.py                   TrendEngine: as_of, fingerprint, идемпотентность, детали
  opportunities/
    config.py                   OpportunityConfig: веса, пороги категорий, caps, классификация каналов
    competition.py              CompetitionAnalyzer: HHI, доли топ-3, распределение, участники
    newcomers.py                NewcomerAnalyzer: verified_new/small_channel/recently_observed/unknown
    components.py               Trend Momentum, Newcomer Success, Entry, Stability, Data Confidence
    scoring.py                  Potential Score, Evidence Confidence, Opportunity Score, категории, сигналы
    selection.py                фильтры/сортировка списка возможностей
    engine.py                   OpportunityEngine: as_of, fingerprint, идемпотентность, история, детали
  ai/
    config.py                   AIConfig/AIProviderConfig: disabled default, провайдеры, лимиты, Decimal-цены
    contracts.py                Pydantic-контракты Stage 6 (AIRequest/Response, AnalysisResult, Concept, Budget...)
    evidence.py                 Evidence Builder, as_of-фильтрация, provenance, fingerprint
    metadata_intelligence.py    детерминированный анализ заголовков/видео/каналов и паттернов
    confidence.py, grounding.py Confidence System и независимая проверка grounding
    multi_source.py             Union-Find, Jaccard/containment, CJK bigrams
    trend_explainer.py          Trend Explainer (deterministic + grounded LLM additions)
    concepts.py                 Concept Generator
    originality.py              OriginalityGuard
    prioritizer.py              Idea Prioritizer
    providers.py                Disabled/Fake/OpenAI-compatible/Local провайдеры
    budget.py                   persistent атомарный Budget Guard
    service.py                  pipeline, cache, persistence, regeneration, export service
    export.py                   JSON/Markdown отчёты
    backup.py                   create_database_backup / create_stage6_backup / verify_stage6_backup
    content.py                  interface-only Content Intelligence (без анализа контента)
  monitoring/
    config.py                   MonitoringSettings: Telegram, интервал, пороги алертов, cooldown/retry
    telegram.py                 официальный Bot API клиент: getMe/getUpdates long polling/sendMessage
    bot.py                      TelegramPoller: long polling, авторизация chat ID, dedupe update_id, backoff
    alerts.py                   Alert Engine для Viral/Trend/Opportunity + форматирование сообщений
    store.py                    состояние, циклы, история/очередь алертов, dedupe state, Telegram updates
    lock.py                     межпроцессный lock-файл (Windows msvcrt / POSIX fcntl)
    runtime.py                  MonitorRuntime: /start /stop, цикл Collector→Analytics→Trends→Opportunities→Alerts
  patterns/
    config.py                   Stage8Config: storage/queue/worker/budget/vision limits (S8_*)
    features.py                 FeatureStore: версионируемые неизменяемые признаки, as_of
    jobs.py                     AnalysisJobStore: очередь, claim/lease, fencing token, retry/recovery
    budget.py                   BudgetGuard: атомарные резервы/расходы/истечение и журнал
    extractors.py               детерминированные фактические image/metadata признаки
    handlers.py                 thumbnail_fetch / extract_* job handlers
    worker.py                   Stage8Worker: heartbeat, ограниченный параллелизм, graceful stop
    pipeline.py                 Stage8Scheduler: Collector-данные → analysis_jobs
    adapters.py                 отключённый по умолчанию тяжёлый vision adapter boundary
  vision/
    images.py                   Pillow validation/декодирование, лимиты и bomb protection
    thumbnails.py               allowlist URL, bounded fetcher, content-addressed storage, reconcile
  database/                     ORM, Repository, сессии, миграции
alembic/versions/               0001 legacy, 0002 normalized, 0003 collector, 0004 analytics,
                                0005 metadata history, 0006 trend discovery,
                                0007 opportunity engine, 0008 channel metadata history,
                                0009 AI Analyst foundation, 0010 AI ledger CHECK constraints,
                                0011 local monitoring + Telegram,
                                0012 Stage 8.1 data foundation (thumbnails/features/jobs),
                                0013 Stage 8.2 Budget Guard (reservations/events)
docs/STAGE8.md                  Stage 8.1–8.2: foundation, extraction, worker, budget, limits, recovery
docs/OPERATIONS.md               безопасный первый запуск, эксплуатация, backup/restore, диагностика
docs/MONITORING.md               BotFather, Chat ID, .env, команды, алерты, перезапуск и ограничения
tests/                          pytest + mock API + end-to-end/audit/regression fixtures
logs/                           зарезервировано
```

## Следующие этапы (не реализованы)

- Web Dashboard, APScheduler/автоматический запуск, подготовка к VPS/распределённой
  инфраструктуре (сейчас мониторинг локальный и работает, пока запущен процесс
  `python main.py monitor`).
- Content Intelligence (реальные транскрипты/файлы/лицензированные материалы) и
  мультимодальный AI.
- Stage 8.3+ Viral Pattern Intelligence: OCR/embeddings/визуальные признаки,
  сравнение успешных видео с контрпримерами, поиск общих механик и обоснованные
  гипотезы. Текущий Stage 8.1–8.2 только собирает фактические признаки и
  инфраструктуру; Detection вирусных паттернов ещё не реализовано.
- Автоматические прогнозы дохода/RPM/просмотров сознательно не реализованы.

Реальные запросы к YouTube API и AI API, а также реальные Telegram-сообщения при
разработке, тестировании и аудите не выполнялись: мониторинг проверен только через
fake/mock Telegram и YouTube API.
