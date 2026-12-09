"""TfL Unified API journey planner (London). Powered by TfL Open Data."""
from __future__ import annotations

from datetime import datetime

from .. import config, db
from ..util import iso, tz
from .http import ProviderError, json_body, request

PROVIDER = "tfl"
LONDON = "Europe/London"

MODE_MAP = {
    "walking": "walk", "bus": "bus", "coach": "coach", "tube": "subway", "dlr": "subway",
    "elizabeth-line": "rail", "overground": "rail", "national-rail": "rail", "tram": "tram",
    "river-bus": "ferry", "cable-car": "other", "cycle": "bike", "replacement-bus": "bus",
}


def _local(s: str | None):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz(LONDON))
    return iso(dt)


# Trains only (no buses): TfL's quickest three can all be bus or Overground variants that are a minute faster
# than the obvious tube ride (to Bank, then the DLR), so we ask for rail too and pick from both.
RAIL_MODES = "tube,dlr,elizabeth-line,overground,national-rail,walking"


async def journeys(f_lat, f_lon, t_lat, t_lon, when_utc: datetime, arrive_by: bool = False) -> list[dict]:
    when = when_utc.astimezone(tz(LONDON))
    params = {"date": when.strftime("%Y%m%d"), "time": when.strftime("%H%M"), "timeIs": "Arriving" if arrive_by else "Departing",
              "journeyPreference": "LeastTime", "alternativeWalking": "false"}
    if config.TFL_APP_KEY:
        params["app_key"] = config.TFL_APP_KEY
    url = f"https://api.tfl.gov.uk/Journey/JourneyResults/{f_lat},{f_lon}/to/{t_lat},{t_lon}"
    resp = await request(PROVIDER, "GET", url, params=params, retries=1)
    db.add_usage(PROVIDER, 1, 0)
    if resp.status_code == 300:
        raise ProviderError(PROVIDER, "TfL could not resolve one of the locations")
    out = summarize(json_body(PROVIDER, resp))
    try:
        rail = await request(PROVIDER, "GET", url, params={**params, "mode": RAIL_MODES}, retries=0)
        db.add_usage(PROVIDER, 1, 0)
        if rail.status_code == 200:
            out += summarize(json_body(PROVIDER, rail))
    except ProviderError:
        pass  # the first answer is enough
    seen, unique = set(), []
    for o in out:
        k = (o["start"], o["end"], tuple(l["line"] or l["mode"] for l in o["legs"] if l["mode"] != "walk"))
        if k not in seen:
            seen.add(k)
            unique.append(o)
    return unique


def summarize(data: dict) -> list[dict]:
    out = []
    for jn in (data.get("journeys") or [])[:5]:
        legs = []
        for lg in jn.get("legs") or []:
            mode_obj = lg.get("mode") or {}
            raw = (mode_obj.get("id") or mode_obj.get("name") or "").lower()
            route_opts = lg.get("routeOptions") or []
            line = (route_opts[0].get("name") if route_opts else "") or ""
            legs.append({
                "mode": MODE_MAP.get(raw, "other"), "raw_mode": raw, "line": line,
                "summary": (lg.get("instruction") or {}).get("summary"),
                "from": (lg.get("departurePoint") or {}).get("commonName"),
                "to": (lg.get("arrivalPoint") or {}).get("commonName"),
                "minutes": lg.get("duration"), "disrupted": bool(lg.get("isDisrupted")),
            })
        fare = (jn.get("fare") or {}).get("totalCost")
        out.append({
            "minutes": jn.get("duration"),
            "start": _local(jn.get("startDateTime")), "end": _local(jn.get("arrivalDateTime")),
            "transfers": max(0, sum(1 for l in legs if l["mode"] not in ("walk",)) - 1),
            "legs": legs,
            "fare": round(fare / 100.0, 2) if isinstance(fare, (int, float)) and fare else None,
            "currency": "GBP",
        })
    return out
