"""AeroDataBox via RapidAPI or API.Market. Docs: https://doc.aerodatabox.com/

- GET /flights/number/{number}/{dateLocal}  flight status / schedule (TIER 2, 2 units)
- GET /flights/{number}/delays              delay statistics by flight number (TIER 3, 6 units)

Both marketplaces meter API units, not requests, so usage is counted in units.
"""
from __future__ import annotations

from .. import config, db
from ..util import iso, parse_dt, parse_timespan
from .http import BudgetExceeded, NotConfigured, json_body, request

PROVIDER = "aerodatabox"
STATUS_UNITS = 2  # TIER 2
DELAYS_UNITS = 6  # TIER 3


def configured() -> bool:
    return bool(config.AERODATABOX_API_KEY)


def _endpoint() -> tuple[str, dict]:
    key = config.AERODATABOX_API_KEY or ""
    if config.AERODATABOX_VIA == "apimarket":
        return "https://prod.api.market/api/v1/aedbx/aerodatabox", {"x-api-market-key": key}
    return "https://aerodatabox.p.rapidapi.com", {"X-RapidAPI-Key": key, "X-RapidAPI-Host": "aerodatabox.p.rapidapi.com"}


def units_this_month() -> int:
    # For this provider the usage table's "calls" column holds API units.
    return int(db.get_usage(PROVIDER)["calls"])


async def _get(path: str, params: dict | None = None, units: int = STATUS_UNITS):
    if not configured():
        raise NotConfigured(PROVIDER, "AERODATABOX_API_KEY not set")
    cap = config.AERODATABOX_MAX_UNITS
    if cap and units_this_month() + units > cap:
        raise BudgetExceeded(PROVIDER, f"monthly cap of {cap} units reached")
    base, headers = _endpoint()
    resp = await request(PROVIDER, "GET", base + path, params=params, headers=headers, retries=1)
    db.add_usage(PROVIDER, units, 0)
    if resp.status_code == 204 or not resp.content.strip():
        return None
    return json_body(PROVIDER, resp)


async def flight_status(number: str, date_local: str) -> list[dict]:
    data = await _get(f"/flights/number/{number}/{date_local}",
                      {"withAircraftImage": "false", "withLocation": "false"})
    if isinstance(data, dict):  # some marketplaces wrap single results
        data = [data]
    return [normalize_status(fc) for fc in (data or [])]


async def delay_stats(number: str) -> dict | None:
    return await _get(f"/flights/{number}/delays", units=DELAYS_UNITS)


def _time(node: dict, key: str):
    v = node.get(key)
    if isinstance(v, dict):
        return parse_dt(v.get("utc")) or parse_dt(v.get("local"))
    return parse_dt(node.get(key + "Utc")) or parse_dt(node.get(key + "Local"))


def _movement(node: dict) -> dict:
    ap = node.get("airport") or {}
    loc = ap.get("location") or {}
    return {
        "iata": ap.get("iata"), "icao": ap.get("icao"),
        "name": ap.get("name") or ap.get("shortName"), "city": ap.get("municipalityName"),
        "country": ap.get("countryCode"), "lat": loc.get("lat"), "lon": loc.get("lon"), "tz": ap.get("timeZone"),
        "sched": iso(_time(node, "scheduledTime")),
        "revised": iso(_time(node, "revisedTime") or _time(node, "actualTime")),
        "predicted": iso(_time(node, "predictedTime")),
        "runway": iso(_time(node, "runwayTime")),
        "terminal": node.get("terminal"), "gate": node.get("gate"),
        "baggage": node.get("baggageBelt"), "checkin": node.get("checkInDesk"),
    }


def normalize_status(fc: dict) -> dict:
    airline = fc.get("airline") or {}
    return {
        "source": PROVIDER,
        "number": (fc.get("number") or "").replace(" ", ""),
        "status": fc.get("status"),
        "airline_name": airline.get("name"), "airline_iata": airline.get("iata"), "airline_icao": airline.get("icao"),
        "codeshare": fc.get("codeshareStatus"),
        "dep": _movement(fc.get("departure") or {}),
        "arr": _movement(fc.get("arrival") or {}),
    }


def _pick(entries: list[dict] | None, icao: str | None, hour_utc: int | None) -> dict | None:
    entries = [e for e in (entries or []) if not icao or (e.get("airportIcao") or "").upper() == icao.upper()]
    if not entries:
        return None
    if hour_utc is not None:
        for e in entries:
            if e.get("class") == "FlightAndHour" and e.get("scheduledHourUtc") == hour_utc:
                return e
    flight_level = [e for e in entries if e.get("class") == "Flight"]
    return (flight_level or entries)[0]


def share_within(percentiles: list[tuple[int, float]], limit: float) -> float | None:
    """Estimate the share of flights with delay <= limit from the 5..95 percentile curve."""
    pts = sorted((p, d) for p, d in percentiles if d is not None)
    if not pts:
        return None
    if pts[0][1] > limit:
        return float(max(0, pts[0][0] - 5)) if pts[0][0] > 5 else 2.5
    if pts[-1][1] <= limit:
        return float(min(100, pts[-1][0] + 2.5))
    for (p1, d1), (p2, d2) in zip(pts, pts[1:]):
        if d1 <= limit < d2:
            return round(p1 + (p2 - p1) * (limit - d1) / (d2 - d1), 1) if d2 != d1 else float(p1)
    return None


def panel_from_contract(entry: dict, basis: str, limit: float = 15.0) -> dict:
    pct = [(int(p.get("percentile")), parse_timespan(p.get("delay"))) for p in entry.get("delayPercentiles") or []]
    brackets = []
    for b in entry.get("numFlightsDelayedBrackets") or []:
        brackets.append({"from": parse_timespan(b.get("delayedFrom")), "to": parse_timespan(b.get("delayedTo")),
                         "num": b.get("num"), "pct": b.get("percentage")})
    pmap = dict(pct)
    return {
        "source": PROVIDER,
        "label": "AeroDataBox, long-run",
        "basis": basis,
        "n": entry.get("numConsideredFlights"),
        "period_from": entry.get("fromUtc"), "period_to": entry.get("toUtc"),
        "airport": entry.get("airportIcao"),
        "median": parse_timespan(entry.get("medianDelay")),
        "p75": pmap.get(75), "p90": pmap.get(90),
        "on_time_pct": share_within(pct, limit),
        "on_time_limit": limit,
        "late30_pct": (round(100 - share_within(pct, 30.0), 1) if share_within(pct, 30.0) is not None else None),
        "percentiles": [{"p": p, "min": d} for p, d in pct],
        "brackets": brackets,
        "estimated": True,
    }


def summarize_delays(contract: dict | None, dep_icao: str | None, arr_icao: str | None,
                     dep_hour_utc: int | None, arr_hour_utc: int | None) -> list[dict]:
    if not contract:
        return []
    out = []
    arr = _pick(contract.get("destinations"), arr_icao, arr_hour_utc)
    if arr:
        out.append(panel_from_contract(arr, "arrival"))
    dep = _pick(contract.get("origins"), dep_icao, dep_hour_utc)
    if dep:
        out.append(panel_from_contract(dep, "departure"))
    return out
