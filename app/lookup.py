"""Turn what you type (flight number + date, stations + time, train number) into a stored trip."""
from __future__ import annotations

from datetime import date, timedelta

from . import italy, refdata
from .providers import aerodatabox, flightaware, rfi, transitous
from .providers.http import ProviderError
from .util import iso, local_to_utc, now_utc


def _airport_fields(prefix: str, code: str | None, override: dict | None = None) -> dict:
    a = refdata.airport(code) or {}
    o = override or {}
    return {
        f"{prefix}_code": (o.get("iata") or a.get("iata") or code or "").upper() or None,
        f"{prefix}_name": o.get("name") or a.get("name"),
        f"{prefix}_city": o.get("city") or a.get("city"),
        f"{prefix}_country": o.get("country") or a.get("country"),
        f"{prefix}_lat": o.get("lat") if o.get("lat") is not None else a.get("lat"),
        f"{prefix}_lon": o.get("lon") if o.get("lon") is not None else a.get("lon"),
        f"{prefix}_tz": o.get("tz") or a.get("tz"),
    }


async def lookup_flight(number: str, day: str) -> dict:
    key = refdata.flight_key(number)
    if not key:
        return {"candidates": [], "error": "That doesn't look like a flight number (e.g. FR8346, BA2490)."}
    errors: list[str] = []
    candidates: list[dict] = []
    if aerodatabox.configured():
        try:
            for s in await aerodatabox.flight_status(key, day):
                if not s["dep"]["sched"]:
                    continue
                candidates.append({
                    "kind": "flight", "code": key, "airline_icao": s.get("airline_icao"), "operator": s.get("airline_name"),
                    **_airport_fields("dep", s["dep"]["iata"] or s["dep"]["icao"], s["dep"]),
                    **_airport_fields("arr", s["arr"]["iata"] or s["arr"]["icao"], s["arr"]),
                    "sched_dep": s["dep"]["sched"], "sched_arr": s["arr"]["sched"], "local_date": day,
                    "source": "aerodatabox",
                })
        except ProviderError as exc:
            errors.append(f"AeroDataBox: {exc.message}")
    d = date.fromisoformat(day)
    today = now_utc().date()
    if not candidates and flightaware.configured() and today - timedelta(days=9) <= d <= today + timedelta(days=2):
        try:
            ident = refdata.flightaware_ident(key)
            found = await flightaware.flights(ident, start=local_to_utc(day, "00:00", "UTC") - timedelta(hours=14),
                                              end=local_to_utc(day, "23:59", "UTC") + timedelta(hours=14))
            for f in found:
                n = flightaware.normalize(f)
                if n["service_date"] != day:
                    continue
                candidates.append({
                    "kind": "flight", "code": key, "airline_icao": n.get("operator_icao"), "operator": None,
                    **_airport_fields("dep", n["dep_code"]), **_airport_fields("arr", n["arr_code"]),
                    "sched_dep": n["sched_dep"], "sched_arr": n["sched_arr"], "local_date": day, "source": "flightaware",
                })
        except ProviderError as exc:
            errors.append(f"FlightAware: {exc.message}")
    elif not candidates and flightaware.configured():
        errors.append("FlightAware only sees ~2 days ahead; enter the route manually or add an AeroDataBox key.")
    if not aerodatabox.configured() and not flightaware.configured():
        errors.append("No flight data key configured, so enter the route manually.")
    return {"candidates": candidates, "error": "; ".join(errors) or (None if candidates else "Flight not found on that date.")}


def manual_flight(number: str, day: str, dep: str, arr: str, dep_time: str, arr_time: str | None) -> dict:
    key = refdata.flight_key(number) or (number or "").upper().replace(" ", "")
    da, aa = refdata.airport(dep), refdata.airport(arr)
    if not da or not aa:
        raise ValueError("Unknown airport code: use IATA codes like STN, BRI, LHR.")
    sched_dep = local_to_utc(day, dep_time, da["tz"])
    sched_arr = None
    if arr_time:
        sched_arr = local_to_utc(day, arr_time, aa["tz"])
        if sched_arr < sched_dep:
            sched_arr += timedelta(days=1)
    parts = refdata.split_flight_number(key)
    return {
        "kind": "flight", "code": key, "airline_icao": refdata.airlines().get(parts[0]) if parts else None,
        **_airport_fields("dep", dep), **_airport_fields("arr", arr),
        "sched_dep": iso(sched_dep), "sched_arr": iso(sched_arr), "local_date": day,
    }


