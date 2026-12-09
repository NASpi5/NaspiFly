"""Small helpers: time parsing, time zones, geo maths."""
from __future__ import annotations

import logging
import math
import re
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

log = logging.getLogger("puntuale.util")
UTC = timezone.utc


def now_utc() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def parse_dt(value) -> datetime | None:
    """Parse ISO-ish strings ("2026-11-27 06:25Z", "2026-11-27T06:25:00+01:00") or epoch ms into aware UTC."""
    if value in (None, "", 0):
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)):
        # ViaggiaTreno uses epoch milliseconds
        secs = value / 1000.0 if value > 10_000_000_000 else float(value)
        return datetime.fromtimestamp(secs, UTC).replace(microsecond=0)
    else:
        s = str(value).strip()
        if s.endswith("Z") or s.endswith("z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).replace(microsecond=0)


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@lru_cache
def tz(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "Europe/London")
    except (ZoneInfoNotFoundError, ValueError, OSError):
        log.warning("unknown time zone %r: using Europe/London", name)
        return ZoneInfo("Europe/London")


def local_to_utc(day: str, hhmm: str, zone: str) -> datetime:
    """'2026-12-03', '06:25' in zone -> aware UTC datetime."""
    d = date.fromisoformat(day)
    h, m = parse_hhmm(hhmm)
    return datetime.combine(d, time(h, m), tzinfo=tz(zone)).astimezone(UTC)


def local_span(day: str, dep_hhmm: str, arr_hhmm: str | None, zone_dep: str, zone_arr: str):
    """Departure and arrival (or None) in UTC from clock times on `day`; an arrival before the departure is the next day."""
    dep = local_to_utc(day, dep_hhmm, zone_dep)
    arr = local_to_utc(day, arr_hhmm, zone_arr) if arr_hhmm else None
    if arr and arr < dep:
        arr += timedelta(days=1)
    return dep, arr


def parse_hhmm(s: str) -> tuple[int, int]:
    s = (s or "").strip().replace(".", ":")
    if re.fullmatch(r"\d{4}", s):
        return int(s[:2]), int(s[2:])
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", s)
    if not m:
        raise ValueError(f"bad time {s!r}")
    return int(m.group(1)), int(m.group(2))


def minutes_between(later: datetime | None, earlier: datetime | None) -> float | None:
    if later is None or earlier is None:
        return None
    return round((later - earlier).total_seconds() / 60.0, 1)


def hhmm_delay(scheduled: str | None, actual: str | None) -> float | None:
    """Delay in minutes between two 'HHMM' strings on the same service day, handling midnight."""
    if not scheduled or not actual:
        return None
    try:
        sh, sm = parse_hhmm(scheduled)
        ah, am = parse_hhmm(actual)
    except ValueError:
        return None
    diff = (ah * 60 + am) - (sh * 60 + sm)
    if diff < -12 * 60:
        diff += 24 * 60
    elif diff > 12 * 60:
        diff -= 24 * 60
    return float(diff)


_TIMESPAN = re.compile(r"^(?P<sign>-)?(?:(?P<days>\d+)\.)?(?P<h>\d{1,2}):(?P<m>\d{2})(?::(?P<s>\d{2})(?:\.\d+)?)?$")


def parse_timespan(value) -> float | None:
    """.NET TimeSpan '[-][d.]hh:mm:ss[.fff]' -> minutes (AeroDataBox delay fields)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = _TIMESPAN.match(str(value).strip())
    if not m:
        return None
    total = int(m.group("days") or 0) * 1440 + int(m.group("h")) * 60 + int(m.group("m")) + int(m.group("s") or 0) / 60.0
    return round(-total if m.group("sign") else total, 1)


def day_type(d: date) -> str:
    return {5: "SATURDAY", 6: "SUNDAY"}.get(d.weekday(), "WEEKDAY")


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    if None in (lat1, lon1, lat2, lon2):
        return float("inf")
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def round_coord(x: float, places: int = 3) -> float:
    """~110 m precision: enough for routing, less revealing than an exact front door."""
    return round(float(x), places)


def in_london(lat, lon) -> bool:
    return lat is not None and lon is not None and 51.28 <= lat <= 51.70 and -0.52 <= lon <= 0.34


def month_key(dt: datetime | None = None) -> str:
    return (dt or now_utc()).strftime("%Y-%m")


def percentile(sorted_vals: list[float], q: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_vals[int(pos)]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)
