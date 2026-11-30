# Fluxer → Telegram монитор

Сервис следит за серверами (guilds) в [Fluxer](https://fluxer.app) и быстро пересылает в Telegram новости о релизах, билдах, лаунчерах, сливах и ссылках на скачивание. Управление идёт через Telegram-бота: серверы, каналы и их режимы, доверенные авторы, домены, модерация, подписчики.

```
Fluxer Gateway (1 WS) ──► Router ──► fast path (regex, ~мс) ──► TG: мгновенный пуш
        │                    └────► LLM queue ──► DeepSeek ──► TG: editMessageText (сводка в тот же пост)
REST (backfill / polling) ──┘
SQLite ◄──► Telegram-админка (inline-кнопки)
```

## Быстрый старт (Docker, VPS)

```bash
git clone <repo> fluxer-tg-monitor && cd fluxer-tg-monitor
```

```bash
cp .env.example .env
```

Заполните в `.env`:

| Переменная | Где взять |
|---|---|
| `FLUXER_TOKEN` | Бот: создайте в Fluxer приложение с ботом (раздел приложений/разработчика в настройках) и скопируйте токен вида `<application_id>.<secret>` — он показывается один раз. Пригласите бота на сервер с правами *View Channels* и *Read Message History*. |
| `FLUXER_AUTH_MODE` | `bot` (рекомендуется) или `user` (токен отдельного аккаунта, `flx_…`; **риск бана**, аккаунт сам на серверы не вступает) |
| `TG_BOT_TOKEN` | [@BotFather](https://t.me/BotFather) |
| `ADMIN_IDS` | ваш Telegram ID (например, от [@userinfobot](https://t.me/userinfobot)), через запятую |
| `TG_DEFAULT_CHAT_ID` | (необязательно) ID группы/канала для публичной ленты; бот должен быть там и иметь право писать |
| `TG_PROXY` | (необязательно) прокси для Bot API, если Telegram заблокирован; см. ниже |
| `FLUXER_PROXY` | (необязательно) прокси для REST и gateway Fluxer, если Fluxer заблокирован или работает через раз; см. ниже |
| `DEEPSEEK_API_KEY` | https://platform.deepseek.com. Без ключа работают `instant` и `raw`. `summary` тогда шлёт сырой текст, а `digest` ждёт, пока появится LLM. |

```bash
docker compose up -d --build
```

```bash
docker compose logs -f
```

Данные (SQLite) лежат в `./data`. Перезапуск не теряет состояние.

### Если api.telegram.org или Fluxer заблокирован

Укажите прокси в `.env`: `TG_PROXY=socks5://127.0.0.1:10808` для Bot API и `FLUXER_PROXY=socks5://127.0.0.1:10808` для REST и gateway Fluxer (подходят `http://`, `socks5://`, `socks4://`, логин и пароль можно задать в URL). Переменные независимы. DeepSeek и проверка файлов (`AUTO_VERIFY`) всегда ходят напрямую. Если прокси слушает `127.0.0.1` на самом хосте, контейнеру нужна сеть хоста. Создайте рядом `docker-compose.override.yml` (он в `.gitignore`, `git pull` его не трогает):

```yaml
services:
  monitor:
    network_mode: host
```

### Запуск без Docker

```bash
python3.12 -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt
```

```bash
python -m app.main
```

### Тесты

```bash
pytest -q
```

## Первая настройка (в Telegram, в ЛС бота)

1. `/start` покажет список серверов. Новые серверы приходят сами: «🆕 Новый сервер X [⚙️ Настроить] [🚫 Игнорировать]».
2. Откройте карточку сервера → **🤖 Автоподбор**. LLM предложит режимы по названиям каналов; примените их кнопкой ✅ или поправьте вручную в **📋 Каналы**. В карточке канала есть **👀 Просмотр**: LLM читает последние 30 сообщений и советует режим.
3. Включите сервер кнопкой **▶️ Включить**.
4. **👤 Доверенные авторы**: добавьте кнопкой ⭐ под уведомлением или командой `/trust <user_id>`. **🌐 Домены**: белый список (на сервер или глобально), например `github.com`, `mega.nz`.
5. **📍 Куда слать**: добавьте бота в группу и отправьте там `/bind <guild_id>`. В форуме отправьте команду внутри нужной темы. Подтверждение придёт админу в ЛС, а сама команда в группе удаляется.
6. **🛡 Модерация** переключается так: `strict` → `relaxed` → `off`.

Всё меняется без рестарта. `/settings` переключает `ADMIN_COPY`, `SUBSCRIBE_MODE`, интервал дайджеста и окно склейки; эти значения хранятся в БД и перекрывают `.env`.

### Режимы каналов

| Режим | Поведение |
|---|---|
| 🔴 `off` | игнор |
| ⚡ `instant` | Пуш сразу, если есть триггер: файл или файлообменник, версия или билд, ключевое слово, `@everyone`/`@here`. LLM-сводка через несколько секунд дописывается в тот же пост у всех получателей. |
| 📝 `summary` | Сообщения автора склеиваются (окно 90 с), потом их читает LLM. Ответ «нет новостей» → ничего не шлём. |
| 📋 `raw` | Дословная пересылка без LLM. Хэши сохраняются в таблицу `hashes` и потом показываются рядом с именем файла в других постах. |
| 📦 `digest` | Сообщения копятся; раз в `DIGEST_INTERVAL_HOURS` выходит одна сводка. |

### Аудитории

| Кто | Что получает | Кнопки |
|---|---|---|
| Админы (ЛС) | Очередь модерации, служебные сообщения, `/status`, `/usage`, копии уведомлений (`ADMIN_COPY`) | ⭐ доверять, 🔇 заглушить канал, ❌ мусор, ✏️ править, ✅/🚫 |
| Группа / тема | Только проверенные уведомления | 🔗 Открыть в Fluxer |
| Группа в режиме редакции (`/editors`) | Проверенные уведомления и очередь модерации | те же кнопки, что у админов; нажимать может любой участник, только под постами этой группы. Кто что нажал, бот пишет в группу |
| Подписчики (ЛС) | Проверенные уведомления, по фильтру «серверы × категории» | 🔗 Открыть, 🔕 отписаться от сервера |

Админские кнопки строятся только для аудитории `admin`. Кроме того, каждый callback проходит outer-middleware: админский `callback_data` от не-админа отклоняется до любого хэндлера.

Модерация при `strict`: пост доверенного автора, где все ссылки ведут на домены из белого списка, сразу уходит всем. Остальное уходит только админам с кнопками [✅ Разослать] [✏️ Править] [❌ Отклонить]. Непроверенный автор всегда получает 🔕 тихий пуш с пометкой «непроверенный автор». Домен вне белого списка помечается ⚠️.

Подписчики: режим `open`, `invite` (`/invite N` → ссылка `t.me/<bot>?start=<код>`) или `approve` (заявка приходит админам). Меню подписчика: 📡 подписки, 🔕 пауза, ❌ отписаться. Админ: `/users` (бан и разбан), `/broadcast` (с подтверждением).

### Команды админа

`/servers` `/status` `/usage` `/users` `/invite [N]` `/broadcast <текст>` `/settings` `/trust <user_id> [guild_id]` `/bind <guild_id>` `/unbind <guild_id>` `/editors [off]` `/github …` `/cancel` `/help`

### Релизы GitHub

Бот следит за релизами репозиториев GitHub и присылает новые: заголовок с тегом и датой, цитата оригинального описания (длинное сворачивается), под ней 📝 пересказ от LLM и список файлов со ссылками на скачивание. Кнопка открывает релиз на GitHub.

| Команда | Что делает |
|---|---|
| `/github add <ссылка или owner/repo>` | следить за репозиторием. В группе (или теме) релизы приходят туда, в ЛС бота — админам. Уже вышедшие релизы не присылаются |
| `/github del <owner/repo или №>` | перестать следить |
| `/github status` | проверить сейчас: последний релиз каждого репозитория, версия, дата, ошибки |
| `/github show <owner/repo или №>` | прислать сюда последний релиз в обычном виде (проверка формата) |
| `/github` | список и подсказка |

Проверка идёт раз в `GITHUB_POLL_MINUTES` (по умолчанию 10 мин). Без `GITHUB_TOKEN` GitHub даёт 60 запросов в час с одного IP, этого хватает примерно на 8 репозиториев. Токен (fine-grained, без прав, только чтение публичных репозиториев) поднимает лимит до 5000.

## Как это устроено

```
app/
  main.py            wiring, старт, graceful shutdown (SIGTERM: дослать склейки и очередь TG)
  config.py          Settings (.env)
  context.py         контейнер сервисов для хэндлеров
  db/schema.sql      схема v1 (PRAGMA user_version), repo.py: запросы + кэш конфигов в памяти
  fluxer/rest.py     REST: Bot/raw auth, глобальный лимит 40 rps, per-route buckets, 429 → retry_after
  fluxer/gateway.py  WS: Hello/Identify/Heartbeat/Resume/Reconnect/Invalid Session, close codes, backoff 1→60 с
  fluxer/backfill.py догон по last_message_id (страницы `before`), >20 пропущенных → одна сводка
  core/fastpath.py   регэкспы: URL, хэши, версии, файлы, файлообменники, ключевые слова
  core/merger.py     склейка сообщений автора (окно N с)
  core/dedup.py      дедуп по message_id (`seen`) и нормализованным URL за 7 дней (`sent_urls`)
  core/router.py     логика режимов, правки, backlog, дайджесты, авто-события серверов/каналов
  core/health.py     polling-fallback (WS лежит > 2 мин → REST каждые 15 с), алерты, heartbeat-файл
  core/verify.py     AUTO_VERIFY: потоковый SHA256 (файл не пишется на диск и не запускается)
  llm/client.py      DeepSeek: thinking выкл., JSON mode, ретраи, circuit breaker, учёт стоимости
  llm/prompts.py     статичные системные промпты (первыми → cache hit)
  llm/worker.py      очередь с коалесингом по ключу + планировщик дайджестов
  tg/notify.py       очередь отправки: ≤25/с глобально, ≥1 с на чат, ≤20/мин в группу, RetryAfter, 403
  tg/delivery.py     аудитории, модерация, deliveries, правка всех копий
  tg/render.py       HTML (экранирование, разбиение >4096), tg/keyboards.py, tg/callbacks.py
  tg/admin/*         админка; tg/user.py — подписчики
```

Хэши, ссылки и версии никогда не проходят через LLM. Их достают регэкспы и вставляют в пост как есть. LLM пишет только текст сводки.

---

## Отчёты по этапам

### Этап 1. Каркас
**Сделано.** Config (`pydantic-settings`, пустые значения, inline-комментарии в `.env`). SQLite-схема с миграциями по `user_version` и кэшем конфигов. REST-клиент с rate limit. `/start` и проверка админа (filter + inner middleware + outer guard на callbacks). При старте вызываются `GET /users/@me` и `GET /users/@me/guilds` → `GET /guilds/{id}/channels`.
**Проверка.** `pytest tests/test_infra.py::test_rest_429_retry_after_and_auth`. `/start` в боте.

### Этап 2. Gateway
**Сделано.** Hello → Identify (raw-токен, `properties`, для бота `ignored_events`), heartbeat с jitter, ответ на серверный op 1, ACK-таймаут, op 7 → resume, op 9 → Identify на том же сокете, `RESUME` в пределах 60 с, close codes (4004/4010/4011/4012 фатальны, 4009 → новая сессия), backoff 1→60 с. Backfill после READY/RESUMED.
**Проверка.** `pytest tests/test_gateway.py`: фейковый WS-сервер, обрыв → `RESUME {session_id, seq}` → replay. Живая проверка с этой машины: `wss://gateway.fluxer.app` прислал Hello, принял наш Identify (с `ignored_events`) и закрыл соединение кодом `4004 Invalid token` на фейковый токен. Реконнект не шторм. REST на фейковый токен ответил `401 {"code":"UNAUTHORIZED"}`.

### Этап 3. Fast path и уведомления
**Сделано.** Режимы `off/instant/raw`, дедуп (message_id и URL), склейка частей объявления. Часть 2/3 не даёт второго пуша, а дописывается в сводку первого поста. Правки: новая ссылка → «🔄 ссылка добавлена правкой», правка только текста → пересчёт сводки. Очередь TG с лимитами.
**Проверка.** `pytest tests/test_fastpath.py tests/test_router.py tests/test_merger_dedup_render.py`. В `tests/test_e2e.py` полный `run()` против фейкового Fluxer доводит `MESSAGE_CREATE` до пуша в TG за единицы миллисекунд (критерий < 2 с).

### Этап 4. Админка и аудитории
**Сделано.** Всё из спецификации: `/servers`, карточки, каналы с пагинацией, режимы, авторы, домены (на сервер и глобально), ключевые слова (FSM), `/bind` в теме, модерация `strict/relaxed/off`, авто-уведомления о серверах и каналах. Подписчики: `open/invite/approve`, категории, тихий режим, пауза. `/users`, `/invite`, `/broadcast`. Таблица `deliveries` и правка всех копий.
**Проверка.** `pytest tests/test_delivery.py tests/test_tg_wiring.py`.

### Этап 5. LLM
**Сделано.** Режимы `summary` и `digest`, сводка дописывается в instant-пост, 👀 просмотр канала, 🤖 автоподбор. ❌ мусор подмешивается в промпт, «уже отправлено» берётся из `sent_items`. Учёт стоимости с пиковыми часами, `/usage`. Если LLM недоступна, instant работает, а summary шлёт текст с пометкой «без сводки».
**Проверка.** `pytest tests/test_infra.py -k llm`: параметры запроса (`extra_body={"thinking":{"type":"disabled"}}`, `response_format=json_object`, `temperature=0.2`, `max_tokens=400`), ретрай пустого ответа, запись в `llm_usage`.

### Этап 6. Надёжность и деплой
**Сделано.** Polling-fallback, алерты админам (WS лежит 10 мин, 401/4004, потеря сервера или канала), `/status`, Dockerfile (non-root, HEALTHCHECK по heartbeat-файлу), docker-compose, ротация логов, маскирование токенов в логах.

---

## Что пришлось уточнить или угадать в API Fluxer

Ссылки на mintlify из ТЗ отдают **HTTP 410 Gone**. Поэтому протокол сверялся с исходниками документации в репозитории [fluxerapp/fluxer](https://github.com/fluxerapp/fluxer) (`fluxer_docs/src/content/docs/…`), с Go-клиентом [fluxer-flo/flo](https://github.com/fluxer-flo/flo) и с живым инстансом (`/.well-known/fluxer`).

Подтверждено документацией (и учтено, хотя этого не было в ТЗ):
- **Intents в Fluxer нет**: поле `intents` игнорируется. Трафик режется через `ignored_events`.
- **Gateway требует raw-токен без префикса**, REST — `Bot <token>`. User-токен в REST тоже идёт raw.
- **User-сессия «пассивна» в серверах больше 250 участников**: `MESSAGE_CREATE` туда не приходит, пока не отправлен **op 14 Lazy Request `{active: true}`**. Это сделано: после READY/RESUMED и при включении сервера. Если `PASSIVE_UPDATES` всё же пришли, по ним догружаются каналы через REST. Боты пассивными не бывают.
- op 9 Invalid Session у Fluxer всегда `d:false`.
- 429: точная пауза — в теле, `retry_after` (float). Заголовок `Retry-After` округлён вверх.
- Объекты guild в READY и GUILD_CREATE имеют вид `{id, properties:{…guild}, channels:[…]}`, а не плоский guild. Бот в READY получает все серверы как `unavailable`, дальше по каждому приходит GUILD_CREATE.
- `GET /channels/{id}/messages` отдаёт сообщения от новых к старым. Backfill листает страницы через `before` и не полагается на семантику `after`.
- Ссылка на сообщение имеет вид `https://web.fluxer.app/channels/{guild}/{channel}/{message}` (взято из исходников клиента). Хост задаётся через `FLUXER_WEB_BASE`. Discovery сейчас указывает `webapp: https://fluxer.com`.
- Оба API-хоста живые: `api.fluxer.app/v1` (как в ТЗ) и `fluxer.com/api/v1` (из discovery). Gateway тоже на обоих: `gateway.fluxer.app` и `gateway.fluxer.com`.

## TODO / известные ограничения
- **Подписанные ссылки на вложения Fluxer** (`fluxerusercontent.com/...?...sig`) могут протухнуть (`expires_at`). В TG остаётся исходная ссылка, а кнопка «Открыть в Fluxer» ведёт к сообщению. Для дедупа подпись в query игнорируется.
- **Треды и форумы**: бот их видит всегда. User-сессии нужен флаг `CHANNEL_THREADS` в Identify, а сервис его не ставит, поэтому треды в user-режиме не отслеживаются.
- Сжатие `zstd-stream` не используется, JSON идёт без сжатия.
- Если пост длиннее 4096 символов и разбит на части, при правке обновляется только первая часть (она же хранится в `deliveries`).
- Состояние FSM админки (ввод домена или текста) живёт в памяти и теряется при рестарте.
- Per-route rate limit считается по нашему ключу маршрута, а не по `X-RateLimit-Bucket`. Это надёжно, но при шаринге bucket между маршрутами слегка консервативно.
- В этой среде не проверены вживую Telegram (TLS-прокси песочницы), DeepSeek (нет ключа) и `docker compose up` (нет Docker-демона). Всё покрыто моками и фейковыми серверами, плюс живая проверка Fluxer gateway и REST с невалидным токеном.
