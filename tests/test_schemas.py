from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.schemas import EventIn


def test_event_in_valid():
    ev = EventIn(external_id="e1", title="  Фест  ", starts_at=datetime.now(timezone.utc))
    assert ev.title == "Фест"
    assert ev.is_free is True


def test_event_in_requires_title():
    with pytest.raises(ValidationError):
        EventIn(external_id="e1", title="   ", starts_at=datetime.now(timezone.utc))


def test_event_in_ends_before_starts_rejected():
    start = datetime.now(timezone.utc)
    with pytest.raises(ValidationError):
        EventIn(external_id="e1", title="x", starts_at=start, ends_at=start - timedelta(hours=1))
