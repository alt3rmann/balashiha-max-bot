import csv
import hashlib
import io
import logging
import re
from datetime import datetime
from typing import Any

import httpx
from pydantic import ValidationError

from ..config import settings
from ..schemas import EventIn
from .base import ImportIssue, Importer, ImportResult

logger = logging.getLogger(__name__)

PUBLISHED_STATUS = "опубликовано"
SOURCE = "google_sheets"

# Real worksheet schema. Matching is case-insensitive and whitespace-tolerant;
# aliases cover plausible header variants of the same columns.
COLUMN_MAP: dict[str, tuple[str, ...]] = {
    "id": ("id", "№", "ид", "идентификатор"),
    "status": ("статус", "status"),
    "title": ("название", "title", "name"),
    "category": ("вид спорта", "категория", "category", "sport"),
    "date_start": ("дата начала", "дата", "date", "start", "начало"),
    "date_end": ("дата окончания", "конец", "end", "дата завершения"),
    "time": ("время", "time"),
    "place": ("место", "location", "площадка", "venue"),
    "address": ("адрес", "address"),
    "district": ("район/мкр", "район", "мкр", "district", "микрорайон"),
    "audience": ("для кого", "audience", "для кого/возраст"),
    "age_from": ("возраст от", "age from"),
    "age_to": ("возраст до", "age to"),
    "age": ("возраст", "age", "возрастная категория"),
    "participation": ("участие", "participation", "формат участия"),
    "price": ("цена", "price", "стоимость", "cost", "цена (руб.)"),
    "registration": ("регистрация", "registration", "ссылка на регистрацию"),
    "url": ("ссылка", "url", "link"),
    "organizer": ("организатор", "organizer"),
    "contact": ("контакт", "contact", "контакты", "телефон", "phone", "контакт для вопросов"),
    "description": ("описание", "description", "описание (короткое)"),
}

_FREE_TOKENS = ("бесплатно", "free", "0", "0.0", "без оплаты", "не требуется", "-", "—")
_TIME_RANGE_RE = re.compile(r"^\s*(\d{1,2})[:.](\d{2})\s*[-–—]\s*(\d{1,2})[:.](\d{2})\s*$")
_TIME_SINGLE_RE = re.compile(r"^\s*(\d{1,2})[:.](\d{2})\s*$")
_DATETIME_LIKE_RE = re.compile(r"^\s*\d{1,2}[./]\d{1,2}[./]\d{2,4}\s+\d{1,2}[:.]\d{2}")

CSV_FETCH_TIMEOUT = 30.0


def _key(header: Any) -> str:
    return re.sub(r"\s+", " ", str(header).strip().lower())


