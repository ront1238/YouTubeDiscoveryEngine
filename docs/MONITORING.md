# Локальный мониторинг и Telegram-уведомления

Stage 7 добавляет режим непрерывного локального мониторинга:

```powershell
.\.venv\Scripts\python.exe main.py monitor
```

Всё вычисление и хранение данных выполняются на компьютере пользователя в существующей
SQLite-БД. VPS, облачная БД, платный хостинг и сторонние Telegram-сервисы не
используются. Telegram Bot API применяется только для long polling команд и доставки
уведомлений.

## 1. Создание Telegram-бота

1. Открой Telegram и найди официального бота `@BotFather`.
2. Отправь `/newbot`, задай имя и username (username должен заканчиваться на `bot`).
3. BotFather выдаст токен вида `123456789:AA...`. Это секрет: не публикуй его, не
   коммить и не показывай в логах.
4. При необходимости ограничь бота через BotFather (`/setprivacy`, `/setcommands`).
   Webhook не настраивай: приложение использует `getUpdates` (long polling).

## 2. Получение Chat ID

Для управления мониторингом нужен числовой Telegram ID. Самый простой способ — написать
своему новому боту `/start`, затем открыть в браузере официальный URL:

```text
https://api.telegram.org/bot<TOKEN>/getUpdates
```

В ответе найди `message.chat.id` (для личного чата он совпадает с ID пользователя). Не
передавай этот URL со вставленным токеном другим людям. Альтернативно можно написать
`/start` сервисному боту, который показывает свой ID, но это необязательно: приложению
нужен только Chat ID.

Для строгого единоличного управления используй **личный** Chat ID. Если указать Chat ID
группы, управлять мониторингом сможет любой участник этой группы. В
`TELEGRAM_ALLOWED_CHAT_IDS` можно перечислить несколько ID через запятую; уведомления
будут доставляться во все разрешённые чаты.

## 3. Настройка `.env`

Скопируй `.env.example` в `.env`, если ещё не сделал, и заполни параметры. **Не
коммить `.env`** и не перезаписывай существующий файл без необходимости. AI-переменные
`AI_*` читаются только из process environment; параметры мониторинга загружаются из
`.env` и переменных окружения.

Минимальная конфигурация:

```dotenv
YOUTUBE_API_KEY=your-youtube-data-api-v3-key
TELEGRAM_BOT_TOKEN=123456789:replace-with-BotFather-token
TELEGRAM_ALLOWED_CHAT_IDS=123456789
MONITOR_INTERVAL_MINUTES=30
MONITOR_ENABLED_BY_DEFAULT=false
```

Токен не выводится в CLI, логах, ошибках, состоянии или `settings_snapshot`; он не
хранится в БД.

### Прокси для Telegram

Если прямой доступ к `api.telegram.org` недоступен, задай `TELEGRAM_PROXY_URL`. Пустое
или отсутствующее значение сохраняет обычное прямое соединение.

Поддерживаемые схемы:

- `http://`
- `https://`
- `socks5://`
- `socks5h://`

Примеры:

```dotenv
# HTTP-прокси
TELEGRAM_PROXY_URL=http://127.0.0.1:8080

# SOCKS5-прокси (для SOCKS требуется установленный PySocks из requirements.txt)
TELEGRAM_PROXY_URL=socks5://127.0.0.1:1080

# Прокси с авторизацией (условные данные, не настоящие секреты)
TELEGRAM_PROXY_URL=http://proxy_user:proxy_password@proxy.example:8080
TELEGRAM_PROXY_URL=socks5h://proxy_user:proxy_password@proxy.example:1080
```

Прокси должен быть доступен **с компьютера, на котором запущен `python main.py monitor`**
(локальный прокси на `127.0.0.1`, корпоративный/домашний proxy или разрешённый
SOCKS5-сервер). Приложение не запускает прокси-сервер и не проверяет его доступность
отдельно: ошибка подключения проявится при стартовой проверке Telegram/во время polling
и будет показана без адреса, логина и пароля прокси.

