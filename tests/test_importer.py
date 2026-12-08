from datetime import datetime

from app.importer import GoogleSheetsImporter, ImportResult

HEADERS_ROW = {
    "ID": "evt-42",
    "Статус": "Опубликовано",
    "Название": "Открытая тренировка по лёгкой атлетике",
    "Вид спорта": "Лёгкая атлетика",
    "Дата начала": "15.06.2026",
    "Дата окончания": "15.06.2026",
    "Время": "10:00-12:00",
    "Место": "Стадион «Труд»",
    "Адрес": "г. Балашиха, ул. Спортивная, 1",
    "Район/МКР": "Центр",
    "Для кого": "Школьники",
    "возраст": "10-14",
    "участие": "Бесплатно",
    "цена": "0",
    "регистрация": "https://reg.example.ru/evt-42",
    "ссылка": "https://sport.example.ru/evt-42",
    "организатор": "Управление спорта",
    "контакт": "+7 900 000-00-00",
    "описание": "Приходите всей семьёй",
}


def importer() -> GoogleSheetsImporter:
    return GoogleSheetsImporter()


def test_fetch_rows_safe_without_credentials():
    imp = GoogleSheetsImporter(csv_url="", credentials_file="", spreadsheet_id="")
    assert imp.fetch_rows() == []
    assert imp.fetch_events() == []


def test_normalize_full_real_row():
    ev, issues = importer().normalize(dict(HEADERS_ROW), 0)
    assert ev is not None
    assert issues == []
    assert ev.external_id == "evt-42"
    assert ev.title == "Открытая тренировка по лёгкой атлетике"
    assert ev.category == "лёгкая атлетика"  # normalized for consistent bot filters
    assert ev.starts_at == datetime(2026, 6, 15, 10, 0)
    assert ev.ends_at == datetime(2026, 6, 15, 12, 0)
    assert ev.location == "Стадион «Труд», г. Балашиха, ул. Спортивная, 1"
    assert ev.district == "Центр"
    assert ev.audience == "Школьники"
    assert ev.age == "10-14"
    assert ev.participation == "Бесплатно"
    assert ev.price == "0"
    assert ev.registration == "https://reg.example.ru/evt-42"
    assert ev.url == "https://sport.example.ru/evt-42"
    assert ev.organizer == "Управление спорта"
    assert ev.contact == "+7 900 000-00-00"
    assert ev.description == "Приходите всей семьёй"
    assert ev.is_free is True


def test_status_gate_only_published():
    imp = importer()
    for status in ("Черновик", "Скрыто", "Отменено", "", "  ", "Published", "опубликовано "):
        row = dict(HEADERS_ROW, **{"Статус": status})
        ev, issues = imp.normalize(row, 0)
        # every well-formed row is imported; only "опубликовано" is visible in the bot
        assert ev is not None
        assert ev.is_active is (status.strip().lower() == "опубликовано")


def test_stable_external_id_from_id_column():
    imp = importer()
    ev1, _ = imp.normalize(dict(HEADERS_ROW), 0)
    ev2, _ = imp.normalize(dict(HEADERS_ROW, **{"Название": "Другое название"}), 7)
    assert ev1.external_id == ev2.external_id == "evt-42"


def test_generated_external_id_when_id_empty():
    imp = importer()
    row = dict(HEADERS_ROW)
    del row["ID"]
    ev1, issues = imp.normalize(dict(row), 0)
    assert ev1 is not None
    assert issues == []
    assert ev1.external_id.startswith("generated-")
    # identical row re-imported -> same key (upsert, not duplicate)
    ev2, _ = imp.normalize(dict(row), 5)
    assert ev2.external_id == ev1.external_id
    # volatile edits (description/contacts) keep the same key
    ev3, _ = imp.normalize(
        dict(row, **{"описание": "Новый текст", "контакт": "+7 111 111-11-11"}), 0
    )
    assert ev3.external_id == ev1.external_id
    # identity edit (title) produces a different key
    ev4, _ = imp.normalize(dict(row, **{"Название": "Другое название"}), 0)
    assert ev4.external_id != ev1.external_id
    # explicit ID always wins over generation
    ev5, _ = imp.normalize(dict(HEADERS_ROW), 0)
    assert ev5.external_id == "evt-42"