def _norm_part(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    return re.sub(r"\s+", " ", str(value).strip().lower())


def _generated_external_id(**fields: Any) -> str:
    """Stable deterministic external_id for rows without an explicit ID.

    Hashes normalized identity fields (title, dates/times, category, place,
    address). Volatile fields like description/contacts/price are excluded so
    minor edits don't create duplicate events. Re-importing an unchanged row
    yields the same key; editing an identity field creates a new event.
    """
    canonical = "|".join(_norm_part(v) for v in fields.values())
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"generated-{digest}"


class GoogleSheetsImporter(Importer):
    """Reads the real events worksheet.

    Primary mode: public CSV export URL (GOOGLE_SHEETS_CSV_URL) fetched over
    plain HTTP — no Google Cloud / service account needed. Fallback mode:
    gspread + service account when csv_url is not configured but credentials
    are. Fully safe without either: fetch_rows returns [] and logs a warning.

    Fetch failures are surfaced as structured ImportIssue records via
    fetch_result() (last_fetch_issues), not raised.
    """

    def __init__(
        self,
        csv_url: str | None = None,
        credentials_file: str | None = None,
        spreadsheet_id: str | None = None,
        worksheet_gid: int | None = None,
        worksheet_name: str | None = None,
    ):
        self.csv_url = csv_url if csv_url is not None else settings.google_sheets_csv_url
        self.credentials_file = credentials_file or settings.google_sheets_credentials_file
        self.spreadsheet_id = spreadsheet_id or settings.google_sheets_spreadsheet_id
        self.worksheet_gid = worksheet_gid if worksheet_gid is not None else settings.google_sheets_worksheet_gid
        self.worksheet_name = worksheet_name or settings.google_sheets_worksheet_name
        self.last_fetch_issues: list[ImportIssue] = []

    def fetch_result(self) -> ImportResult:
        result = super().fetch_result()
        result.issues = self.last_fetch_issues + result.issues
        return result

    # ------------------------------------------------------------------ #
    # fetch: public CSV over HTTP
    # ------------------------------------------------------------------ #

    def _fetch_csv_rows(self) -> list[dict]:
        try:
            resp = httpx.get(self.csv_url, timeout=CSV_FETCH_TIMEOUT, follow_redirects=True)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            self.last_fetch_issues.append(
                ImportIssue(row=-1, code="fetch_error", message=f"CSV fetch failed: {exc}")
            )
            logger.warning("Google Sheets CSV fetch failed: %s", exc)
            return []
        text = resp.content.decode("utf-8-sig")
        try:
            return list(csv.DictReader(io.StringIO(text)))
        except csv.Error as exc:
            self.last_fetch_issues.append(
                ImportIssue(row=-1, code="parse_error", message=f"CSV parse failed: {exc}")
            )
            logger.warning("Google Sheets CSV parse failed: %s", exc)
            return []

    def _worksheet(self, spreadsheet):
        if self.worksheet_gid is not None:
            return spreadsheet.get_worksheet_by_id(int(self.worksheet_gid))
        if self.worksheet_name:
            return spreadsheet.worksheet(self.worksheet_name)
        return spreadsheet.sheet1

    def fetch_rows(self) -> list[dict]:
        self.last_fetch_issues = []
        if self.csv_url:
            return self._fetch_csv_rows()
        if not self.credentials_file or not self.spreadsheet_id:
            logger.warning("Google Sheets credentials/spreadsheet not configured; skipping import")
            return []
        try:
            import gspread
        except ImportError:
            logger.warning("gspread not installed; skipping import")
            return []
        try:
            gc = gspread.service_account(filename=self.credentials_file)
            sheet = self._worksheet(gc.open_by_key(self.spreadsheet_id))
            return sheet.get_all_records()
        except Exception:
            logger.exception("Google Sheets fetch failed")
            return []

    # ------------------------------------------------------------------ #
    # normalization
    # ------------------------------------------------------------------ #

    def _cell(self, lowered: dict[str, Any], field: str) -> str | None:
        for alias in COLUMN_MAP[field]:
            if alias in lowered:
                v = lowered[alias]
                if v is None:
                    continue
                s = str(v).strip()
                if s:
                    return s
        return None

    def normalize(self, row: dict, index: int) -> tuple[EventIn | None, list[ImportIssue]]:
        issues: list[ImportIssue] = []
        lowered = {_key(k): v for k, v in row.items()}
        get = lambda f: self._cell(lowered, f)  # noqa: E731

        external_id = get("id")
        status = (get("status") or "").strip().lower()
        # Only "Опубликовано" is published. Everything else — draft, hidden,
        # cancelled, empty — is skipped, not treated as an error.
        if status != PUBLISHED_STATUS:
            issues.append(
                ImportIssue(
                    row=index,
                    code="skipped_status",
                    message=f"row skipped: status {status or '(empty)'!r} != {PUBLISHED_STATUS!r}",
                    external_id=external_id,
                    field="status",
                    value=status or None,
                )
            )
            return None, issues

        title = get("title")
        if not title:
            issues.append(
                ImportIssue(
                    row=index, code="missing_field", message="published row has no title",
                    external_id=external_id, field="title",
                )
            )
            return None, issues

        date_start = get("date_start")
        if not date_start:
            issues.append(
                ImportIssue(
                    row=index, code="missing_field", message="published row has no start date",
                    external_id=external_id, field="date_start",
                )
            )
            return None, issues

        try:
            start_d = self._parse_date(date_start)
        except ValueError:
            issues.append(
                ImportIssue(
                    row=index, code="invalid_date", message=f"unparseable start date: {date_start!r}",
                    external_id=external_id, field="date_start", value=date_start,
                )
            )
            return None, issues

        time_str = get("time")
        start_t, end_t = self._parse_time_range(time_str) if time_str else (None, None)
        if time_str and start_t is None:
            issues.append(
                ImportIssue(
                    row=index, code="invalid_time",
                    message=f"unparseable time {time_str!r}; date used without time",
                    external_id=external_id, field="time", value=time_str,
                )
            )
        starts_at = datetime.combine(start_d, start_t) if start_t else start_d

        ends_at = None
        date_end = get("date_end")
        try:
            end_d = self._parse_date(date_end) if date_end else None
        except ValueError:
            issues.append(
                ImportIssue(
                    row=index, code="invalid_date",
                    message=f"unparseable end date: {date_end!r}; ignored",
                    external_id=external_id, field="date_end", value=date_end,
                )
            )
            end_d = None
        if end_d is not None:
            ends_at = datetime.combine(end_d, end_t) if end_t else end_d
        elif end_t is not None:
            ends_at = datetime.combine(start_d, end_t)
        if ends_at is not None and ends_at < starts_at:
            issues.append(
                ImportIssue(
                    row=index, code="invalid_range",
                    message="ends_at < starts_at; end ignored",
                    external_id=external_id, field="date_end",
                    value=f"{starts_at.isoformat()} > {ends_at.isoformat()}",
                )
            )
            ends_at = None

        place, address = get("place"), get("address")
        if place and address:
            location = f"{place}, {address}"
        else:
            location = place or address

        price = get("price")
        participation = get("participation")
        is_free = self._is_free(price, participation)

        # Some real rows leak a "DD.MM.YYYY HH:MM-.." datetime into the
        # "Вид спорта" column — keep it as a soft issue, don't break import.
        category = get("category")
        if category and _DATETIME_LIKE_RE.match(category):
            issues.append(
                ImportIssue(
                    row=index, code="category_is_datetime",
                    message=f"category looks like a datetime {category!r}; set to empty",
                    external_id=external_id, field="category", value=category,
                )
            )
            category = None
        elif category:
            # Normalize spelling ('Бег' -> 'бег') so bot filters match
            # categories created from the admin UI.
            from ..services.sports import normalize_category
            category = normalize_category(category)

        # "Возраст от"/"Возраст до" pair is combined into a single age range.
        age = get("age")
        if not age:
            age_from, age_to = get("age_from"), get("age_to")
            if age_from and age_to:
                age = f"{age_from}-{age_to}"
            else:
                age = age_from or age_to

        if not external_id:
            external_id = _generated_external_id(
                title=title,
                starts_at=starts_at,
                ends_at=ends_at,
                time=get("time"),
                category=category,
                place=place,
                address=address,
            )

        payload: dict[str, Any] = {
            "external_id": external_id,
            "title": title,
            "description": get("description"),
            "location": location,
            "category": category,
            "starts_at": starts_at,
            "ends_at": ends_at,
            "url": get("url"),
            "is_free": is_free,
            "district": get("district"),
            "audience": get("audience"),
            "age": age,
            "price": price,
            "participation": participation,
            "registration": get("registration"),
            "organizer": get("organizer"),
            "contact": get("contact"),
        }
        try:
            ev = EventIn(**payload)
        except ValidationError as exc:
            first = exc.errors()[0] if exc.errors() else {}
            issues.append(
                ImportIssue(
                    row=index, code="validation_error",
                    message="; ".join(f"{'.'.join(map(str, e.get('loc', [])))}: {e.get('msg')}" for e in exc.errors()),
                    external_id=external_id,
                    field=".".join(map(str, first.get("loc", []))) or None,
                )
            )
            return None, issues
        return ev, issues

    # ------------------------------------------------------------------ #
    # parsing helpers
    # ------------------------------------------------------------------ #

    @staticmethod
    def _parse_date(value: Any) -> datetime:
        if isinstance(value, datetime):
            return value
        text = str(value).strip()
        for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y", "%d/%m/%Y"):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue
        return datetime.fromisoformat(text)

    @staticmethod
    def _parse_time_range(text: str) -> tuple[Any, Any]:
        """Parse 'ЧЧ:ММ', 'ЧЧ.ММ' or 'ЧЧ:ММ-ЧЧ:ММ' into (start_time, end_time)."""
        from datetime import time as dtime

        m = _TIME_RANGE_RE.match(text)
        if m:
            h1, m1, h2, m2 = map(int, m.groups())
            if h1 <= 23 and m1 <= 59 and h2 <= 23 and m2 <= 59:
                return dtime(h1, m1), dtime(h2, m2)
            return None, None
        m = _TIME_SINGLE_RE.match(text)
        if m:
            h, mi = map(int, m.groups())
            if h <= 23 and mi <= 59:
                return dtime(h, mi), None
            return None, None
        # time present but unparseable -> caller may embed it in title/description later;
        # return (None, None) and let _cell consumers treat it as opaque text
        return None, None

    @staticmethod
    def _is_free(price: str | None, participation: str | None) -> bool:
        for text in (price, participation):
            if text and text.strip().lower() in _FREE_TOKENS:
                return True
        if price:
            # non-empty price that isn't a free-token => paid
            return False
        return True
