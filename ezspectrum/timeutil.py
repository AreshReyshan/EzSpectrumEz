"""Timezone helpers.  Everything is stored in UTC, displayed in Asia/Kuala_Lumpur."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

DEFAULT_TZ = "Asia/Kuala_Lumpur"

try:  # Windows needs the ``tzdata`` package for zoneinfo to resolve IANA names.
    from zoneinfo import ZoneInfo

    _LOCAL_TZ = ZoneInfo(DEFAULT_TZ)
except Exception:  # pragma: no cover - fallback for hosts without tzdata
    _LOCAL_TZ = timezone(timedelta(hours=8), DEFAULT_TZ)


def tz(name: str | None = None):
    if not name or name == DEFAULT_TZ:
        return _LOCAL_TZ
    try:
        return ZoneInfo(name)
    except Exception:
        return _LOCAL_TZ


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return to_iso(utcnow())


def to_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(value: str | int | float | datetime | None) -> datetime | None:
    """Parse ISO strings, epoch seconds and datetimes into an aware UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    if isinstance(value, (int, float)):
        if value <= 0:
            return None
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return parse_iso(int(text))
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d", "%d/%m/%Y %H:%M", "%d %b %Y %H:%M"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def local(dt: datetime | None, tz_name: str | None = None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz(tz_name))


def local_date(dt: datetime | None, tz_name: str | None = None) -> date | None:
    d = local(dt, tz_name)
    return d.date() if d else None


def minutes_until(target: datetime | str | None, *, now: datetime | None = None) -> int | None:
    dt = parse_iso(target)
    if dt is None:
        return None
    ref = now or utcnow()
    return int(round((dt - ref).total_seconds() / 60))


def human_delta(target: datetime | str | None, *, now: datetime | None = None) -> str:
    """'in 3 days', 'in 2 hours', '12 minutes ago'."""
    dt = parse_iso(target)
    if dt is None:
        return ""
    ref = now or utcnow()
    seconds = (dt - ref).total_seconds()
    future = seconds >= 0
    seconds = abs(seconds)
    if seconds < 90:
        qty, unit = int(seconds), "second"
    elif seconds < 90 * 60:
        qty, unit = int(seconds / 60), "minute"
    elif seconds < 36 * 3600:
        qty, unit = int(seconds / 3600), "hour"
    else:
        qty, unit = int(seconds / 86400), "day"
    plural = "" if qty == 1 else "s"
    return f"in {qty} {unit}{plural}" if future else f"{qty} {unit}{plural} ago"


def parse_hhmm(value: str | None, default: tuple[int, int] = (0, 0)) -> tuple[int, int]:
    if not value or ":" not in str(value):
        return default
    try:
        hh, mm = str(value).split(":", 1)
        hh, mm = int(hh), int(mm)
    except (TypeError, ValueError):
        return default
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return default
    return hh, mm


def in_quiet_hours(now: datetime, start: str, end: str, tz_name: str | None = None) -> bool:
    """True when local time falls inside the quiet window (start may wrap midnight)."""
    if not start or not end or start == end:
        return False
    lt = local(now, tz_name)
    sh, sm = parse_hhmm(start)
    eh, em = parse_hhmm(end)
    minute = lt.hour * 60 + lt.minute
    start_m, end_m = sh * 60 + sm, eh * 60 + em
    if start_m <= end_m:
        return start_m <= minute < end_m
    return minute >= start_m or minute < end_m


def quiet_hours_end(now: datetime, end: str, tz_name: str | None = None) -> datetime:
    """The next local occurrence of ``end`` as a UTC datetime."""
    eh, em = parse_hhmm(end, (7, 0))
    lt = local(now, tz_name)
    target = lt.replace(hour=eh, minute=em, second=0, microsecond=0)
    if target <= lt:
        target += timedelta(days=1)
    return target.astimezone(timezone.utc)


def day_bounds_utc(day: date, tz_name: str | None = None) -> tuple[datetime, datetime]:
    zone = tz(tz_name)
    start = datetime(day.year, day.month, day.day, tzinfo=zone)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)
