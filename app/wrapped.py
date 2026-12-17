"""Your year in travel: the numbers behind the Wrapped stories, worked out from archive rows only. Whatever the
rows don't say stays None, and the page skips that slide."""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime

from . import archive, stats
from .util import parse_dt, tz

EARTH_KM = 40075.0  # once round the equator
MOON_KM = 384400.0
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")


def _ref(r: dict) -> dict:
    """Enough of a trip to name it on a slide and open it from there."""
    return {"id": r.get("id"), "trip_id": r.get("trip_id"), "kind": r["kind"], "code": r.get("code"),
            "route": archive.route_label(r), "dep_city": r.get("dep_city") or r.get("dep_name"),
            "arr_city": r.get("arr_city") or r.get("arr_name"), "date": r["local_date"]}


def _local_dep(r: dict) -> datetime | None:
    """When it left, on the clock where it left from (the timetable time: the one you planned your day by)."""
    dt = parse_dt(r.get("sched_dep")) or parse_dt(r.get("act_dep"))
    return dt.astimezone(tz(r.get("dep_tz"))) if dt else None


def _weekday(r: dict) -> int:
    local = _local_dep(r)
    return local.weekday() if local else date.fromisoformat(r["local_date"]).weekday()


def _of(k: int, n: int, start: bool = True) -> str:
    """'4 of your 10 trips', 'All 3 of your trips', 'Your only trip'."""
    if n == 1:
        s = "your only trip"
    elif k == n:
        s = f"all {n} of your trips"
    else:
        s = f"{k} of your {n} trips"
    return s[0].upper() + s[1:] if start else s


def _timed(k: int, timed: int, n: int, what: str) -> str:
    """Said of the trips with a departure time only, when some have none (flights typed in with just the date)."""
    if timed == n:
        return f"{_of(k, n)} {what}."
    if timed == 1:
        return f"The one trip with a departure time {what}."
    return f"Of the {timed} trips with a departure time, {'all' if k == timed else k} {what}."


def _persona(taken: list[dict], deps: list[tuple[dict, datetime]], top_route: dict | None,
             countries: list[str]) -> dict | None:
    if not taken:
        return None
    n, timed = len(taken), len(deps)
    early = sum(1 for _, t in deps if t.hour < 8)
    late = sum(1 for _, t in deps if t.hour >= 20)
    weekend = sum(1 for r in taken if _weekday(r) >= 4)  # Friday, Saturday, Sunday
    # The clock only says something about the year when at least half its trips have a time.
    clocked = timed and timed * 2 >= n
    if clocked and early / timed >= 0.3:
        return {"name": "Early bird", "why": _timed(early, timed, n, "left before 8 in the morning")}
    if clocked and late / timed >= 0.3:
        return {"name": "Night owl", "why": _timed(late, timed, n, "left at 8 in the evening or later")}
    if weekend / n >= 0.5:
        return {"name": "Weekender", "why": f"{_of(weekend, n)} started on a Friday, Saturday or Sunday."}
    if top_route and top_route["count"] / n >= 0.4:
        return {"name": "Commuter", "why": f"{top_route['route']} was {_of(top_route['count'], n, start=False)}."}
    if len(countries) >= 5:
        return {"name": "Explorer", "why": f"Your trips took in {len(countries)} countries."}
    return {"name": "Traveller", "why": f"{n} trip{'s' if n != 1 else ''}, and no one habit stood out."}


def _punctuality(taken: list[dict]) -> dict | None:
    """On time as the rest of the app counts it: by arrival, or by departure when the arrival isn't known;
    within 15 min for a flight, 5 for a train. A cancelled trip is counted as cancelled, not here."""
    judged = []
    for r in taken:
        d = r.get("arr_delay") if r.get("arr_delay") is not None else r.get("dep_delay")
        if d is not None:
            judged.append((r, float(d), stats.FLIGHT_LIMIT if r["kind"] == "flight" else stats.TRAIN_LIMIT))
    if not judged:
        return None
    worst = max(judged, key=lambda j: j[1])
    arrivals = [float(r["arr_delay"]) for r in taken if r.get("arr_delay") is not None]
    return {
        "n_with_data": len(judged),
        "on_time_pct": round(100.0 * sum(1 for _, d, limit in judged if d <= limit) / len(judged), 1),
        "most_delayed": {**_ref(worst[0]), "delay_min": int(round(worst[1]))} if worst[1] > 0 else None,
        "total_delay_min": int(round(sum(d for d in arrivals if d > 0))) if arrivals else None,
    }


