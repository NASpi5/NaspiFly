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
import hashlib
import logging
import math
import re
from datetime import date, datetime, timedelta

from . import config, db
from .util import iso, month_key, now_utc

log = logging.getLogger("naspifly.usage")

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


def adb_ceiling() -> int | None:
    """AeroDataBox's cap in the .env file; 0 there means none (None here)."""
    return int(config.AERODATABOX_MAX_UNITS) if config.AERODATABOX_MAX_UNITS else None


def adb_cap() -> int | None:
    """AeroDataBox's monthly cap in API units, None for no cap: the .env ceiling, or the lower one set in the app.
    A limit of 0 set in the app stops every call; only the .env file's 0 means "no cap"."""
    ceiling = adb_ceiling()
    own = _stored().get("aerodatabox_max_units")
    if own is None:
        return ceiling
    return int(own) if ceiling is None else min(ceiling, int(own))


def set_limits(values: dict) -> dict:
    """Validates and stores what was changed in the app. Limits above the .env ceiling are refused, not clipped.
    "pause" is a change ({"flightaware": true}), not the whole list, so two quick switches can't undo each other."""
    with db._lock:  # read, change, write: one at a time
        out = dict(_stored())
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
                ceiling = adb_ceiling()
                if v < 0 or (ceiling is not None and v > ceiling):
                    raise ValueError(f"AeroDataBox's limit can be 0 to {ceiling} units, the ceiling in the .env file")
                out["aerodatabox_max_units"] = v
        for p in values.get("recheck") or []:
            if p not in PAUSABLE:
                raise ValueError("only FlightAware and AeroDataBox can be asked again")
            forget_quota(p)
        if values.get("pause") is not None:
            change = values["pause"]
            if not isinstance(change, dict) or any(k not in PAUSABLE for k in change):
                raise ValueError("only FlightAware and AeroDataBox can be paused")
            paused = set(out.get("paused") or [])
            for k, on in change.items():
                (paused.add if on else paused.discard)(k)
                if not on:
                    forget_quota(k)  # back on: ask afresh how much of the plan is left
            out["paused"] = sorted(paused)
        db.put_settings({LIMITS_KEY: out})
    return out


# ---------------------------------------------------------------- rate-limit headers

_RL = re.compile(r"^(?:x-)?rate-?limit-(?:(.+)-)?(limit|remaining|reset)$")
WINDOW = "short-term limit"   # X-RateLimit-Limit with no name: a per-second or per-minute gateway limit, as a rule
STALE_AFTER = timedelta(days=35)


def _account(provider: str) -> str:
    """Which account a quota belongs to: for AeroDataBox the marketplace and a fingerprint of the key, so a new key
    or a move to the other marketplace isn't judged by the old one's quota."""
    if provider != "aerodatabox":
        return ""
    key = (config.AERODATABOX_API_KEY or "").encode()
    return f"{config.AERODATABOX_VIA}:{hashlib.sha256(key).hexdigest()[:10]}"


def headers_seen(provider: str, headers) -> None:
    """Keeps a provider's own quota headers (X-RateLimit-Requests-Remaining and the like) as last seen."""
    got = {k.lower(): str(v)[:60] for k, v in headers.items() if _RL.match(k.lower())}
    if got:
        db.cache_put(f"ratelimit:{provider}", {"headers": got, "at": iso(now_utc()), "account": _account(provider)})


def forget_quota(provider: str) -> None:
    """Drops what the provider last said about its quota, so the next call asks it again (after a plan upgrade)."""
    db.execute("DELETE FROM cache WHERE key=?", (f"ratelimit:{provider}",))


def _num(v) -> int | None:
    try:
        f = float(str(v).split(",")[0].split(";")[0].strip())
    except ValueError:
        return None
    return int(f) if f == f and abs(f) < 1e15 else None  # not NaN, not infinite or absurd


