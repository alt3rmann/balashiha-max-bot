# Balashiha Events Bot (MAX)

MVP бота мероприятий Балашихи для мессенджера MAX.

- **Стек**: FastAPI + SQLAlchemy 2 (async) + PostgreSQL.
- **Транспорт**: входящие обновления только через webhook (`POST /webhook/max`), polling не используется.
- **Источник событий**: локальная реплика из Google Sheets (таблица `events`), импорт идёт через worker.
- **Фичи**: фильтрация по категориям, карточки событий, избранное, подписки, напоминания, отчёты об ошибках.

## Структура

```
app/
  config.py            # настройки (env)
  db.py                # engine/session, init_db (create_all для MVP)
  models.py            # User, Event, Favorite, Subscription, Reminder, ErrorReport, InboxEvent
  schemas.py           # EventIn — нормализованная модель события
  main.py              # FastAPI: /health, /webhook/max
  bot/client.py        # тонкий клиент MAX API (platform-api2.max.ru)
  bot/handler.py       # обработка update'ов, команды /events, /fav, /subscribe и т.д.
  importer/            # Importer (ABC) + GoogleSheetsImporter
  services/            # доменные сервисы + inbox (идемпотентность webhook)
worker.py              # цикл: импорт из Sheets + доставка due-напоминаний
tests/                 # pytest, sqlite в памяти
```

## Локальный запуск

```bash
cp env.example env   # заполнить MAX_BOT_TOKEN, MAX_WEBHOOK_SECRET
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest                 # тесты на in-memory SQLite
uvicorn app.main:app --reload
python worker.py       # импорт + напоминания (без токена/кредов — безопасный no-op)
```

## Docker Compose (app + worker + postgres)

```bash
docker compose up --build
# app на :8000, webhook: POST /webhook/max
```

## Админка

Веб-интерфейс для заказчика: `GET /admin` (список, поиск, фильтр, пагинация), создание/редактирование/скрытие/удаление событий, предпросмотр карточки «как в боте», страница `/admin/import` — статус последнего импорта и выключатель автоимпорта (флаг `import_enabled` в таблице `settings`, воркер читает его каждый цикл; по умолчанию включён).

Аутентификация — сессионная кука (подпись `ADMIN_SECRET_KEY`; без него — случайный ключ на процесс, сессии не переживают рестарт). Логин/пароль задаются env:

```
ADMIN_USERNAME=...
ADMIN_PASSWORD=...
ADMIN_SECRET_KEY=...   # желательно: случайная строка
```

Если `ADMIN_USERNAME`/`ADMIN_PASSWORD` не заданы, `/admin` закрыт и отвечает 503.

## Webhook

`POST /webhook/max` проверяет заголовок `X-Max-Bot-Api-Secret` по `MAX_WEBHOOK_SECRET` (constant-time compare; если секрет не задан — проверка отключена только вне production; при `ENVIRONMENT=production` без секрета endpoint закрыт и отвечает 503). Каждое обновление пишется в `inbox_events` по `update_id` — повторные доставки возвращают `{"status": "duplicate"}`. Обработка выполняется в фоне; ошибки записываются в `attempts`/`last_error`, а worker повторно обрабатывает необработанные строки без потери событий.

## Google Sheets

Production-режим без Google Cloud: задать `GOOGLE_SHEETS_CSV_URL` — публичный CSV-export URL таблицы (File → Share → Publish to web → CSV). Импортер скачивает его по HTTP с таймаутом, разбирает через `csv.DictReader` (utf-8-sig). Статус сравнивается case-insensitive с trim («опубликовано» и «Опубликовано» проходят). Ошибки загрузки возвращаются как структурированные `ImportIssue` (`fetch_error`/`parse_error`), импорт не падает.

Fallback: если `GOOGLE_SHEETS_CSV_URL` не задан, используется gspread + service account (`GOOGLE_SHEETS_CREDENTIALS_FILE` + `GOOGLE_SHEETS_SPREADSHEET_ID`, опциональный `GOOGLE_SHEETS_WORKSHEET_GID`) — требует `pip install gspread`. Без URL и credentials импорт — безопасный no-op с warning в логе.

### Колонка ID

Колонка `ID` **не обязательна**. Если она заполнена, её значение становится `external_id` события — это даёт стабильный ключ при любых правках строки, поэтому ручной ID рекомендуется для событий, которые заказчик планирует редактировать (переносить дату, менять название/место). Если `ID` пуст, импортёр генерирует детерминированный ключ `generated-<sha256>` из нормализованных полей-идентификаторов (название, дата начала/окончания, время, категория, место, адрес): повторный импорт той же строки даёт тот же ключ и обновляет событие, а не дублирует его. Описание, контакты, цена и прочие изменяемые поля в ключ не входят — их правка не создаёт дубликат, но правка любого поля-идентификатора без ручного ID создаст новое событие.
