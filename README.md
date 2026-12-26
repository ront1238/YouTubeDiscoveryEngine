# YouTube Discovery Engine — этап 4 (Trend Discovery Engine)

Локальное Python-приложение для сбора публичных данных YouTube через YouTube Data API v3,
накопления истории статистики в SQLite, расчёта динамики роста видео и обнаружения
формирующихся тематических трендов.

Текущий этап — Trend Discovery Engine: группировка видео по историческим метаданным,
анализ публикационной и просмотровой динамики в окнах 24ч/7д/30д, распространение между
независимыми каналами, отдельный объяснимый Trend Score 0–100 и CLI `trends`.
Все расчёты воспроизводимы по `as_of`, версии алгоритма, параметрам и исходным ID.

> AI Analyst, Telegram Bot, APScheduler и финальный Opportunity Score не реализованы.
> `rapid_growth` / `accelerating` / `outlier` и `Trend Score` — разные отдельные
> сигналы; ни один из них не является Opportunity Score или прогнозом дохода.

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
`runs`, `queries`, `analytics`, `trends`) ключ не нужен. Runtime-зависимости находятся в
`requirements.txt` (SQLAlchemy, Alembic, Pydantic Settings, requests, tzdata).

## Быстрый старт

CLI автоматически применяет миграции перед выполнением команды.

```powershell
python main.py migrate                  # миграции; текущая ревизия 0006
python main.py queries list             # поисковые профили
python main.py discover                 # сбор новых видео и каналов
python main.py refresh                  # известные каналы + видео
python main.py channels                 # только отслеживаемые каналы
python main.py analytics                # расчёт и рейтинг аналитики (офлайн)
python main.py trends                   # обнаружение и просмотр трендов (офлайн)
python main.py report                   # последний запуск + аналитика + предварительные лиды
python main.py runs --limit 10          # история запусков и расход квоты
python main.py run                      # discover, refresh, analytics, report (нужен ключ)
```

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

SQLite + SQLAlchemy 2.x. Версия схемы — Alembic `0006` (`alembic_version`).

| Таблица | Назначение |
|---|---|
| `channels` | Метаданные канала + `tracked`; счётчиков нет |
| `videos` | Метаданные и признаки видео; счётчиков и `subscriber_count` нет |
| `video_snapshots` | Сырые измерения видео; NULL при отсутствии |
| `channel_snapshots` | Сырые измерения канала; NULL при отсутствии |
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

```powershell
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic current      # 0006 (head)
.\.venv\Scripts\python.exe -m alembic check
```

Перед миграцией рабочей базы делай резервную копию файла БД. `downgrade` ниже `0006`
удаляет таблицы трендов и колонку `video_metadata_snapshots.tags`; ниже `0005` —
историю метаданных и поля `video_metrics`; ниже `0004` — таблицы аналитики; ниже
`0003` — поля/таблицы Stage 2; ниже `0002` — историю каналов и `collection_runs`.
Сырые snapshots видео при откате `0006`/`0005`/`0004` сохраняются.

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

## Структура

```text
main.py                         CLI: сбор, queries, analytics, trends, report, runs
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
  database/                     ORM, Repository, сессии, миграции
alembic/versions/               0001 legacy, 0002 normalized, 0003 collector, 0004 analytics,
                                0005 metadata history, 0006 trend discovery
tests/                          pytest + mock API + analytics/trends fixtures
logs/                           зарезервировано
```

## Следующие этапы (не реализованы)

- Финальный Opportunity Score 0–100 с весами, Channel Growth/Repeatability, AI Analyst,
  Telegram Bot, APScheduler и подготовка к VPS.

Реальные запросы к YouTube API при разработке и тестировании этапов 3, 3.1 и 4 не выполнялись.
