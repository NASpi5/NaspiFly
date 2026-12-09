"""Transitous (MOTIS 2 API), community-run, for routing and geocoding outside London.

Usage policy (https://transitous.org/api/): open-source, non-commercial apps only; send a User-Agent with app name,
version and contact; show a link to https://transitous.org/sources/; keep /plan well under 720 requests a day.
"""
from __future__ import annotations

from datetime import datetime

from .. import config, db
from ..util import iso, now_utc, parse_dt
from .http import BudgetExceeded, NotConfigured, ProviderError, json_body, request

PROVIDER = "transitous"
_plan_version: list[int | None] = [None]
PLAN_VERSIONS = (7, 6, 5, 4, 3, 2, 1)

MODE_MAP = {
    "WALK": "walk", "BIKE": "bike", "RENTAL": "bike", "CAR": "car", "BUS": "bus", "COACH": "coach",
    "TRAM": "tram", "SUBWAY": "subway", "METRO": "subway", "FERRY": "ferry", "AIRPLANE": "plane",
    "RAIL": "rail", "HIGHSPEED_RAIL": "rail", "LONG_DISTANCE": "rail", "NIGHT_RAIL": "rail",
    "REGIONAL_FAST_RAIL": "rail", "REGIONAL_RAIL": "rail", "SUBURBAN": "rail", "FUNICULAR": "other",
    "AERIAL_LIFT": "other", "CABLE_CAR": "other", "ODM": "car", "FLEX": "bus",
}
# Ground transport only: these routes get you to or from an airport, and with flights allowed the planner
# happily sent Bari airport -> Bari centre via Cagliari and Florence (45 hours).
GROUND_MODES = "TRAM,SUBWAY,FERRY,AERIAL_LIFT,FUNICULAR,BUS,COACH,RAIL,HIGHSPEED_RAIL,LONG_DISTANCE," \
               "NIGHT_RAIL,REGIONAL_FAST_RAIL,REGIONAL_RAIL,SUBURBAN,ODM,FLEX"


def configured() -> bool:
    return bool(config.TRANSITOUS_CONTACT)


def _headers() -> dict:
    return {"User-Agent": config.user_agent()}


def _check_daily_cap():
    key = f"transitous-plans-{now_utc().date().isoformat()}"
    used = db.cache_get(key) or 0
    if used >= config.TRANSITOUS_MAX_PLANS_PER_DAY:
        raise BudgetExceeded(PROVIDER, "daily request cap reached")
    db.cache_put(key, used + 1)


async def plan(f_lat, f_lon, t_lat, t_lon, when_utc: datetime, arrive_by: bool = False) -> list[dict]:
    if not configured():
        raise NotConfigured(PROVIDER, "TRANSITOUS_CONTACT not set")
    _check_daily_cap()
    params = {"fromPlace": f"{f_lat},{f_lon}", "toPlace": f"{t_lat},{t_lon}", "time": iso(when_utc),
              "detailedTransfers": "false", "numItineraries": "4",
              "transitModes": GROUND_MODES}
    if arrive_by:
        params["arriveBy"] = "true"
    versions = (_plan_version[0],) if _plan_version[0] else PLAN_VERSIONS
    last_err: ProviderError | None = None
    for v in versions:
        try:
            resp = await request(PROVIDER, "GET", f"{config.TRANSITOUS_URL}/api/v{v}/plan", params=params,
                                 headers=_headers(), retries=1)
        except ProviderError as exc:
            last_err = exc
            if exc.status == 404:
                continue
            raise
        _plan_version[0] = v
        db.add_usage(PROVIDER, 1, 0)
        return summarize(json_body(PROVIDER, resp))
    raise last_err or ProviderError(PROVIDER, "no compatible /plan endpoint found")


# ---------------------------------------------------------------- timetables (Italian trains)

RAIL_MODES = "HIGHSPEED_RAIL,LONG_DISTANCE,NIGHT_RAIL,REGIONAL_FAST_RAIL,REGIONAL_RAIL,SUBURBAN,RAIL"
_versions: dict[str, int] = {}


