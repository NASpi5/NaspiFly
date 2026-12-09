"""FlightAware AeroAPI v4 (Personal tier). Docs: https://www.flightaware.com/aeroapi/portal/documentation

/flights/{ident} costs $0.005 per result set (page of 15). Personal tier returns ~10 days back and
~2 days ahead. A budget guard keeps the monthly spend under the free $5.
"""
from __future__ import annotations

from datetime import timedelta
from urllib.parse import quote

from .. import config, db
from ..util import iso, minutes_between, now_utc, parse_dt, tz
from .http import BudgetExceeded, NotConfigured, json_body, request

COST_PER_PAGE = 0.005
PROVIDER = "flightaware"


def configured() -> bool:
    return bool(config.FLIGHTAWARE_API_KEY)


def spend_this_month() -> float:
    return round(db.get_usage(PROVIDER)["cost"], 3)


async def flights(ident: str, start=None, end=None, max_pages: int = 1) -> list[dict]:
    if not configured():
        raise NotConfigured(PROVIDER, "FLIGHTAWARE_API_KEY not set")
    if spend_this_month() + COST_PER_PAGE * max_pages > config.FLIGHTAWARE_BUDGET_USD:
        raise BudgetExceeded(PROVIDER, f"monthly budget ${config.FLIGHTAWARE_BUDGET_USD:.2f} reached")
    params = {"ident_type": "designator", "max_pages": max_pages}
    if start:
        params["start"] = iso(start)
    if end:
        params["end"] = iso(end)
    resp = await request(PROVIDER, "GET", f"{config.FLIGHTAWARE_URL}/flights/{ident}", params=params,
                         headers={"x-apikey": config.FLIGHTAWARE_API_KEY}, retries=1)
    data = json_body(PROVIDER, resp)
    pages = max(1, int(data.get("num_pages") or 1))
    db.add_usage(PROVIDER, 1, COST_PER_PAGE * pages)
    return data.get("flights") or []


POSITION_COST = 0.010  # per result set, from the AeroAPI price list


async def position(fa_flight_id: str) -> dict | None:
    """Where a flight is now: one /flights/{id}/position call. None if there's no position yet."""
    if not configured():
        raise NotConfigured(PROVIDER, "FLIGHTAWARE_API_KEY not set")
    if spend_this_month() + POSITION_COST > config.FLIGHTAWARE_BUDGET_USD:
        raise BudgetExceeded(PROVIDER, f"monthly budget ${config.FLIGHTAWARE_BUDGET_USD:.2f} reached")
    resp = await request(PROVIDER, "GET", f"{config.FLIGHTAWARE_URL}/flights/{quote(fa_flight_id, safe='')}/position",
                         headers={"x-apikey": config.FLIGHTAWARE_API_KEY}, retries=1)
    db.add_usage(PROVIDER, 1, POSITION_COST)
    lp = json_body(PROVIDER, resp).get("last_position") or {}
    if lp.get("latitude") is None or lp.get("longitude") is None:
        return None
    alt = lp.get("altitude")
    return {"lat": lp["latitude"], "lon": lp["longitude"], "alt_ft": int(alt) * 100 if alt is not None else None,
            "speed_kt": lp.get("groundspeed"), "heading": lp.get("heading"), "at": lp.get("timestamp")}


def _first(f: dict, *keys):
    for k in keys:
        v = parse_dt(f.get(k))
        if v:
            return v
    return None


def _delay(f: dict, which: str) -> float | None:
    """Delay once the movement actually happened. FlightAware's own *_delay fields use gate times,
    falling back to runway times, so prefer them; otherwise compare like with like."""
    if which == "dep":
        field, pairs = "departure_delay", (("actual_out", "scheduled_out"), ("actual_off", "scheduled_off"))
    else:
        field, pairs = "arrival_delay", (("actual_in", "scheduled_in"), ("actual_on", "scheduled_on"))
    if not any(f.get(a) for a, _ in pairs):
        return None
    if f.get(field) is not None:
        return round(float(f[field]) / 60.0, 1)
    for a, s in pairs:
        if f.get(a) and f.get(s):
            return minutes_between(parse_dt(f[a]), parse_dt(f[s]))
    return None


def normalize(f: dict) -> dict:
    o, d = f.get("origin") or {}, f.get("destination") or {}
    sched_dep = _first(f, "scheduled_out", "scheduled_off")
    sched_arr = _first(f, "scheduled_in", "scheduled_on")
    est_dep = _first(f, "actual_out", "actual_off", "estimated_out", "estimated_off")
    est_arr = _first(f, "actual_in", "actual_on", "estimated_in", "estimated_on")
    dep_delay_now = f.get("departure_delay")
    arr_delay_now = f.get("arrival_delay")
    service_date = sched_dep.astimezone(tz(o.get("timezone"))).date().isoformat() if sched_dep else None
    return {
        "source": PROVIDER,
        "source_id": f.get("fa_flight_id"),
        "ident": f.get("ident_iata") or f.get("ident"),
        "dep_code": o.get("code_iata") or o.get("code"),
        "arr_code": d.get("code_iata") or d.get("code"),
        "dep_name": o.get("name"), "arr_name": d.get("name"),
        "dep_city": o.get("city"), "arr_city": d.get("city"),
        "dep_tz": o.get("timezone"), "arr_tz": d.get("timezone"),
        "service_date": service_date,
        "sched_dep": iso(sched_dep), "sched_arr": iso(sched_arr),
        "act_dep": iso(_first(f, "actual_out", "actual_off")),
        "act_arr": iso(_first(f, "actual_in", "actual_on")),
        "est_dep": iso(est_dep), "est_arr": iso(est_arr),
        "dep_delay": _delay(f, "dep"), "arr_delay": _delay(f, "arr"),
        "dep_delay_now": round(dep_delay_now / 60.0, 1) if dep_delay_now is not None else None,
        "arr_delay_now": round(arr_delay_now / 60.0, 1) if arr_delay_now is not None else None,
        "cancelled": bool(f.get("cancelled")),
        "diverted": bool(f.get("diverted")),
        "status": f.get("status"),
        "gate_dep": f.get("gate_origin"), "terminal_dep": f.get("terminal_origin"),
        "gate_arr": f.get("gate_destination"), "terminal_arr": f.get("terminal_destination"),
        "baggage": f.get("baggage_claim"),
        "operator_icao": f.get("operator_icao") or f.get("operator"),
    }


async def history(ident: str, key: str, days: int = 10) -> list[dict]:
    """Fetch the recent runs of a flight and store the finished ones as observations."""
    now = now_utc()
    found = await flights(ident, start=now - timedelta(days=days), end=now + timedelta(days=2), max_pages=2)
    out = []
    for f in found:
        n = normalize(f)
        out.append(n)
        finished = n["act_arr"] or n["cancelled"] or (n["act_dep"] and n["diverted"])
        if n["source_id"] and finished:
            db.upsert_observation({**n, "kind": "flight", "key": key})
    return out
