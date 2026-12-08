"""Italian trains.

Timetables (a train by its number, its stops and times) come from Transitous. Live running comes from RFI's
station boards, the screens in every station: before you leave we watch your departure board, then the
arrival board of the next stop the train is due at, so the delay is the one the stations show. Italian
railways publish no delay history, so the app also notes how late each tracked train reaches your station
every day: a train stays on the arrival board, with its delay, until it pulls in.
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, time as dtime, timedelta

from . import db
from .providers import rfi, transitous
from .providers.http import NotConfigured, ProviderError
from .util import iso, minutes_between, now_utc, parse_dt, tz

log = logging.getLogger("puntuale.italy")
ROME = "Europe/Rome"
ITALY = (41.9, 12.5)
RAIL = set(transitous.RAIL_MODES.split(","))
TRACK_EVERY_S = 300
_BOILERPLATE = re.compile(r"^(IN )?RITARDO\W*(DELAYED)?$|^SOPPRESSO\W*(CANCELLED)?$", re.I)


def digits(s) -> str:
    return re.sub(r"\D", "", str(s or ""))


def pretty(name) -> str:
    """'BARI CENTRALE' -> 'Bari Centrale': timetables shout."""
    s = (name or "").strip()
    return s.title() if s.isupper() else s


def _stop_key(stop_id) -> str:
    return str(stop_id or "").split(":", 1)[0]


# ---------------------------------------------------------------- stations and timetables

async def search_stations(q: str) -> list[dict]:
    hits = await transitous.geocode(q, near=ITALY, place_type="STOP", limit=10)
    out, seen = [], set()
    for h in hits:
        hid = str(h.get("id") or "")
        if h.get("country") not in (None, "", "IT") and not hid.startswith("it-"):
            continue
        if h.get("modes") and not RAIL & set(h["modes"]):
            continue  # bus and metro stops
        key = rfi.norm(h.get("name"))
        if not key or key in seen:
            continue
        seen.add(key)
        out.append({"name": pretty(h.get("name")), "id": hid, "lat": h.get("lat"), "lon": h.get("lon"),
                    "area": h.get("area") or ""})
    return out[:6]


async def find_train(number: str, day: str, stop_id: str) -> dict | None:
    """Train `number` calling at `stop_id` on `day` (local date), with its whole run stop by stop."""
    want = digits(number)
    start = datetime.combine(date.fromisoformat(day), dtime(0, 0), tzinfo=tz(ROME))
    events = await transitous.stoptimes(stop_id, start, 86400)
    hit = next((e for e in events if want and (digits(e.get("tripShortName")) == want or
                                               digits((e.get("displayName") or "").rsplit(" ", 1)[-1]) == want)), None)
    if not hit:
        return None
    data = await transitous.trip(hit["tripId"])
    legs = data.get("legs") or []
    leg = next((lg for lg in legs if lg.get("tripId") == hit["tripId"]), legs[0] if legs else None)
    if not leg:
        return None
    stops = []
    for p in [leg.get("from"), *(leg.get("intermediateStops") or []), leg.get("to")]:
        if p and p.get("name"):
            stops.append({"name": pretty(p["name"]), "code": p.get("stopId"), "lat": p.get("lat"), "lon": p.get("lon"),
                          "arr": iso(parse_dt(p.get("scheduledArrival") or p.get("arrival"))),
                          "dep": iso(parse_dt(p.get("scheduledDeparture") or p.get("departure")))})
    if len(stops) < 2:
        return None
    board = next((i for i, s in enumerate(stops) if _stop_key(s["code"]) == _stop_key(stop_id)), None)
    if board is None:
        here = rfi.norm((hit.get("place") or {}).get("name"))
        board = next((i for i, s in enumerate(stops) if rfi.norm(s["name"]) == here), 0)
    stops, board = one_run(stops, board, hit.get("headsign"))
    name = hit.get("displayName") or want
    return {"number": want, "name": name, "category": name.split(" ")[0] if " " in name else None,
            "operator": pretty(hit.get("agencyName")), "trip_id": hit["tripId"], "day": day,
            "origin_name": stops[0]["name"], "destination": stops[-1]["name"], "stops": stops, "board_index": board}


def one_run(stops: list[dict], board: int, headsign: str | None = None) -> tuple[list[dict], int]:
    """Only the train you board, when the timetable joins two runs into one trip.

    Some feeds glue a train to the one it turns into at the terminus (REG 19826 Taranto-Bari and REG 19827
    Bari-Taranto come as one trip that goes there and back). The train turns round where the stops before
    and after are the same station. Boarding after a turn, the run before it isn't yours. Boarding before
    it, your train ends there only if that's its headsign: some single trains do reverse on the way.
    Returns the stops and the boarding index within them.
    """
    def key(i):
        return rfi.norm(stops[i].get("name"))

    want = rfi.norm(headsign) if headsign else None
    k = 1
    while k < len(stops) - 1:
        if key(k - 1) == key(k + 1):  # turns round at k
            if board >= k:
                stops, board, k = stops[k:], board - k, 0
            elif want and key(k) == want:
                stops = stops[:k + 1]
                break
        k += 1
    end = next((i for i in range(board + 1, len(stops)) if want and key(i) == want), None)
    if end is not None:
        stops = stops[:end + 1]
    if len(stops) >= 2:
        stops = [{**stops[0], "arr": None}, *stops[1:-1], {**stops[-1], "dep": None}]
    return stops, board


def your_stops(stops: list[dict] | None, dep_name: str, arr_name: str, dep_code=None, arr_code=None) -> list[dict]:
    """The part of the run you're on: where you get on to where you get off."""
    stops = stops or []

    def at(code, name, after=-1):
        for i, s in enumerate(stops):
            if i > after and ((code and _stop_key(s.get("code")) == _stop_key(code)) or rfi.norm(s.get("name")) == rfi.norm(name)):
                return i
        return None

    i = at(dep_code, dep_name)
    j = at(arr_code, arr_name, i if i is not None else -1)
    if i is None or j is None:
        return []
    return [{k: s.get(k) for k in ("name", "code", "arr", "dep")} for s in stops[i:j + 1]]


