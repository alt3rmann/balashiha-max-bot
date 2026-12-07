from datetime import datetime

from pydantic import BaseModel, Field, field_validator


class EventIn(BaseModel):
    """Normalized event payload produced by importers."""

    external_id: str = Field(min_length=1, max_length=255)
    title: str = Field(min_length=1, max_length=500)
    description: str | None = None
    location: str | None = None
    category: str | None = None
    starts_at: datetime
    ends_at: datetime | None = None
    url: str | None = None
    is_free: bool = True
    district: str | None = None
    audience: str | None = None
    age: str | None = None
    price: str | None = None
    participation: str | None = None
    registration: str | None = None
    organizer: str | None = None
    contact: str | None = None
    # False = imported but not for publication (draft/hidden in the sheet).
    # Hidden rows land in the DB so the admin can review and publish them
    # from the web UI instead of editing the spreadsheet.
    is_active: bool = True

    @field_validator("title", "external_id")
    @classmethod
    def strip_required(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must be non-empty")
        return v

    @field_validator("ends_at")
    @classmethod
    def ends_after_starts(cls, v: datetime | None, info) -> datetime | None:
        if v is not None and "starts_at" in info.data and v < info.data["starts_at"]:
            raise ValueError("ends_at must be >= starts_at")
        return v