def build(year: int, rows: list[dict], earlier_rows: list[dict]) -> dict:
    """The year's numbers from its archive rows; earlier_rows (every year before) tell which countries are new."""
    taken = sorted((r for r in rows if not r["cancelled"]), key=archive.when)
    flights = [r for r in taken if r["kind"] == "flight"]
    trains = [r for r in taken if r["kind"] != "flight"]

    km = [r["distance_km"] for r in flights if r.get("distance_km") is not None]
    km_flown = sum(km) if km else None
    rail = [r["distance_km"] for r in trains if r.get("distance_km") is not None]
    air_min = [r["minutes"] for r in flights if r.get("minutes")]

    visits: Counter = Counter()
    names: dict[str, dict] = {}
    for r in flights:
        for side in ("dep", "arr"):
            code = r.get(f"{side}_code")
            if code:
                visits[code] += 1
                names.setdefault(code, {"code": code, "name": r.get(f"{side}_name"), "city": r.get(f"{side}_city"),
                                        "country": r.get(f"{side}_country")})
    # Ties go to the airport you went to first (Counter keeps first-seen order, sorted() keeps ties in place).
    airports = [{**names[c], "visits": n} for c, n in sorted(visits.items(), key=lambda kv: -kv[1])]

    countries = archive.countries(taken)
    before = set(archive.countries([r for r in earlier_rows if not r["cancelled"]]))
    # With nothing archived before this year there is no telling which countries are new.
    new_countries = [c for c in countries if c not in before] if before else None

    routes = Counter((r["kind"] == "flight", archive.route_label(r)) for r in taken)
    top_route = None
    if routes:
        (is_flight, label), count = routes.most_common(1)[0]
        if count >= 2:
            top_route = {"route": label, "count": count, "kind": "flight" if is_flight else "train"}

    airlines = Counter(r.get("operator") or r.get("airline_icao") for r in flights if r.get("operator") or r.get("airline_icao"))
    top_airline = None
    if airlines:
        name, count = airlines.most_common(1)[0]
        top_airline = {"name": name, "count": count}

    measured = sorted((r for r in flights if r.get("distance_km") is not None), key=lambda r: r["distance_km"])

    def flight_km(r):
        return {**_ref(r), "km": int(round(r["distance_km"]))}

    deps = [(r, t) for r in taken if (t := _local_dep(r))]
    by_clock = sorted(deps, key=lambda d: (d[1].hour, d[1].minute))

    def at(d):
        return {**_ref(d[0]), "time": d[1].strftime("%H:%M")}

    months = Counter(int(r["local_date"][5:7]) for r in taken)
    busiest = max(months.items(), key=lambda kv: (kv[1], -kv[0])) if months else None
    aircraft = Counter(r["aircraft_type"] for r in flights if r.get("aircraft_type"))

    return {
        "year": year, "ready": bool(taken),
        "trips": len(taken), "flights": len(flights), "trains": len(trains), "cancelled": len(rows) - len(taken),
        "km_flown": int(round(km_flown)) if km_flown is not None else None,
        "km_rail": int(round(sum(rail))) if rail else None,
        "earth_laps": round(km_flown / EARTH_KM, 2) if km_flown is not None else None,
        "moon_pct": round(km_flown / MOON_KM * 100, 1) if km_flown is not None else None,
        "hours_air": round(sum(air_min) / 60, 1) if air_min else None,
        "airports": airports, "countries": countries, "new_countries": new_countries,
        "top_route": top_route, "top_airport": airports[0] if airports else None, "top_airline": top_airline,
        "longest": flight_km(measured[-1]) if measured else None,
        "shortest": flight_km(measured[0]) if len(measured) >= 2 else None,
        "punctuality": _punctuality(taken),
        "earliest": at(by_clock[0]) if by_clock else None,
        "latest": at(by_clock[-1]) if len(by_clock) >= 2 else None,
        "busiest_month": {"month": busiest[0], "name": MONTHS[busiest[0] - 1], "count": busiest[1]} if busiest else None,
        "aircraft": [{"type": t, "count": n} for t, n in aircraft.most_common()],
        "first": _ref(taken[0]) if taken else None,
        "last": _ref(taken[-1]) if len(taken) >= 2 else None,
        "persona": _persona(taken, deps, top_route, countries),
    }