def route(trip: dict) -> list[dict]:
    it = (trip.get("options") or {}).get("it") or {}
    stops = [{"name": s["name"], "arr": parse_dt(s.get("arr")), "dep": parse_dt(s.get("dep"))}
             for s in it.get("stops") or [] if s.get("name")]
    if len(stops) >= 2:
        return stops
    return [{"name": trip.get("dep_name"), "arr": None, "dep": parse_dt(trip["sched_dep"])},
            {"name": trip.get("arr_name"), "arr": parse_dt(trip.get("sched_arr")), "dep": None}]


# ---------------------------------------------------------------- live

async def _row_at(name: str | None, number: str, arrivals: bool) -> dict | None:
    p = await rfi.place(name)
    return rfi.find(await rfi.board(p[0], arrivals), number) if p else None


def _reason(row: dict) -> str | None:
    note = (row.get("note") or "").strip()
    return None if not note or _BOILERPLATE.match(note) else note


def _late(minutes: float | None) -> str:
    m = int(round(minutes or 0))
    return "on time" if m <= 0 else f"{m} min late"


def _shift(dt, minutes) -> str | None:
    return iso(dt + timedelta(minutes=minutes or 0)) if dt else None


def _cancelled(out: dict, row: dict) -> dict:
    return {**out, "found": True, "cancelled": True, "status": "Cancelled", "reason": _reason(row),
            "operator": row.get("operator")}


