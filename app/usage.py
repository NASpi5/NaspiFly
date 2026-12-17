"""What every data source costs and how much of it NaspiFly has used: the "Usage and limits" page.

The numbers are NaspiFly's own count: every call is logged when it is made (db.add_usage), paid ones at the
provider's list price. Providers that say how much of your quota is left (RapidAPI does, in its X-RateLimit-*
headers) have that shown too, as last seen. FlightAware has no API for your account's spend, so its official
figure is only on the AeroAPI portal; the page links there.

The two paid sources have a monthly limit. The .env value is the ceiling; Settings can set a lower one, or
pause the source outright. Past 80% and at 100% a push goes out, once per month for each.
"""
from __future__ import annotations

import calendar
import logging
import re
from datetime import date, datetime, timedelta

from . import config, db
from .util import iso, month_key, now_utc

log = logging.getLogger("puntuale.usage")

LIMITS_KEY = "usage_limits"   # settings row: {"flightaware_budget_usd": x, "aerodatabox_max_units": n, "paused": [..]}
WARN_PCT = 80
PAUSABLE = ("flightaware", "aerodatabox")
DAYS = 30

# What each source is, what it costs and where its own account page is. "kind": paid (money once past a free
# allowance), free (no account or a free key), own (runs on your Pi).
CATALOGUE: list[dict] = [
    {"key": "flightaware", "name": "FlightAware AeroAPI", "kind": "paid",
     "use": "Flight status, gates, the plane flying in, delay history",
     "free": "Personal accounts: the first $5 of calls each month are free",
     "price": "$0.005 per flight lookup (15 flights a page), $0.01 per live position",
     "dashboard": "https://www.flightaware.com/aeroapi/portal/"},
    {"key": "aerodatabox", "name": "AeroDataBox", "kind": "paid",
     "use": "Second source for flight status, and delay statistics",
     "free": "Free Basic plan: a fixed number of API units a month (400 when this was written)",
     "price": "2 units per flight status, 6 per delay statistics",
     "dashboard": None},  # depends on the marketplace, set below
    {"key": "adsb", "name": "adsb.lol and adsb.fi", "kind": "free",
     "use": "Where your plane is, before take-off and in the air",
     "free": "Free and keyless. NaspiFly asks at most once a minute for a plane",
     "price": None, "dashboard": None},
    {"key": "metar", "name": "Airport weather (aviationweather.gov)", "kind": "free",
     "use": "Fog, storms and wind named as reasons for delays",
     "free": "Free (NOAA). Answers are kept 20 minutes", "price": None, "dashboard": None},
    {"key": "hsp", "name": "National Rail history (HSP)", "kind": "free",
     "use": "How often a UK train runs late",
     "free": "Free with a Rail Data Marketplace key", "price": None,
     "dashboard": "https://raildata.org.uk/"},
    {"key": "ldb", "name": "National Rail live boards", "kind": "free",
     "use": "UK trains running today: platforms, delays",
     "free": "Free with a Rail Data Marketplace key", "price": None,
     "dashboard": "https://raildata.org.uk/"},
    {"key": "rfi", "name": "RFI station boards", "kind": "free",
     "use": "Italian trains running today", "free": "Free, no key", "price": None, "dashboard": None},
    {"key": "transitous", "name": "Transitous", "kind": "free",
     "use": "Routes to and from stations and airports, Italian timetables",
     "free": "Free, community run. NaspiFly keeps itself to a daily cap", "price": None,
     "dashboard": None},
    {"key": "tfl", "name": "TfL journey planner", "kind": "free",
     "use": "London routes", "free": "Free. A free app key raises TfL's rate limit", "price": None,
     "dashboard": "https://api-portal.tfl.gov.uk/"},
    {"key": "wikimedia", "name": "Wikimedia Commons", "kind": "free",
     "use": "Destination photos", "free": "Free. Each photo is fetched once and kept on the Pi", "price": None,
     "dashboard": None},
    {"key": "postcodes", "name": "postcodes.io", "kind": "free",
     "use": "Finding a UK postcode in place search", "free": "Free, no key", "price": None, "dashboard": None},
    {"key": "ntfy", "name": "ntfy", "kind": "own",
     "use": "Push notifications", "free": "Your own server", "price": None, "dashboard": None},
]