Прокси применяется ко всем операциям Telegram через единый HTTP transport/session:
`getMe`, `getUpdates` (long polling), `sendMessage`, повторные попытки и обработка
`retry_after`. Через `TELEGRAM_PROXY_URL` **не** направляются YouTube Data API, SQLite,
Analytics, Trends, Opportunities и AI Provider. Прокси не записывается в БД, не
включается в `settings_snapshot`, логи, ошибки, `repr` и вывод `monitor` (в выводе
отображается только `configured (hidden)` или `direct`). При неверном URL или
неподдерживаемой схеме команда завершается понятной ошибкой конфигурации.

### Интервал и запуск

| Переменная | По умолчанию | Описание |
|---|---:|---|
| `MONITOR_INTERVAL_MINUTES` | 30 | пауза между завершённым циклом и следующим (1–1440) |
| `MONITOR_ENABLED_BY_DEFAULT` | false | на **чистой** БД сразу запускать циклы без ожидания `/start` |
| `MONITOR_MAX_ALERTS_PER_CYCLE` | 10 | максимум новых событий-алертов за цикл (pending-повторы имеют приоритет) |
| `MONITOR_MESSAGE_MAX_CHARS` | 3900 | безопасное ограничение длины Telegram-сообщения |
| `TELEGRAM_POLL_TIMEOUT_SECONDS` | 25 | таймаут long polling `getUpdates` |
| `TELEGRAM_REQUEST_TIMEOUT_SECONDS` | 20 | базовый HTTP timeout Telegram |

Если в БД уже сохранено состояние `/stop`, перезапуск не включает мониторинг
автоматически даже при `MONITOR_ENABLED_BY_DEFAULT=true`: сохранённое состояние
пользователя имеет приоритет. После аварийного завершения при активном мониторинге он
возобновляется при следующем запуске.

### Пороги и повторные уведомления

| Переменная | По умолчанию | Описание |
|---|---:|---|
| `ALERT_VIRAL_ENABLED` | true | включить Viral Video Alert |
| `ALERT_VIRAL_MIN_CONFIDENCE` | 0.60 | минимальная Stage 3 Data Confidence (0–1) |
| `ALERT_VIRAL_MIN_VELOCITY_PER_HOUR` | 100 | минимальная velocity (просмотров/час) |
| `ALERT_VIRAL_MAX_AGE_DAYS` | 14 | максимальный возраст видео для Viral Alert |
| `ALERT_VIRAL_SMALL_CHANNEL_MAX_SUBSCRIBERS` | 50000 | порог «небольшого канала» для пояснения в алерте (не блокирует малые каналы) |
| `ALERT_TREND_ENABLED` | true | включить Emerging Trend Alert |
| `ALERT_TREND_STATUSES` | emerging,growing | статусы Stage 4, считающиеся новым/растущим трендом |
| `ALERT_TREND_MIN_SCORE` | 55 | минимальный Trend Score (0–100) |
| `ALERT_TREND_MIN_CONFIDENCE` | 0.50 | минимальная Data Confidence тренда (0–1) |
| `ALERT_OPPORTUNITY_ENABLED` | true | включить Opportunity Alert |
| `ALERT_OPPORTUNITY_CATEGORIES` | high,exceptional | допустимые категории Stage 5 |
| `ALERT_OPPORTUNITY_MIN_SCORE` | 65 | минимальный Opportunity Score (0–100) |
| `ALERT_OPPORTUNITY_MIN_CONFIDENCE` | 0.55 | минимальная Evidence Confidence (0–1) |
| `ALERT_EXAMPLES_LIMIT` | 3 | число примеров видео в Trend/Opportunity Alert |
| `ALERT_REPEAT_COOLDOWN_MINUTES` | 360 | минимальный интервал перед повтором того же `alert_key` |
| `ALERT_REPEAT_MIN_VIEWS_GROWTH_PCT` | 50 | существенный рост просмотров для повтора Viral |
| `ALERT_REPEAT_MIN_VELOCITY_CHANGE_PCT` | 50 | существенное изменение velocity для повтора Viral |
| `ALERT_TREND_REPEAT_SCORE_DELTA` | 10 | существенное изменение Trend Score |
| `ALERT_OPPORTUNITY_REPEAT_SCORE_DELTA` | 10 | существенное изменение Opportunity/Potential Score |
| `ALERT_RETRY_BASE_SECONDS` | 60 | базовая задержка exponential backoff при ошибке Telegram |
| `ALERT_RETRY_MAX_SECONDS` | 3600 | максимальная задержка retry |