async def _get_versioned(endpoint: str, params: dict) -> dict:
    """GET /api/v{n}/{endpoint}, newest version first; remembers the one that answered."""
    if not configured():
        raise NotConfigured(PROVIDER, "TRANSITOUS_CONTACT not set")
    known = _versions.get(endpoint)
    last_err: ProviderError | None = None
    for v in ((known,) if known else PLAN_VERSIONS):
        try:
            resp = await request(PROVIDER, "GET", f"{config.TRANSITOUS_URL}/api/v{v}/{endpoint}", params=params,
                                 headers=_headers(), retries=1)
        except ProviderError as exc:
            last_err = exc
            if exc.status == 404:
                continue
            raise
        _versions[endpoint] = v
        db.add_usage(PROVIDER, 1, 0)
        return json_body(PROVIDER, resp) or {}
    raise last_err or ProviderError(PROVIDER, f"no compatible /{endpoint} endpoint found")


async def stoptimes(stop_id: str, when_utc: datetime, window_s: int, arrive_by: bool = False) -> list[dict]:
    """Rail departures (or arrivals) at a stop from when_utc, for window_s seconds."""
    data = await _get_versioned("stoptimes", {
        "stopId": stop_id, "time": iso(when_utc), "window": str(window_s), "n": "1",
        "arriveBy": "true" if arrive_by else "false", "mode": RAIL_MODES})
    return data.get("stopTimes") or []


async def trip(trip_id: str) -> dict:
    """One run of a train with all its stops (and real-time times where Transitous has them)."""
    return await _get_versioned("trip", {"tripId": trip_id})


async def geocode(text: str, near: tuple[float, float] | None = None, place_type: str | None = None,
                  limit: int = 6) -> list[dict]:
    if not configured():
        raise NotConfigured(PROVIDER, "TRANSITOUS_CONTACT not set")
    params = {"text": text, "numResults": str(limit)}
    if near:
        params["place"] = f"{near[0]},{near[1]}"
    if place_type:
        params["type"] = place_type
    resp = await request(PROVIDER, "GET", f"{config.TRANSITOUS_URL}/api/v1/geocode", params=params,
                         headers=_headers(), retries=1)
    db.add_usage(PROVIDER, 1, 0)
    out = []
    for m in json_body(PROVIDER, resp) or []:
        areas = [a.get("name") for a in (m.get("areas") or []) if a.get("name")]
        out.append({"name": m.get("name"), "lat": m.get("lat"), "lon": m.get("lon"), "type": m.get("type"),
                    "country": m.get("country"), "area": ", ".join(areas[:2]), "id": m.get("id"),
                    "modes": [str(x).upper() for x in (m.get("modes") or [])]})
    return out


def _leg_line(lg: dict) -> str:
    # UK rail feeds put an opaque trip code (e.g. "LE244900") in displayName and tripShortName, with the
    # name people know ("Stansted Express") only in routeLongName: prefer that when displayName is just the code.
    display, trip = lg.get("displayName"), lg.get("tripShortName")
    if display and display == trip and not lg.get("routeShortName") and lg.get("routeLongName"):
        return str(lg["routeLongName"])
    for k in ("displayName", "routeShortName", "tripShortName", "routeLongName"):
        if lg.get(k):
            return str(lg[k])
    return ""


def summarize(data: dict) -> list[dict]:
    out = []
    for it in (data.get("itineraries") or [])[:5]:
        if any(str(lg.get("mode") or "").upper() == "AIRPLANE" for lg in it.get("legs") or []):
            continue
        legs = []
        for lg in it.get("legs") or []:
            mode = MODE_MAP.get(str(lg.get("mode") or "").upper(), "other")
            mins = round((lg.get("duration") or 0) / 60)
            if mode == "walk" and mins < 1:
                continue
            if legs and mode == "walk" and legs[-1]["mode"] == "walk":
                legs[-1]["minutes"] += mins
                legs[-1]["to"] = (lg.get("to") or {}).get("name")
                continue
            legs.append({
                "mode": mode, "raw_mode": lg.get("mode"), "line": _leg_line(lg), "headsign": lg.get("headsign"),
                "from": (lg.get("from") or {}).get("name"), "to": (lg.get("to") or {}).get("name"),
                "minutes": mins, "agency": lg.get("agencyName"), "disrupted": bool(lg.get("cancelled")),
                "summary": None,
            })
        out.append({
            "minutes": round((it.get("duration") or 0) / 60),
            "start": iso(parse_dt(it.get("startTime"))), "end": iso(parse_dt(it.get("endTime"))),
            "transfers": it.get("transfers", 0), "legs": legs, "fare": None, "currency": None,
        })
    return out