# ---------------------------------------------------------------- limits

def _stored() -> dict:
    v = db.get_settings().get(LIMITS_KEY)
    return v if isinstance(v, dict) else {}


def is_paused(provider: str) -> bool:
    return provider in (_stored().get("paused") or [])


def fa_budget() -> float:
    """FlightAware's monthly budget in USD: the .env ceiling, or the lower one set in the app."""
    ceiling = float(config.FLIGHTAWARE_BUDGET_USD)
    own = _stored().get("flightaware_budget_usd")
    return round(min(ceiling, float(own)), 2) if own is not None else ceiling


def adb_cap() -> int:
    """AeroDataBox's monthly cap in API units, 0 for none: the .env ceiling, or the lower one set in the app."""
    ceiling = int(config.AERODATABOX_MAX_UNITS or 0)
    own = _stored().get("aerodatabox_max_units")
    if own is None:
        return ceiling
    return min(ceiling, int(own)) if ceiling else int(own)


def set_limits(values: dict) -> dict:
    """Validates and stores the limits set in the app. Values above the .env ceiling are refused, not clipped."""
    cur = _stored()
    out = dict(cur)
    if "flightaware_budget_usd" in values:
        v = values["flightaware_budget_usd"]
        if v is None:
            out.pop("flightaware_budget_usd", None)
        else:
            v = float(v)
            ceiling = float(config.FLIGHTAWARE_BUDGET_USD)
            if not 0 <= v <= ceiling:
                raise ValueError(f"FlightAware's budget can be $0 to ${ceiling:.2f}, the ceiling in the .env file")
            out["flightaware_budget_usd"] = round(v, 2)
    if "aerodatabox_max_units" in values:
        v = values["aerodatabox_max_units"]
        if v is None:
            out.pop("aerodatabox_max_units", None)
        else:
            v = int(v)
            ceiling = int(config.AERODATABOX_MAX_UNITS or 0)
            if v < 0 or (ceiling and v > ceiling):
                raise ValueError(f"AeroDataBox's cap can be 0 to {ceiling} units, the ceiling in the .env file")
            out["aerodatabox_max_units"] = v
    if "paused" in values:
        paused = values["paused"]
        if not isinstance(paused, list) or any(p not in PAUSABLE for p in paused):
            raise ValueError("only FlightAware and AeroDataBox can be paused")
        out["paused"] = sorted(set(paused))
    db.put_settings({LIMITS_KEY: out})
    return out


# ---------------------------------------------------------------- rate-limit headers

_RL = re.compile(r"^(?:x-)?rate-?limit-(?:(.+)-)?(limit|remaining|reset)$")


def headers_seen(provider: str, headers) -> None:
    """Keeps a provider's own quota headers (X-RateLimit-Requests-Remaining and the like) as last seen."""
    got = {k.lower(): v for k, v in headers.items() if _RL.match(k.lower())}
    if got:
        db.cache_put(f"ratelimit:{provider}", {"headers": got, "at": iso(now_utc())})


def _reported(provider: str) -> list[dict]:
    """The quotas a provider last reported, e.g. [{"what": "requests", "limit": 400, "remaining": 312, "reset_at": ...}]."""
    hit = db.cache_get(f"ratelimit:{provider}")
    if not hit:
        return []
    groups: dict[str, dict] = {}
    for k, v in (hit.get("headers") or {}).items():
        m = _RL.match(k)
        if not m:
            continue
        what = (m.group(1) or "requests").replace("-", " ")
        try:
            num = int(float(str(v).split(",")[0].split(";")[0].strip()))
        except ValueError:
            continue
        groups.setdefault(what, {"what": what})[m.group(2)] = num
    at = hit.get("at")
    out = []
    for g in groups.values():
        if "limit" not in g and "remaining" not in g:
            continue
        reset = g.pop("reset", None)
        if reset is not None and at:
            from .util import parse_dt
            # RapidAPI sends seconds until the quota resets; a value past 10 years of seconds is a Unix time
            when = datetime.fromtimestamp(reset, tz=now_utc().tzinfo) if reset > 315_360_000 else parse_dt(at) + timedelta(seconds=reset)
            g["reset_at"] = iso(when)
        g["at"] = at
        out.append(g)
    return sorted(out, key=lambda g: g["what"])