Пороги не меняют формулы Stage 3–6: они только отбирают уже рассчитанные строки и
решают, когда отправить/повторить уведомление.

## 4. Запуск

Перед запуском убедись, что применена миграция `0013` (CLI `monitor` делает
идемпотентный `upgrade head` автоматически):

```powershell
.\.venv\Scripts\python.exe main.py migrate
.\.venv\Scripts\python.exe main.py monitor
```

При старте приложение:

1. проверяет Telegram-конфигурацию (токен, непустой список Chat ID);
2. печатает конфигурацию мониторинга без секретов;
3. проверяет Telegram через `getMe` (через настроенный `TELEGRAM_PROXY_URL`, если он
   задан);
4. проверяет доступность YouTube API одним `videos.list`-вызовом (учитывается как
   `collection_run` с командой `monitor_check` и расходует 1 единицу общего quota
   bucket; при локальном исчерпании квоты запуск не блокируется, сбор будет приостановлен);
5. запускает обработчик Telegram-команд (long polling в отдельном потоке);
6. на чистой БД ждёт `/start` (или стартует сразу при `MONITOR_ENABLED_BY_DEFAULT=true`).

Первый цикл запускается сразу после `/start`; каждый следующий — через
`MONITOR_INTERVAL_MINUTES` после завершения предыдущего. Следующий цикл не начинается,
пока предыдущий не завершён. Запуск второго процесса `monitor` на той же БД
блокируется lock-файлом `<database>.monitor.lock`.

### Один цикл

1. `discover` — активные поисковые профили;
2. `refresh` — обновление трекируемых каналов и известных видео;
3. `analytics` — существующий `AnalyticsEngine`;
4. `trends` — существующий `TrendEngine`;
5. `opportunities` — существующий `OpportunityEngine`;
6. Alert Engine — отбор новых находок по порогам;
7. Telegram — отправка/повтор pending-доставок;
8. ожидание до следующего цикла.

Цикл, все счётчики, ошибки YouTube/Telegram, quota-статус и summary сохраняются в
`monitor_cycles`; текущее состояние — в `monitor_state`. Ошибка одного этапа или цикла
не завершает процесс: она фиксируется, а цикл продолжается по расписанию. Ctrl+C
останавливает процесс с освобождением lock-файла.

## 5. Telegram-команды

| Команда | Действие |
|---|---|
| `/start` | активировать мониторинг и запустить цикл (бот уже мог работать) |
| `/stop` | остановить мониторинг; бот остаётся запущенным и отвечает на команды |
| `/status` | состояние, последний/следующий цикл, последний успешный сбор, очередь, ошибки, quota-пауза |
| `/help` | список команд |
| `/last` | последние отправленные находки (по умолчанию 5; `/last 3` — до 10) |
| `/stats` | накопленные циклы, видео, алерты, доставки, pending, последние ошибки |

Команды обрабатываются без перезапуска процесса. Обновления от чужих `chat_id`
игнорируются. Обработанные `update_id` сохраняются в `telegram_updates`, поэтому
повторная доставка Telegram update (в том числе после перезапуска) не исполняет команду
второй раз.

При временной недоступности Telegram long polling продолжает попытки с exponential
backoff; это не блокирует цикл мониторинга. Ошибки Telegram сохраняются в состоянии и
цикле без токена.

## 6. Alert Engine

Используются только существующие результаты Stage 3–6, без параллельных формул.

### A. Viral Video Alert

