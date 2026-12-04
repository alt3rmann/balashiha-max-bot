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

## Webhook

`POST /webhook/max` проверяет заголовок `X-Max-Bot-Api-Secret` по `MAX_WEBHOOK_SECRET` (constant-time compare; если секрет не задан — проверка отключена только вне production; при `ENVIRONMENT=production` без секрета endpoint закрыт и отвечает 503). Каждое обновление пишется в `inbox_events` по `update_id` — повторные доставки возвращают `{"status": "duplicate"}`. Обработка выполняется в фоне; ошибки записываются в `attempts`/`last_error`, а worker повторно обрабатывает необработанные строки без потери событий.

## Google Sheets

Задать `GOOGLE_SHEETS_CREDENTIALS_FILE` (service account JSON) и `GOOGLE_SHEETS_SPREADSHEET_ID`. Ожидаемые колонки (ru/en): название/title, описание, место/адрес, категория, дата/start, конец/end, ссылка, бесплатно/free. Без credentials импорт — безопасный no-op с warning в логе.