# ---------------------------------------------------------------- report

def _month_bounds(now: datetime) -> tuple[date, date, int]:
    first = now.date().replace(day=1)
    days = calendar.monthrange(first.year, first.month)[1]
    nxt = first + timedelta(days=days)
    return first, nxt, days


def _series(provider: str, now: datetime, field: str) -> list[float]:
    start = now.date() - timedelta(days=DAYS - 1)
    got = {r["day"]: r[field] for r in db.rows(f"SELECT day, {field} FROM usage_day WHERE provider=? AND day>=?",
                                               (provider, start.isoformat()))}
    return [round(got.get((start + timedelta(days=i)).isoformat(), 0), 3) for i in range(DAYS)]


def _configured(key: str) -> bool:
    from .providers import aerodatabox, flightaware, hsp, ldb, ntfy, rfi, transitous
    return {
        "flightaware": flightaware.configured, "aerodatabox": aerodatabox.configured, "hsp": hsp.configured,
        "ldb": ldb.configured, "rfi": rfi.configured, "transitous": transitous.configured, "ntfy": ntfy.configured,
        "adsb": lambda: config.ADSB_POSITIONS and bool(config.ADSB_URLS),
        "metar": lambda: config.AIRPORT_WEATHER, "wikimedia": lambda: config.DESTINATION_PHOTOS,
    }.get(key, lambda: True)()


def _limit(key: str, month: dict, now: datetime) -> dict | None:
    """The limit a source is held to, how much of it is used, and where the month ends at the pace so far."""
    first, _nxt, days = _month_bounds(now)
    if key == "transitous":
        cap = int(config.TRANSITOUS_MAX_PLANS_PER_DAY)
        used = int(db.cache_get(f"transitous-plans-{now.date().isoformat()}") or 0)
        return {"unit": "plans", "per": "day", "cap": cap, "ceiling": cap, "used": used, "own": False,
                "pct": round(100 * used / cap) if cap else 100, "left": max(cap - used, 0)}
    if key == "flightaware":
        cap, used, ceiling, unit = fa_budget(), round(month["cost"], 3), float(config.FLIGHTAWARE_BUDGET_USD), "usd"
        pct = round(100 * used / cap) if cap > 0 else 100  # a $0 budget: nothing is ever called
        cheapest = 0.005  # one page of flights
    elif key == "aerodatabox":
        cap, used, ceiling, unit = adb_cap(), int(month["calls"]), int(config.AERODATABOX_MAX_UNITS or 0), "units"
        pct = round(100 * used / cap) if cap else None  # 0: no cap
        cheapest = 2  # one flight status
    else:
        return None
    start = datetime.combine(first, datetime.min.time(), tzinfo=now.tzinfo)
    elapsed = max((now - start).total_seconds() / 86400, 1.0)  # a day at least, so the 1st doesn't project wildly
    pace = used / elapsed * days
    return {"unit": unit, "per": "month", "cap": cap, "ceiling": ceiling, "used": used, "pct": pct,
            "left": (round(max(cap - used, 0), 3) if unit == "usd" else max(cap - used, 0)) if (cap or unit == "usd") else None,
            "projected": round(pace, 2) if unit == "usd" else round(pace), "own": cap != ceiling,
            # not even the cheapest call fits in what is left: stopped, though under 100%
            "full": pct is not None and (pct >= 100 or cap - used < cheapest - 1e-9)}


def _status(entry: dict) -> str:
    if not entry["configured"]:
        return "off"
    if entry.get("paused"):
        return "paused"
    lim = entry.get("limit")
    if lim and lim.get("pct") is not None:
        if lim["pct"] >= 100 or lim.get("full"):
            return "stop"
        if lim["pct"] >= WARN_PCT:
            return "warn"
    for q in entry.get("reported") or []:
        if q.get("limit") and q.get("remaining") is not None and q["remaining"] <= q["limit"] * (100 - WARN_PCT) / 100:
            return "warn"
    return "ok"