Отправляется только при `rapid_growth=True` (Stage 3), `insufficient_data=False`, наличии истории просмотров (не менее двух снапшотов при явных счётчиках), `data_confidence >= ALERT_VIRAL_MIN_CONFIDENCE`, `velocity_per_hour >= ALERT_VIRAL_MIN_VELOCITY_PER_HOUR`, возрасте видео не старше `ALERT_VIRAL_MAX_AGE_DAYS` и дополнительном подтверждении Stage 3: `accelerating=True` или `outlier=True`. Одного `rapid_growth` недостаточно; абсолютное число просмотров не является фильтром, поэтому небольшие каналы не отсекаются. Сообщение формируется как компактный HTML (`parse_mode=HTML`): название, канал, просмотры и прирост, скорость, возраст/формат, краткое объяснение причин и ссылка. Технические флаги и значения «н/д»/`unknown` не выводятся.

Блок «Общий знаменатель» использует только уже сохранённые подтверждённые гипотезы Stage 8.3 (`status=supported`) из последнего завершённого pattern-run (не менее двух видео, двух независимых каналов и подтверждение на отложенной выборке). Если подтверждённых данных нет, блок в Telegram-алерте не показывается. Одинаковый набор результатов не повторяется в следующих алертах: digest последнего показанного блока хранится в `monitor_state`. Команда `/patterns` в Telegram и `python main.py stage8 summary` показывают сводку подтверждённых ассоциаций, наблюдаемых закономерностей и предварительных гипотез по группе видео. Новые признаки и сбор данных для этого блока синхронно внутри мониторинга не запускаются — используется только результат очереди Stage 8.

### B. Emerging Trend Alert

Статус в `ALERT_TREND_STATUSES`, `trend_score >= ALERT_TREND_MIN_SCORE`,
`data_confidence_score / 100 >= ALERT_TREND_MIN_CONFIDENCE`. В сообщении: название,
количество видео (в текущем окне/всего), независимые каналы, динамика публикаций,
доступные показатели роста, Trend Score, Confidence, примеры видео со ссылками.

### C. Opportunity Alert

Категория в `ALERT_OPPORTUNITY_CATEGORIES`, `category != insufficient_data`,
`opportunity_score >= ALERT_OPPORTUNITY_MIN_SCORE`,
`evidence_confidence / 100 >= ALERT_OPPORTUNITY_MIN_CONFIDENCE`. В сообщении:
название, Opportunity/Potential Score, Evidence Confidence, положительные, негативные
и недоступные сигналы из Stage 5, ссылки на примеры видео.

Отсутствующие данные показываются как «н/д»/недоступные показатели и не считаются
отрицательным сигналом. Эвристические оценки сопровождаются оговоркой, что это не
прогноз виральности/дохода.

## 7. Защита от дублей и повторная отправка

- `alert_key` стабилен для сущности и типа: `viral_video:<video_id>`,
  `emerging_trend:<trend_key>`, `opportunity:<trend_key>`.
- `monitor_alerts` хранит каждую доставку (event_key, chat_id, message, metrics,
  status, attempts, next_attempt_at, sent_at, telegram_message_id, last_error).
- `monitor_alert_state` хранит последний успешно отправленный event по `alert_key`.
  Пока действует `ALERT_REPEAT_COOLDOWN_MINUTES`, повтор не создаётся. После cooldown
  повтор возможен только при существенном изменении: для Viral — рост просмотров или
  изменение velocity по порогам либо новые флаги accelerating/outlier; для Trend —
  изменение Trend Score/статуса; для Opportunity — изменение Opportunity/Potential
  Score или категории.
- Пока для `alert_key` есть pending-доставка, новое событие не создаётся: сначала
  повторяется та же доставка (после `next_attempt_at`).
- Временная ошибка Telegram оставляет доставку pending и планирует exponential backoff
  (`ALERT_RETRY_BASE_SECONDS` … `ALERT_RETRY_MAX_SECONDS`, с учётом `retry_after`).
  После восстановления доставка отправляется без создания дубля.
- История и состояние сохраняются в БД, поэтому после перезапуска старые алерты не
  отправляются повторно.

## 8. Остановка и восстановление

- `/stop` — останавливает мониторинг, сохраняет `monitoring_active=false`, оставляет
  Telegram-бота доступным; текущий шаг цикла (если выполнялся) завершается без запуска
  следующего. `/start` снова активирует циклы без перезапуска процесса.
