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