def uk_train(dep_crs: str, arr_crs: str, day: str, dep_time: str, arr_time: str | None) -> dict:
    a, b = refdata.station(dep_crs), refdata.station(arr_crs)
    if not a or not b:
        raise ValueError("Unknown station: pick it from the list (3-letter CRS codes like LST, SSD).")
    sched_dep = local_to_utc(day, dep_time, "Europe/London")
    sched_arr = None
    if arr_time:
        sched_arr = local_to_utc(day, arr_time, "Europe/London")
        if sched_arr < sched_dep:
            sched_arr += timedelta(days=1)
    return {
        "kind": "uk_rail", "code": None,
        "dep_code": a["crs"], "dep_name": a["name"], "dep_city": None, "dep_country": "GB",
        "dep_lat": a["lat"], "dep_lon": a["lon"], "dep_tz": "Europe/London",
        "arr_code": b["crs"], "arr_name": b["name"], "arr_city": None, "arr_country": "GB",
        "arr_lat": b["lat"], "arr_lon": b["lon"], "arr_tz": "Europe/London",
        "sched_dep": iso(sched_dep), "sched_arr": iso(sched_arr), "local_date": day,
    }


async def lookup_it_train(number: str, day: str, from_id: str | None = None, from_name: str | None = None) -> dict:
    """Find the train by its number at the station where you get on, with all its stops, so you can pick
    where you get off."""
    number = italy.digits(number)
    if not number:
        return {"candidates": [], "error": "Enter the train number (e.g. 9580)."}
    if not transitous.configured():
        return {"candidates": [], "error": "Looking trains up needs Transitous (TRANSITOUS_CONTACT). "
                                          "Type your stations and times instead."}
    try:
        if not from_id and from_name:
            hits = await italy.search_stations(from_name)
            from_id = hits[0]["id"] if hits else None
        if not from_id:
            return {"candidates": [], "error": "Pick the station where you get on from the suggestions."}
        cand = await italy.find_train(number, day, from_id)
    except ProviderError as exc:
        return {"candidates": [], "error": f"Transitous: {exc.message}"}
    if not cand:
        return {"candidates": [], "error": f"Train {number} doesn't call there that day in the timetable. Check the "
                                          "number and station, or type your stations and times (Italo isn't in it)."}
    return {"candidates": [cand], "error": None}


async def it_train(number: str, day: str, dep_name: str, arr_name: str, dep_time: str, arr_time: str | None,
                   dep_code: str | None = None, arr_code: str | None = None, trip_id: str | None = None,
                   stops: list[dict] | None = None, operator: str | None = None) -> dict:
    sched_dep = local_to_utc(day, dep_time, "Europe/Rome")
    sched_arr = None
    if arr_time:
        sched_arr = local_to_utc(day, arr_time, "Europe/Rome")
        if sched_arr < sched_dep:
            sched_arr += timedelta(days=1)
    trip = {
        "kind": "it_rail", "code": italy.digits(number), "operator": (operator or "").strip()[:40] or None,
        "dep_code": dep_code, "dep_name": italy.pretty(dep_name), "dep_city": None, "dep_country": "IT", "dep_tz": "Europe/Rome",
        "arr_code": arr_code, "arr_name": italy.pretty(arr_name), "arr_city": None, "arr_country": "IT", "arr_tz": "Europe/Rome",
        "dep_lat": None, "dep_lon": None, "arr_lat": None, "arr_lon": None,
        "sched_dep": iso(sched_dep), "sched_arr": iso(sched_arr), "local_date": day,
        "options": {},
    }
    mine = italy.your_stops(stops, dep_name, arr_name, dep_code, arr_code)
    if mine:
        trip["options"] = {"it": {"trip_id": trip_id, "stops": mine}}
    by_name = {rfi.norm(s.get("name")): s for s in stops or []}
    for prefix, name in (("dep", dep_name), ("arr", arr_name)):
        s = by_name.get(rfi.norm(name))
        if s and s.get("lat") is not None:
            trip[f"{prefix}_lat"], trip[f"{prefix}_lon"] = s["lat"], s["lon"]
    # Station coordinates for routing when the timetable didn't give them: ask Transitous, biased to Italy.
    if transitous.configured():
        for prefix, name in (("dep", dep_name), ("arr", arr_name)):
            if trip[f"{prefix}_lat"] is not None:
                continue
            try:
                hits = await italy.search_stations(name)
            except ProviderError:
                hits = []
            if hits and hits[0].get("lat") is not None:
                trip[f"{prefix}_lat"], trip[f"{prefix}_lon"] = hits[0]["lat"], hits[0]["lon"]
    return trip


def default_checklist(kind: str, settings: dict) -> list[dict]:
    items = settings["checklist_flight"] if kind == "flight" else settings["checklist_train"]
    return [{"text": t, "done": False} for t in items]