def report(now: datetime | None = None) -> dict:
    now = now or now_utc()
    first, nxt, days = _month_bounds(now)
    today = now.date().isoformat()
    paused = set(_stored().get("paused") or [])
    out = []
    for c in CATALOGUE:
        key = c["key"]
        month = db.get_usage(key)
        day = db.row("SELECT calls, cost FROM usage_day WHERE provider=? AND day=?", (key, today)) or {"calls": 0, "cost": 0.0}
        entry = {**c, "configured": bool(_configured(key)),
                 "month": {"calls": int(month["calls"]), "cost": round(month["cost"], 3)},
                 "today": {"calls": int(day["calls"]), "cost": round(day["cost"], 3)},
                 "series": _series(key, now, "cost" if key == "flightaware" else "calls"),
                 "series_unit": "usd" if key == "flightaware" else ("units" if key == "aerodatabox" else "calls"),
                 "reported": _reported(key), "pausable": key in PAUSABLE, "paused": key in paused}
        if key == "aerodatabox":
            via = config.AERODATABOX_VIA
            entry["via"] = via
            entry["dashboard"] = ("https://api.market/" if via == "apimarket"
                                  else "https://rapidapi.com/developer/billing/subscriptions-and-usage")
        if key == "tfl":
            entry["app_key"] = bool(config.TFL_APP_KEY)
        entry["limit"] = _limit(key, month, now)
        entry["status"] = _status(entry)
        out.append(entry)
    since = (db.row("SELECT MIN(day) AS d FROM usage_day") or {}).get("d")
    return {"month": month_key(now), "month_days": days, "day_of_month": now.day,
            "daily_since": since,  # day-by-day counts began with this page; before it only months were kept
            "resets_on": nxt.isoformat(), "days": DAYS, "first_day": (now.date() - timedelta(days=DAYS - 1)).isoformat(),
            "warn_pct": WARN_PCT, "providers": out, "at": iso(now)}


def warnings(now: datetime | None = None) -> list[dict]:
    """Paid sources past the warning line or paused, for the nudge on the home screen."""
    out = []
    for e in report(now)["providers"]:
        if e["kind"] == "paid" and e["status"] in ("warn", "stop"):
            out.append({"key": e["key"], "name": e["name"], "status": e["status"], "pct": (e.get("limit") or {}).get("pct")})
    return out


# ---------------------------------------------------------------- alerts

async def check_alerts(now: datetime | None = None) -> int:
    """Pushes once a month at 80% and once at 100% of each paid source's limit. Returns how many went out."""
    from .providers import ntfy
    from .providers.http import ProviderError
    now = now or now_utc()
    if not ntfy.configured():
        return 0
    rep = report(now)
    sent = 0
    for e in rep["providers"]:
        lim = e.get("limit")
        if e["kind"] != "paid" or not e["configured"] or e["paused"] or not lim or lim.get("pct") is None:
            continue
        level = 100 if lim["pct"] >= 100 or lim.get("full") else (WARN_PCT if lim["pct"] >= WARN_PCT else 0)
        if not level:
            continue
        key = f"usage-alert-{e['key']}-{rep['month']}-{level}"
        if db.cache_get(key) is not None:
            continue
        if level == 100 and db.cache_get(f"usage-alert-{e['key']}-{rep['month']}-{WARN_PCT}") is None:
            db.cache_put(f"usage-alert-{e['key']}-{rep['month']}-{WARN_PCT}", True)  # no 80% push after the 100% one
        used = f"${lim['used']:.2f} of ${lim['cap']:.2f}" if lim["unit"] == "usd" else f"{lim['used']} of {lim['cap']} units"
        reset = date.fromisoformat(rep["resets_on"]).strftime("%-d %b")
        if level == 100:
            title = f"{e['name']}: this month's limit is used up"
            body = f"{used}. NaspiFly has stopped calling it until {reset}; the other sources carry on."
        else:
            title = f"{e['name']}: {lim['pct']}% of this month's limit used"
            body = f"{used}. NaspiFly stops calling it at the limit, so nothing is charged past it. It resets on {reset}."
        click = f"{config.CLICK_URL}/#/usage" if config.CLICK_URL else None
        try:
            await ntfy.send(title, body, ["warning"] if level < 100 else ["no_entry"], 3 if level < 100 else 4, click)
        except ProviderError as exc:
            log.warning("usage alert for %s failed: %s", e["key"], exc.message)
            continue
        db.cache_put(key, True)
        sent += 1
    return sent