def test_missing_title_and_date_produce_issues():
    imp = importer()
    ev, issues = imp.normalize(dict(HEADERS_ROW, **{"Название": ""}), 0)
    assert ev is None and issues[0].code == "missing_field"
    ev, issues = imp.normalize(dict(HEADERS_ROW, **{"Дата начала": ""}), 0)
    assert ev is None and issues[0].code == "missing_field"
    ev, issues = imp.normalize(dict(HEADERS_ROW, **{"Дата начала": "не дата"}), 0)
    assert ev is None and issues[0].code == "invalid_date"


def test_time_variants_and_end_date():
    imp = importer()
    # single time, no end date -> ends_at None
    row = dict(HEADERS_ROW, **{"Время": "18:30", "Дата окончания": ""})
    ev, _ = imp.normalize(row, 0)
    assert ev.starts_at == datetime(2026, 6, 15, 18, 30)
    assert ev.ends_at is None
    # dot separator
    row = dict(HEADERS_ROW, **{"Время": "09.00-11.30"})
    ev, _ = imp.normalize(row, 0)
    assert ev.ends_at == datetime(2026, 6, 15, 11, 30)
    # different end date
    row = dict(HEADERS_ROW, **{"Дата окончания": "16.06.2026", "Время": "10:00-18:00"})
    ev, _ = imp.normalize(row, 0)
    assert ev.ends_at == datetime(2026, 6, 16, 18, 0)
    # unparseable time -> issue but event still produced
    row = dict(HEADERS_ROW, **{"Время": "утром"})
    ev, issues = imp.normalize(row, 0)
    assert ev is not None
    assert any(i.code == "invalid_time" for i in issues)


def test_paid_event_is_not_free():
    row = dict(HEADERS_ROW, **{"цена": "500 руб.", "участие": "По регистрации"})
    ev, _ = importer().normalize(row, 0)
    assert ev.is_free is False
    assert ev.price == "500 руб."


def test_fetch_result_collects_events_and_issues():
    imp = importer()
    rows = [
        dict(HEADERS_ROW),
        dict(HEADERS_ROW, **{"ID": "evt-43", "Статус": "Черновик"}),
        dict(HEADERS_ROW, **{"ID": "evt-44", "Дата начала": "???"}),
    ]
    imp.fetch_rows = lambda: rows
    result: ImportResult = imp.fetch_result()
    # draft rows are imported too (hidden), only the broken-date row is dropped
    assert len(result.events) == 2
    assert {e.external_id for e in result.events} == {"evt-42", "evt-43"}
    draft = [e for e in result.events if e.external_id == "evt-43"][0]
    assert draft.is_active is False
    codes = {i.code for i in result.issues}
    assert codes == {"invalid_date"}


import csv as _csv
import io as _io

import httpx
import pytest

from app.importer import google_sheets as gs


# --------------------------------------------------------------------- #
# public CSV mode (httpx, no Google Cloud)
# --------------------------------------------------------------------- #

CSV_HEADERS = [
    "ID", "Статус", "Название", "Вид спорта", "Дата начала", "Дата окончания",
    "Время", "Место", "Адрес", "Район/МКР", "Для кого", "Возраст от",
    "Возраст до", "Участие", "Цена (руб.)", "Нужна регистрация",
    "Ссылка на регистрацию", "Организатор", "Контакт для вопросов",
    "Описание (короткое)", "Источник", "Обновлено", "Ответственный",
]

# Mirrors the real first data row: empty ID, lowercase 'опубликовано',
# datetime leaked into 'Вид спорта'.
CSV_ROW_NO_ID = [
    "", "опубликовано", "Мир игр", "03.12.2026     12:00-15:00", "03.12.2026",
    "03.12.2026", "12:00", "Ледовый дворец", "ул. Парковая, 2", "Центр",
    "взрослые", "18", "99", "бесплатно", "0", "нет", "", "СК Союз",
    "79254470670", "Описание", "Источник", "", "Ответственный",
]

CSV_ROW_OK = [
    "evt-1", "Опубликовано", "Турнир", "Настольные игры", "03.12.2026",
    "03.12.2026", "12:00-15:00", "Дворец", "ул. Парковая, 2", "Центр",
    "взрослые", "18", "99", "бесплатно", "0", "да",
    "https://reg.example.ru", "СК Союз", "79254470670", "Описание",
    "Источник", "", "Ответственный",
]


