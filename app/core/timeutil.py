from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.config import settings


def utcnow() -> datetime:
    """Naive UTC datetime (how all timestamps are stored)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def to_local(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(settings.timezone))


def fmt_local(dt: datetime | None, fmt: str = "%b %d, %Y %I:%M %p") -> str:
    loc = to_local(dt)
    return loc.strftime(fmt) if loc else "—"