async def live_status(trip: dict, prev: dict | None = None, now=None) -> dict:
    now = now or now_utc()
    prev = {k: v for k, v in (prev or {}).items() if k not in ("fetched_at", "error")}
    if prev.get("found") and (prev.get("arr_act") or prev.get("cancelled")):
        return prev  # finished: nothing more to read
    number = digits(trip.get("code"))
    stops = route(trip)
    sched_dep = parse_dt(trip["sched_dep"])
    sched_arr = parse_dt(trip.get("sched_arr")) or stops[-1]["arr"]
    known = float(prev.get("arr_delay_now") or 0) if prev.get("found") else 0.0
    out = {"source": "rfi", "found": False, "dep_sched": iso(sched_dep), "arr_sched": iso(sched_arr),
           "platform": prev.get("platform")}
    try:
        if prev.get("dep_act"):
            left = {"dep_act": prev["dep_act"], "dep_delay_now": prev.get("dep_delay_now")}
            seen = bool(prev.get("seen"))
        else:
            row = await _row_at(stops[0]["name"], number, arrivals=False)
            if row and row["cancelled"]:
                return _record_cancel(trip, _cancelled(out, row), now)
            if row:
                delay = float(row["delay"] if row["delay"] is not None else (prev.get("dep_delay_now") or 0))
                unknown = row["delay"] is None and row["delay_unknown"]
                status = "Delayed" if unknown else ("Leaving now" if row["now"] else _late(delay).capitalize())
                changed = bool(prev.get("platform") and row["platform"] and row["platform"] != prev["platform"])
                return {**out, "found": True, "phase": "departure", "status": status, "cancelled": False,
                        "dep_est": _shift(sched_dep, delay), "arr_est": _shift(sched_arr, delay),
                        "dep_delay_now": delay, "arr_delay_now": delay, "unknown_delay": unknown,
                        "platform": row["platform"] or prev.get("platform"),
                        "platform_changed": changed or bool(prev.get("platform_changed")),
                        "reason": _reason(row), "operator": row["operator"]}
            if now < sched_dep + timedelta(minutes=known):
                if not rfi.place_cached(stops[0]["name"]):
                    return await _fallback(trip, out, prev, ProviderError(rfi.PROVIDER, f"no board for {stops[0]['name']}"))
                return {**out, "status": "Not on the departure board yet"}
            # Off the departure board after its time: it has left, if we watched it there or a board down the line shows it.
            left = {"dep_act": iso(min(now, sched_dep + timedelta(minutes=known))),
                    "dep_delay_now": float(prev.get("dep_delay_now") or known)}
            seen = prev.get("phase") == "departure"
        res = await _en_route(trip, out, stops, number, prev, now, known, sched_arr, seen)
        return {**res, **left} if seen or res.get("seen") else res
    except NotConfigured:
        raise
    except ProviderError as exc:
        return await _fallback(trip, out, prev, exc)


async def _en_route(trip, out, stops, number, prev, now, known, sched_arr, seen) -> dict:
    rest = stops[1:]
    lag = timedelta(minutes=known)
    due = [s for s in rest if (s["arr"] or s["dep"]) and (s["arr"] or s["dep"]) + lag >= now - timedelta(minutes=2)]
    targets = [due[0]] if due else []
    if not targets or targets[0] is not rest[-1]:
        targets.append(rest[-1])
    for s in targets:
        row = await _row_at(s["name"], number, arrivals=True)
        if not row:
            continue
        if row["cancelled"]:
            return _record_cancel(trip, _cancelled(out, row), now)
        delay = float(row["delay"] if row["delay"] is not None else known)
        final = s is rest[-1]
        status = ("Arriving now" if row["now"] else f"Arriving {_late(delay)}") if final else \
            f"Running {_late(delay)}, next stop {s['name']}"
        return {**out, "found": True, "seen": True, "phase": "arrival" if final else "running", "status": status,
                "arr_est": _shift(sched_arr, delay), "arr_delay_now": delay,
                "unknown_delay": row["delay"] is None and row["delay_unknown"],
                "arr_platform": row["platform"] if final else prev.get("arr_platform"),
                "reason": _reason(row) or prev.get("reason"), "operator": row["operator"] or prev.get("operator")}
    if sched_arr and prev.get("phase") == "arrival" and now >= sched_arr + lag - timedelta(minutes=3):
        # We watched it on the arrival board and it's off it at about its time: it's in.
        arr_act = min(now, sched_arr + lag)
        record(trip, sched_arr, known, now)
        return {**out, "found": True, "seen": True, "phase": "arrived", "status": f"Arrived {_late(known)}",
                "arr_act": iso(arr_act), "arr_est": iso(arr_act), "arr_delay_now": known,
                "arr_platform": prev.get("arr_platform")}
    if seen:
        return {**out, "found": True, "seen": True, "phase": prev.get("phase") or "running",
                "status": f"On its way, last seen {_late(known)}", "arr_est": prev.get("arr_est") or _shift(sched_arr, known),
                "arr_delay_now": known, "reason": prev.get("reason")}
    return {**out, "status": "Not on the station boards"}