def make_csv(*rows: list[str]) -> bytes:
    buf = _io.StringIO()
    w = _csv.writer(buf)
    w.writerow(CSV_HEADERS)
    w.writerows(rows)
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def csv_importer(monkeypatch, status=200, body=None):
    """Importer wired to an in-memory httpx responder."""
    imp = GoogleSheetsImporter(csv_url="https://sheets.example/pub?output=csv")

    def fake_get(url, timeout=None, follow_redirects=False):
        request = httpx.Request("GET", url)
        return httpx.Response(status, content=body or b"", request=request)

    monkeypatch.setattr(gs.httpx, "get", fake_get)
    return imp


def test_csv_fetch_rows_parses_dict_reader(monkeypatch):
    imp = csv_importer(monkeypatch, body=make_csv(CSV_ROW_OK))
    rows = imp.fetch_rows()
    assert len(rows) == 1
    assert rows[0]["ID"] == "evt-1"
    assert rows[0]["Статус"] == "Опубликовано"


def test_csv_fetch_http_error_is_structured_issue(monkeypatch):
    imp = csv_importer(monkeypatch, status=500, body=b"boom")
    result = imp.fetch_result()
    assert result.events == []
    assert any(i.code == "fetch_error" for i in result.issues)


def test_csv_fetch_network_error_is_structured_issue(monkeypatch):
    imp = GoogleSheetsImporter(csv_url="https://sheets.example/pub?output=csv")

    def boom(url, timeout=None, follow_redirects=False):
        raise httpx.ConnectError("no route", request=httpx.Request("GET", url))

    monkeypatch.setattr(gs.httpx, "get", boom)
    result = imp.fetch_result()
    assert result.events == []
    assert any(i.code == "fetch_error" for i in result.issues)


def test_csv_url_takes_priority_over_credentials(monkeypatch):
    imp = csv_importer(monkeypatch, body=make_csv(CSV_ROW_OK))
    imp.credentials_file = "/nonexistent/sa.json"
    imp.spreadsheet_id = "abc"
    assert imp.fetch_rows()[0]["ID"] == "evt-1"


def test_real_row_empty_id_lowercase_status_gets_generated_id(monkeypatch):
    imp = csv_importer(monkeypatch, body=make_csv(CSV_ROW_NO_ID))
    result = imp.fetch_result()
    assert len(result.events) == 1
    assert result.events[0].external_id.startswith("generated-")
    # soft issues only (datetime in category, end date == start date < start time)
    assert {i.code for i in result.issues} == {"category_is_datetime", "invalid_range"}


def test_csv_full_row_imports_and_datetime_category_guarded():
    imp = GoogleSheetsImporter()
    row = dict(zip(CSV_HEADERS, CSV_ROW_OK))
    ev, issues = imp.normalize(row, 0)
    assert ev is not None and issues == []
    assert ev.external_id == "evt-1"
    assert ev.age == "18-99"
    assert ev.price == "0"
    assert ev.is_free is True

    row_no_id = dict(zip(CSV_HEADERS, CSV_ROW_NO_ID))
    row_no_id["ID"] = "evt-2"  # reach normalization past the id gate
    ev, issues = imp.normalize(row_no_id, 3)
    assert ev is not None
    assert ev.category is None
    assert any(i.code == "category_is_datetime" for i in issues)


async def test_upsert_roundtrip_new_fields(session):
    from app.services import upsert_events
    from app.models import Event
    from sqlalchemy import select

    ev, _ = importer().normalize(dict(HEADERS_ROW), 0)

    created, updated, ids = await upsert_events(session, [ev])
    assert created == 1
    assert len(ids) == 1
    stored = (await session.execute(select(Event))).scalar_one()
    assert stored.external_id == "evt-42"
    assert stored.district == "Центр"
    assert stored.organizer == "Управление спорта"
    assert stored.registration == "https://reg.example.ru/evt-42"
    # re-import with changed title updates, not duplicates
    ev2, _ = importer().normalize(dict(HEADERS_ROW, **{"Название": "Обновлено"}), 0)
    created, updated, ids = await upsert_events(session, [ev2])
    assert created == 0 and updated == 1
    stored2 = (await session.execute(select(Event))).scalar_one()
    assert stored2.title == "Обновлено"
