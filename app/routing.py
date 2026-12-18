"""'Ways home / to the centre' and 'getting there': TfL inside London, Transitous elsewhere."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from . import db, refdata
from .providers import tfl, transitous
from .providers.http import ProviderError
from .util import haversine_km, in_london, iso, now_utc, parse_dt, round_coord

log = logging.getLogger("puntuale.routing")
NEAR_KM = 150
# What the airport's own stop is called locally: transit feeds say "Aeroporto", not "Bari / Palese International Airport".
LOCAL_AIRPORT_WORD = {"IT": "Aeroporto", "PT": "Aeroporto", "BR": "Aeroporto", "ES": "Aeropuerto", "FR": "Aéroport",
                      "BE": "Airport", "DE": "Flughafen", "AT": "Flughafen", "CH": "Flughafen", "NL": "Luchthaven",
                      "PL": "Lotnisko", "CZ": "Letiště", "SE": "Flygplats", "DK": "Lufthavn", "NO": "Lufthavn",
                      "FI": "Lentoasema", "TR": "Havalimanı"}
AIRPORT_WORDS = ("airport", "aeroporto", "aeroport", "aéroport", "aeropuerto", "flughafen", "luchthaven", "lotnisko",
                 "letiště", "flygplats", "lufthavn", "lentoasema", "havalimani",
                 "havalimanı", "terminal")


async def airport_access(code: str | None, lat: float, lon: float) -> tuple[float, float]:
    """Where to route to or from an airport. Reference points sit on the airfield, often mid-runway, and
    walking routers start badly from there (Stansted's gave a 22-hour route), so use the airport's own
    station or stop instead: found once with Transitous and kept. Falls back to the reference point.
    Stops right on the reference point are skipped: those come from flight timetables, not the ground."""
    code = (code or "").strip().upper()
    if not code or not transitous.configured():
        return lat, lon
    key = f"airport-access3-{code}"
    hit = db.cache_get(key, max_age_s=180 * 86400)
    if hit and not (hit.get("fallback") and db.cache_get(key, max_age_s=3 * 86400) is None):
        return hit["lat"], hit["lon"]
    ap = refdata.airport(code) or {}
    near, named = [], []
    try:
        local = LOCAL_AIRPORT_WORD.get((ap.get("country") or "").upper())
        queries = [ap.get("name"), local, "Airport", ap.get("city")]
        for text in [q for q in dict.fromkeys(queries) if q]:
            for s in await transitous.geocode(text, near=(lat, lon), place_type="STOP", limit=10):
                if s.get("lat") is None or s.get("lon") is None:
                    continue
                modes = set(s.get("modes") or [])
                if modes and modes <= {"AIRPLANE", "AIR", "FLIGHT"}:
                    continue
                d = haversine_km(lat, lon, s["lat"], s["lon"])
                if d < 0.15 or d > 6:
                    continue
                near.append((d, s))
                if any(w in (s.get("name") or "").lower() for w in AIRPORT_WORDS):
                    named.append((d, s))
            if named:
                break
    except ProviderError as exc:
        log.info("airport access lookup for %s failed: %s", code, exc.message)
        return lat, lon
    pool = named or [x for x in near if x[0] <= 2.5]
    if pool:
        pick = min(pool, key=lambda x: x[0])[1]
        db.cache_put(key, {"lat": pick["lat"], "lon": pick["lon"], "name": pick.get("name")})
        return pick["lat"], pick["lon"]
    db.cache_put(key, {"lat": lat, "lon": lon, "fallback": True})  # try again in a few days
    return lat, lon


def score(o: dict) -> float:
    """Lower is better: time, plus a few minutes for each change, each bus and long walks, so the obvious
    two-train route beats a three-leg one that saves a minute."""
    legs = o.get("legs") or []
    rides = [lg for lg in legs if lg.get("mode") != "walk"]
    buses = sum(1 for lg in rides if lg.get("mode") in ("bus", "coach"))
    walk = sum(lg.get("minutes") or 0 for lg in legs if lg.get("mode") == "walk")
    return (o.get("minutes") or 0) + 8 * max(0, len(rides) - 1) + 3 * buses + 0.5 * max(0, walk - 15)


def signature(o: dict) -> tuple:
    return tuple((lg.get("line") or lg.get("mode") or "") for lg in o.get("legs") or [] if lg.get("mode") != "walk")


def wait_min(o: dict, when: datetime | None) -> float:
    start = parse_dt(o.get("start"))
    return max(0.0, (start - when).total_seconds() / 60) if start and when else 0.0


def rank(options: list[dict], when: datetime | None = None) -> list[dict]:
    """One option per route (the first to leave after `when`), best route first. The wait until it leaves counts
    like time on board: late at night a route whose first train is at 05:30 drops below the night bus."""
    first: dict[tuple, dict] = {}
    for o in options:
        start = parse_dt(o.get("start"))
        if when and start and start < when - timedelta(minutes=2):
            continue  # already gone by the time you get there
        k = signature(o)
        if k not in first or (o.get("start") or "") < (first[k].get("start") or ""):
            first[k] = o
    out = [{**o, "wait_min": round(wait_min(o, when))} if when else o for o in first.values()]
    return sorted(out, key=lambda o: score(o) + wait_min(o, when))


def _bucket(dt: datetime) -> str:
    return dt.strftime("%Y%m%d%H") + ("00" if dt.minute < 30 else "30")


async def route(src: dict, dst: dict, when_utc: datetime, refresh: bool = False, arrive_by: bool = False) -> dict:
    """src/dst: {name, lat, lon, private?}. Private points (your places) are rounded to ~110 m."""
    def pt(p):
        if p.get("private"):
            return round_coord(p["lat"]), round_coord(p["lon"])
        return round(p["lat"], 5), round(p["lon"], 5)

    (flat, flon), (tlat, tlon) = pt(src), pt(dst)
    key = f"route-{flat},{flon}-{tlat},{tlon}-{_bucket(when_utc)}{'-arr' if arrive_by else ''}"
    if not refresh:
        hit = db.cache_get(key, 6 * 3600)
        if hit is not None:
            return hit
    dist = haversine_km(flat, flon, tlat, tlon)
    result = {"from": src.get("name"), "to": dst.get("name"), "km": round(dist, 1), "options": [],
              "provider": None, "error": None, "when": iso(when_utc)}
    use_tfl = (in_london(flat, flon) or in_london(tlat, tlon)) and dist < 100
    errors = []
    if use_tfl:
        try:
            result["options"] = await tfl.journeys(flat, flon, tlat, tlon, when_utc, arrive_by)
            result["provider"] = "tfl"
        except ProviderError as exc:
            errors.append(f"TfL: {exc.message}")
    if not result["options"]:
        if transitous.configured():
            try:
                result["options"] = await transitous.plan(flat, flon, tlat, tlon, when_utc, arrive_by)
                result["provider"] = "transitous"
            except ProviderError as exc:
                errors.append(f"Transitous: {exc.message}")
        elif not use_tfl:
            errors.append("Set TRANSITOUS_CONTACT to get live options outside London.")
    if not result["options"]:
        result["error"] = "; ".join(errors) or "No public transport options found."
    if result["options"] or not errors:  # a planner's failure is asked again next time, not kept for six hours
        db.cache_put(key, result)
    return result


def places() -> list[dict]:
    return db.rows("SELECT * FROM places ORDER BY is_home DESC, id")


def nearest_place(lat, lon) -> dict | None:
    best, best_d = None, NEAR_KM
    for p in places():
        d = haversine_km(lat, lon, p["lat"], p["lon"])
        if d <= best_d:
            best, best_d = p, d
    return best


async def city_centre(city: str | None, near: tuple[float, float]) -> dict | None:
    settings = db.get_settings()
    if not city:
        return None
    if city.strip().lower() == "london" or in_london(*near):
        c = settings["london_centre"]
        return {"name": f"Central London ({c['name']})", "lat": c["lat"], "lon": c["lon"]}
    key = f"centre-{city.lower()}"
    hit = db.cache_get(key, 60 * 86400)
    if hit:
        return hit
    if not transitous.configured():
        return None
    try:
        matches = await transitous.geocode(city, near=near, place_type="PLACE", limit=5)
    except ProviderError as exc:
        log.info("centre geocode failed: %s", exc.message)
        return None
    for m in matches:
        if m.get("lat") is not None and haversine_km(near[0], near[1], m["lat"], m["lon"]) < 80:
            out = {"name": f"{city} centre", "lat": m["lat"], "lon": m["lon"]}
            db.cache_put(key, out)
            return out
    return None


async def ways_from_arrival(trip: dict, refresh: bool = False, live: dict | None = None, only_stay: bool = False) -> dict:
    """Ways from where you arrive to where you're staying, home and (after a flight) the city centre. only_stay: at a
    connection, where only a night's stay between the two legs is worth a route."""
    if trip.get("arr_lat") is None:
        return {"from": trip.get("arr_name"), "routes": [], "note": "Arrival location unknown."}
    arrival = {"name": trip.get("arr_name") or trip.get("arr_code"), "lat": trip["arr_lat"], "lon": trip["arr_lon"]}
    arr_time = parse_dt((live or {}).get("arr_est")) or parse_dt(trip.get("sched_arr")) \
        or parse_dt(trip["sched_dep"]) + timedelta(hours=2)
    exit_min = 25 if trip["kind"] == "flight" else 3
    when = max(arr_time + timedelta(minutes=exit_min), now_utc())
    targets = []
    if trip.get("stay_lat") is not None:
        targets.append(("stay", trip.get("stay_name") or "Where you're staying",
                        {"name": trip.get("stay_name"), "lat": trip["stay_lat"], "lon": trip["stay_lon"], "private": True}))
    home = None if only_stay else nearest_place(arrival["lat"], arrival["lon"])
    # Skip "home" when the trip takes you away from it (e.g. the train out to the airport).
    if home and trip.get("dep_lat") is not None and \
            haversine_km(trip["dep_lat"], trip["dep_lon"], home["lat"], home["lon"]) < \
            haversine_km(arrival["lat"], arrival["lon"], home["lat"], home["lon"]):
        home = None
    if home:
        targets.append(("home", home["name"], {"name": home["name"], "lat": home["lat"], "lon": home["lon"], "private": True}))
    if trip["kind"] == "flight" and not only_stay:
        centre = await city_centre(trip.get("arr_city"), (arrival["lat"], arrival["lon"]))
        if centre and haversine_km(arrival["lat"], arrival["lon"], centre["lat"], centre["lon"]) > 2:
            targets.append(("centre", centre["name"], centre))
    origin = arrival
    if trip["kind"] == "flight":
        alat, alon = await airport_access(trip.get("arr_code"), arrival["lat"], arrival["lon"])
        origin = {**arrival, "lat": alat, "lon": alon}
    results = await asyncio.gather(*(route(origin, dst, when, refresh) for _, _, dst in targets))
    routes = []
    for (kind, label, dst), res in zip(targets, results):
        routes.append({"kind": kind, "label": label, "lat": dst["lat"], "lon": dst["lon"],
                       **res, "options": rank(res.get("options") or [], when)})
    note = None
    if not targets:
        note = ("Add a home or place in Settings (or a 'staying at' address on the trip) to see ways onward."
                if not places() else "No onward routes for this trip: it takes you away from your saved places.")
    return {"from": arrival["name"], "when": iso(when), "routes": routes, "note": note}


def homeward(trip: dict) -> bool:
    """True when the trip brings you back toward one of your places (e.g. the train home from the airport)."""
    if trip.get("dep_lat") is None or trip.get("arr_lat") is None:
        return False
    place = nearest_place(trip["arr_lat"], trip["arr_lon"])
    if not place:
        return False
    return haversine_km(trip["dep_lat"], trip["dep_lon"], place["lat"], place["lon"]) > \
        haversine_km(trip["arr_lat"], trip["arr_lon"], place["lat"], place["lon"])


async def getting_there(trip: dict, buffer_min: int, refresh: bool = False) -> dict | None:
    """Latest sensible way from your nearest place to the departure point, arriving buffer_min early."""
    if trip.get("dep_lat") is None:
        return None
    home = nearest_place(trip["dep_lat"], trip["dep_lon"])
    if not home:
        return None
    # A trip that heads toward this place (airport train home) doesn't start from it.
    if trip.get("arr_lat") is not None and \
            haversine_km(home["lat"], home["lon"], trip["arr_lat"], trip["arr_lon"]) < \
            haversine_km(home["lat"], home["lon"], trip["dep_lat"], trip["dep_lon"]):
        return None
    dep = parse_dt(trip["sched_dep"])
    target_arrival = dep - timedelta(minutes=buffer_min)
    src = {"name": home["name"], "lat": home["lat"], "lon": home["lon"], "private": True}
    dlat, dlon = trip["dep_lat"], trip["dep_lon"]
    if trip["kind"] == "flight":
        dlat, dlon = await airport_access(trip.get("dep_code"), dlat, dlon)
    dst = {"name": trip.get("dep_name"), "lat": dlat, "lon": dlon}
    # Arrive-by search, then take the latest option that still gets there in time.
    res = await route(src, dst, target_arrival, refresh, arrive_by=True)
    slack = timedelta(minutes=2)
    good = [o for o in res.get("options") or []
            if parse_dt(o.get("end")) and parse_dt(o.get("start"))
            and target_arrival - timedelta(hours=3) <= parse_dt(o["end"]) <= target_arrival + slack]
    # The latest departure of each route, then the most sensible route (not just the one leaving a minute later).
    latest: dict[tuple, dict] = {}
    for o in good:
        k = signature(o)
        if k not in latest or o["start"] > latest[k]["start"]:
            latest[k] = o
    best = min(latest.values(), key=lambda o: (score(o), -parse_dt(o["start"]).timestamp())) if latest else None
    if best is None and res.get("options"):
        # Timetable didn't line up (e.g. far-future date): keep the fastest route's shape, shift it to arrive on time.
        fastest = min(res["options"], key=score)
        mins = fastest.get("minutes") or 0
        best = {**fastest, "start": iso(target_arrival - timedelta(minutes=mins)), "end": iso(target_arrival),
                "estimated": True}
    return {"from": home["name"], "provider": res.get("provider"), "error": res.get("error"),
            "target_arrival": iso(target_arrival), "best": best, "options": res.get("options") or []}