def _reset_at(reset: int, at: datetime) -> datetime | None:
    """RapidAPI sends seconds until the quota resets; some send a Unix time, in seconds or milliseconds."""
    try:
        if reset > 100_000_000_000:  # milliseconds since 1970
            return datetime.fromtimestamp(reset / 1000, tz=at.tzinfo)
        if reset > 315_360_000:  # past ten years of seconds: a Unix time
            return datetime.fromtimestamp(reset, tz=at.tzinfo)
        return at + timedelta(seconds=reset) if reset >= 0 else None
    except (ValueError, OverflowError, OSError):
        return None


def _reported(provider: str, now: datetime | None = None) -> list[dict]:
    """The quotas a provider last reported and that still hold, e.g.
    [{"what": "requests", "limit": 400, "remaining": 312, "reset_at": ..., "at": ...}]. A quota whose reset time has
    passed described an earlier period and is left out; so is one with no reset time not heard of for 35 days."""
    from .util import parse_dt
    now = now or now_utc()
    hit = db.cache_get(f"ratelimit:{provider}")
    if not isinstance(hit, dict) or hit.get("account", "") != _account(provider):
        return []
    try:
        at = parse_dt(hit.get("at"))
    except Exception:  # noqa: BLE001 - a bad stamp: nothing to show
        return []
    if at is None:
        return []
    groups: dict[str, dict] = {}
    for k, v in (hit.get("headers") or {}).items():
        m = _RL.match(str(k))
        num = _num(v) if m else None
        if num is None:
            continue
        what = m.group(1).replace("-", " ") if m.group(1) else WINDOW
        groups.setdefault(what, {"what": what})[m.group(2)] = num
    out = []
    for g in groups.values():
        if "limit" not in g and "remaining" not in g:
            continue
        reset = g.pop("reset", None)
        when = _reset_at(reset, at) if reset is not None else None
        if when is not None:
            if when <= now:
                continue  # that period is over
            g["reset_at"] = iso(when)
        elif now - at > STALE_AFTER:
            continue
        g["at"] = iso(at)
        out.append(g)
    return sorted(out, key=lambda g: (g["what"] == WINDOW, g["what"]))


def quota_refusal(provider: str, units: int) -> str | None:
    """Why not to call: the provider itself said its plan's quota is used up, and that period hasn't ended yet."""
    for q in _reported(provider):
        if q["what"] == WINDOW or q.get("remaining") is None or "reset_at" not in q:
            continue
        need = units if "unit" in q["what"] else 1
        if q["remaining"] < need:
            return f"the plan's {q['what']} are used up until {q['reset_at'][:16].replace('T', ' ')} UTC (as the provider said)"
    return None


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


def _pct(used: float, cap: float) -> int:
    """Rounded down, for display: 99.6% shows as 99, not as a limit reached that isn't."""
    return min(math.floor(100 * used / cap + 1e-9), 999) if cap > 0 else 100


def _limit(key: str, month: dict, now: datetime) -> dict | None:
    """The limit a source is held to, how much of it is used, and where the month ends at the pace so far.
    "full": not even the cheapest call fits in what is left, so nothing more is called (from the exact numbers,
    as the guards decide). "warn": 80% or more used."""
    first, _nxt, days = _month_bounds(now)
    if key == "transitous":
        cap = int(config.TRANSITOUS_MAX_PLANS_PER_DAY)
        used = int(db.cache_get(f"transitous-plans-{now.date().isoformat()}") or 0)
        return {"unit": "plans", "per": "day", "cap": cap, "ceiling": cap, "used": used, "own": False,
                "pct": _pct(used, cap), "left": max(cap - used, 0), "full": used >= cap,
                "warn": cap <= 0 or used >= cap * WARN_PCT / 100}
    if key == "flightaware":
        cap, used, ceiling, unit = fa_budget(), round(month["cost"], 3), float(config.FLIGHTAWARE_BUDGET_USD), "usd"
        cheapest = 0.005  # one page of flights
    elif key == "aerodatabox":
        cap, used, ceiling, unit = adb_cap(), int(month["calls"]), adb_ceiling(), "units"
        cheapest = 2  # one flight status
    else:
        return None
    start = datetime.combine(first, datetime.min.time(), tzinfo=now.tzinfo)
    elapsed = max((now - start).total_seconds() / 86400, 1.0)  # a day at least, so the 1st doesn't project wildly
    pace = used / elapsed * days
    out = {"unit": unit, "per": "month", "cap": cap, "ceiling": ceiling, "used": used, "own": cap != ceiling,
           "projected": round(pace, 2) if unit == "usd" else round(pace)}
    if cap is None:  # AeroDataBox with no cap in the .env file and none set in the app
        return {**out, "pct": None, "left": None, "full": False, "warn": False}
    left = max(cap - used, 0)
    return {**out, "pct": _pct(used, cap), "left": round(left, 3) if unit == "usd" else left,
            "full": cap - used < cheapest - 1e-9, "warn": cap <= 0 or used >= cap * WARN_PCT / 100}