- Ctrl+C / закрытие процесса — корректно останавливает потоки и освобождает lock.
  Сохранённое активное состояние и история остаются в БД; после нового запуска
  мониторинг возобновляется, а незавершённый `monitor_cycles.status='running'`
  переводится в `interrupted`.
- Перед миграциями/изменениями делай backup по `docs/OPERATIONS.md`. Рабочую БД не
  пересоздавай.

## 9. Квота YouTube

Используется существующий `QuotaManager`:

- `search.list` — отдельный bucket (`SEARCH_DAILY_LIMIT`, по умолчанию 100/сутки);
- `videos.list` и `channels.list` — общий bucket (`GENERAL_DAILY_LIMIT`, по умолчанию
  10000 единиц/сутки; 1 единица за вызов);
- учитываются все HTTP-попытки, включая retry; сброс — полночь Pacific Time.

Перед `discover`/`refresh` мониторинг проверяет локальный дневной расход. При
исчерпании сбор приостанавливается, а в разрешённые Telegram-чаты один раз за quota-день
отправляется предупреждение с причиной и временем сброса. Offline Analytics/Trends/
Opportunities и алерты по уже собранным данным продолжают работать. На следующий день
после сброса квоты сбор автоматически возобновляется. Квота YouTube не обходится и не
увеличивается автоматически.

## 10. Ограничения бесплатной локальной инфраструктуры

- компьютер должен быть включён, не спать и иметь интернет; при выключении процесс
  останавливается (после включения запусти `python main.py monitor` снова);
- Telegram Bot API бесплатен, но имеет собственные rate limits; при 429 используется
  retry/backoff, сообщения не теряются из очереди;
- для работы через `TELEGRAM_PROXY_URL` прокси-сервер должен быть запущен и доступен с
  компьютера мониторинга; приложение не поднимает прокси самостоятельно и не обходит
  ограничения сети;
- YouTube Data API имеет дневную квоту; один активный профиль поиска и обновление
  известных сущностей расходуют её быстрее при больших лимитах;
- SQLite — локальная БД с одним writer; не запускай несколько пишущих CLI-команд и
  `monitor` одновременно;
- алерты основаны на метаданных и статистике, без анализа содержания видео;
  `production_method`/аудитория не определяются, прогнозы дохода/просмотров не
  рассчитываются;
- нет Web Dashboard, встроенного планировщика задач ОС и облачного backup.

## 11. Диагностика

| Симптом | Действие |
|---|---|
| `Monitoring configuration error` | проверить `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_CHAT_IDS` (числа через запятую), `TELEGRAM_PROXY_URL`, интервал |
| `Telegram availability: FAILED ... ConnectTimeout` | проверить доступность прокси с этого компьютера и корректность `TELEGRAM_PROXY_URL`; прокси не должен быть закрыт firewall |
| `Telegram availability: FAILED` | проверить токен/BotFather, интернет, прокси; токен и прокси не печатать в issue/логах |
| `Another monitor instance is already running` | закрыть другой процесс `monitor`; lock-файл освобождается автоматически после завершения |
| `/start` не отвечает | проверить, что Chat ID в `TELEGRAM_ALLOWED_CHAT_IDS` совпадает с `message.chat.id`; чужие ID игнорируются |
| Нет алертов | проверить `/status`, `/stats`, `monitor_cycles`, пороги `ALERT_*`; видео с высокими просмотрами без `rapid_growth` не считается вирусным |
| YouTube quota warning | дождаться Pacific midnight или уменьшить `MAX_*`/`REFRESH_*`/число профилей; offline-этапы работают |
| Ошибки Telegram в `/status` | посмотреть `last_telegram_error` в `monitor_state` и `monitor_cycles`; pending доставки повторятся автоматически |
| `no such table` | выполнить `python main.py migrate`, `alembic current` (ожидается `0013`) |
| Нужно проверить состояние БД | `python main.py runs`, `python main.py ai backup --kind database --output ...`, см. `docs/OPERATIONS.md` |

Перед первым реальным запуском убедись, что ключи валидны и не опубликованы. В
автоматических тестах реальные Telegram/YouTube запросы не выполняются; мониторинг
проверен через fake/mock API.
