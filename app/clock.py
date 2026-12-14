"""Application clock with a demo "fast-forward" offset.

Every timestamp in the app comes from now(), so moving the offset forward makes
follow-ups fall due exactly as if real time had passed. The offset is saved in
the app_state table so it survives a restart.
"""
from datetime import datetime, timedelta, timezone

_offset = timedelta(0)
KEY = "clock_offset_hours"


def now() -> datetime:
    return datetime.now(timezone.utc) + _offset


def offset_hours() -> float:
    return _offset.total_seconds() / 3600


def aware(dt: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; treat them as UTC."""
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load(session) -> None:
    from app.models import AppState

    global _offset
    row = session.get(AppState, KEY)
    _offset = timedelta(hours=float(row.value)) if row else timedelta(0)


def set_offset(session, hours: float) -> None:
    from app.models import AppState

    global _offset
    _offset = timedelta(hours=hours)
    row = session.get(AppState, KEY)
    if row:
        row.value = str(hours)
    else:
        session.add(AppState(key=KEY, value=str(hours)))


def advance(session, hours: float) -> float:
    set_offset(session, offset_hours() + hours)
    return offset_hours()