async def _fallback(trip: dict, out: dict, prev: dict, exc: ProviderError) -> dict:
    """No RFI board to read: use Transitous' real-time times if it has them for this run, and keep what the
    boards showed before (whether it has left, which board it was last on)."""
    trip_id = ((trip.get("options") or {}).get("it") or {}).get("trip_id")
    if trip_id and transitous.configured():
        try:
            data = await transitous.trip(trip_id)
        except ProviderError:
            data = {}
        leg = (data.get("legs") or [{}])[0]
        places = [p for p in [leg.get("from"), *(leg.get("intermediateStops") or []), leg.get("to")] if p]
        a = next((p for p in places if rfi.norm(p.get("name")) == rfi.norm(trip.get("dep_name"))), None)
        b = next((p for p in places if rfi.norm(p.get("name")) == rfi.norm(trip.get("arr_name"))), None)
        if leg.get("realTime") and a and b:
            dd = minutes_between(parse_dt(a.get("departure")), parse_dt(a.get("scheduledDeparture"))) or 0.0
            ad = minutes_between(parse_dt(b.get("arrival")), parse_dt(b.get("scheduledArrival"))) or 0.0
            return {**prev, **out, "source": "transitous", "found": True, "cancelled": bool(leg.get("cancelled")),
                    "status": "Cancelled" if leg.get("cancelled") else _late(ad).capitalize(),
                    "dep_est": iso(parse_dt(a.get("departure"))), "arr_est": iso(parse_dt(b.get("arrival"))),
                    "dep_delay_now": dd, "arr_delay_now": ad}
    if prev.get("found"):
        return {**prev, "error": f"RFI: {exc.message}"}
    return {**out, "status": "Live data unavailable", "error": f"RFI: {exc.message}"}


# ---------------------------------------------------------------- history

def record(trip: dict, sched_arr, delay: float | None, now=None, cancelled: bool = False) -> None:
    number = digits(trip.get("code"))
    day = sched_arr.astimezone(tz(ROME)).date().isoformat() if sched_arr else (now or now_utc()).date().isoformat()
    db.upsert_observation({
        "kind": "it_rail", "key": f"IT{number}", "service_date": day, "dep_code": None,
        "arr_code": rfi.norm(trip.get("arr_name")) or None, "sched_dep": None, "act_dep": None,
        "sched_arr": iso(sched_arr), "act_arr": None if cancelled else _shift(sched_arr, delay),
        "dep_delay": None, "arr_delay": None if cancelled else float(delay or 0), "cancelled": cancelled,
        "source": "rfi", "source_id": f"IT{number}-{day}",
    })


def _record_cancel(trip: dict, res: dict, now) -> dict:
    record(trip, parse_dt(trip.get("sched_arr")) or parse_dt(trip["sched_dep"]), None, now, cancelled=True)
    return res


async def track_runs(trips: list[dict], now=None) -> int:
    """Watch the arrival board around each tracked train's arrival time, every day, and note its delay.
    A train that isn't listed by 30 min after its time doesn't run that day: nothing is noted."""
    now = now or now_utc()
    if not rfi.configured():
        return 0
    today = now.astimezone(tz(ROME)).date()
    done, seen = 0, set()
    for trip in trips:
        if trip["kind"] != "it_rail" or not trip.get("sched_arr"):
            continue
        number, station = digits(trip.get("code")), rfi.norm(trip.get("arr_name"))
        if not number or not station or (number, station) in seen:
            continue
        seen.add((number, station))
        clock = parse_dt(trip["sched_arr"]).astimezone(tz(ROME)).time()
        for day in (today, today - timedelta(days=1)):  # yesterday's: due before midnight and running late
            sched = datetime.combine(day, clock, tzinfo=tz(ROME))
            if not sched - timedelta(minutes=20) <= now <= sched + timedelta(hours=4):
                continue
            key = f"it-track-{number}-{station.replace(' ', '_')}-{day.isoformat()}"
            st = db.cache_get(key) or {}
            if st.get("done") or now.timestamp() - st.get("polled", 0) < TRACK_EVERY_S:
                continue
            st["polled"] = now.timestamp()
            try:
                row = await _row_at(trip.get("arr_name"), number, arrivals=True)
            except ProviderError as exc:
                log.info("RFI board for %s: %s", trip.get("arr_name"), exc.message)
                db.cache_put(key, st)
                continue
            if row and row["cancelled"]:
                record({**trip}, sched, None, now, cancelled=True)
                st["done"], done = True, done + 1
            elif row:
                st["seen"] = True
                if row["delay"] is not None:
                    st["delay"] = row["delay"]
            elif st.get("seen") and now >= sched + timedelta(minutes=st.get("delay") or 0) - timedelta(minutes=3):
                record(trip, sched, st.get("delay") or 0, now)
                st["done"], done = True, done + 1
            elif not st.get("seen") and now > sched + timedelta(minutes=30):
                st["done"] = True  # not running today
            db.cache_put(key, st)
    return done