def _status(entry: dict) -> tuple[str, dict | None]:
    """ok, warn, stop, paused or off, and why: NaspiFly's own limit, or what the provider said is left."""
    if not entry["configured"]:
        return "off", None
    if entry.get("paused"):
        return "paused", None
    lim = entry.get("limit")
    if lim and lim.get("per") == "month" and lim.get("cap") is not None and lim["cap"] <= 0:
        return "paused", {"reason": "zero"}  # a limit of 0 is a choice, like a pause: no alerts, no reset date
    if lim and lim.get("full"):
        return "stop", {"reason": "limit"}
    worst = None
    for q in entry.get("reported") or []:
        if q["what"] == WINDOW or q.get("remaining") is None or "reset_at" not in q:
            continue
        need = (2 if entry["key"] == "aerodatabox" else 1) if "unit" in q["what"] else 1
        said = {"reason": "provider", "what": q["what"], "remaining": q["remaining"], "limit": q.get("limit"),
                "reset_at": q["reset_at"]}
        if q["remaining"] < need:  # the same rule quota_refusal() refuses calls by
            return "stop", said
        if q.get("limit") and q["remaining"] <= q["limit"] * (100 - WARN_PCT) / 100 and worst is None:
            worst = said
    if lim and lim.get("warn"):
        return "warn", {"reason": "limit"}
    if worst:
        return "warn", worst
    return "ok", None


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
                 "reported": _reported(key, now), "pausable": key in PAUSABLE, "paused": key in paused}
        if key == "aerodatabox":
            via = config.AERODATABOX_VIA
            entry["via"] = via
            entry["dashboard"] = ("https://api.market/" if via == "apimarket"
                                  else "https://rapidapi.com/developer/billing/subscriptions-and-usage")
        if key == "tfl":
            entry["app_key"] = bool(config.TFL_APP_KEY)
        entry["limit"] = _limit(key, month, now)
        entry["status"], entry["why"] = _status(entry)
        out.append(entry)
    since = (db.row("SELECT MIN(day) AS d FROM usage_day") or {}).get("d")
    return {"month": month_key(now), "month_days": days, "day_of_month": now.day,
            "daily_since": since,  # day-by-day counts began with this page; before it only months were kept
            "resets_on": nxt.isoformat(), "days": DAYS, "first_day": (now.date() - timedelta(days=DAYS - 1)).isoformat(),
            "warn_pct": WARN_PCT, "providers": out, "at": iso(now)}


def warnings(rep: dict | None = None) -> list[dict]:
    """Paid sources near or at a limit, theirs or NaspiFly's, for the nudge on the home screen."""
    out = []
    for e in (rep or report())["providers"]:
        if e["kind"] == "paid" and e["status"] in ("warn", "stop"):
            out.append({"key": e["key"], "name": e["name"], "status": e["status"],
                        "pct": (e.get("limit") or {}).get("pct"), "why": e.get("why"), "via": e.get("via")})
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
        if e["kind"] != "paid" or e["status"] in ("off", "paused") or not lim or lim.get("pct") is None:
            continue
        level = 100 if lim.get("full") else (WARN_PCT if lim.get("warn") else 0)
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
