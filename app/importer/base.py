from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from ..schemas import EventIn


@dataclass
class ImportIssue:
    """Structured record describing why a source row was not imported."""

    row: int
    code: str  # machine-readable: missing_field, invalid_date, skipped_status, validation_error...
    message: str
    external_id: str | None = None
    field: str | None = None
    value: str | None = None


@dataclass
class ImportResult:
    events: list[EventIn] = field(default_factory=list)
    issues: list[ImportIssue] = field(default_factory=list)


class Importer(ABC):
    """Source of events. Implementations yield raw rows and normalize them to EventIn."""

    @abstractmethod
    def fetch_rows(self) -> list[dict]:
        """Return raw rows from the source. Must not raise when credentials are absent;
        return empty list instead."""
        raise NotImplementedError

    @abstractmethod
    def normalize(self, row: dict, index: int) -> tuple[EventIn | None, list[ImportIssue]]:
        """Map a raw row to EventIn. Returns (event, issues): event is None when the row
        is unusable or must not be published; issues explain every rejection."""
        raise NotImplementedError

    def fetch_result(self) -> ImportResult:
        result = ImportResult()
        for i, row in enumerate(self.fetch_rows()):
            try:
                ev, issues = self.normalize(row, i)
            except Exception as exc:  # never let one bad row kill the import
                result.issues.append(
                    ImportIssue(row=i, code="unexpected_error", message=f"{type(exc).__name__}: {exc}")
                )
                continue
            result.issues.extend(issues)
            if ev is not None:
                result.events.append(ev)
        return result

    def fetch_events(self) -> list[EventIn]:
        return self.fetch_result().events
