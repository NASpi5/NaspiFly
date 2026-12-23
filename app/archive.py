"""The archive: every trip you've taken, with what really happened (times, delays, the plane), kept when the trip
itself is deleted. Rows come from finished trips, or are typed in by hand for flights taken before NaspiFly."""
from __future__ import annotations

import json
import logging
from datetime import date, timedelta

from . import db, live, refdata, stats
from .util import haversine_km, iso, local_span, local_to_utc, minutes_between, now_utc, parse_dt, tz

log = logging.getLogger("naspifly.archive")
SETTLE = timedelta(hours=2)  # after it gets in, before it is archived: the last live poll has landed by then
REFRESH_FOR = timedelta(hours=48)  # live data that comes in late (a delay, the plane) still reaches the row
BOARD_FROM = timedelta(minutes=10)  # a departure board read this close to the train leaving says how late it went
COLUMNS = (
    "trip_id", "kind", "code", "airline_icao", "operator",
    "dep_code", "dep_name", "dep_city", "dep_country", "dep_lat", "dep_lon", "dep_tz",
    "arr_code", "arr_name", "arr_city", "arr_country", "arr_lat", "arr_lon", "arr_tz",
    "local_date", "sched_dep", "sched_arr", "act_dep", "act_arr", "dep_delay", "arr_delay", "cancelled", "diverted",
    "distance_km", "minutes", "aircraft_type", "registration", "seat", "booking_ref", "gate", "source", "extra",
)
# Refreshed from the trip: everything but where the row came from.
REFRESHED = tuple(c for c in COLUMNS if c not in ("trip_id", "source"))


# ---------------------------------------------------------------- rows from trips

def _observation(trip: dict) -> dict | None:
    """What the history recorded for this very run, if anything: the newest row for its key and day."""
    try:
        key = stats.trip_key(trip)
    except (KeyError, TypeError, AttributeError):
        return None
    if not key:
        return None
    return db.row("SELECT * FROM observations WHERE kind=? AND key=? AND service_date=? "
                  "AND (dep_code IS NULL OR ? IS NULL OR dep_code=?) ORDER BY fetched_at DESC, id DESC LIMIT 1",
                  (trip["kind"], key, trip["local_date"], trip.get("dep_code"), trip.get("dep_code")))


def _country(kind: str, code: str | None, known: str | None) -> str | None:
    if kind == "uk_rail":
        return "GB"
    if kind == "it_rail":
        return "IT"
    return (refdata.airport(code) or {}).get("country") or known


def _distance(r: dict) -> float | None:
    if None in (r.get("dep_lat"), r.get("dep_lon"), r.get("arr_lat"), r.get("arr_lon")):
        return None
    return round(haversine_km(r["dep_lat"], r["dep_lon"], r["arr_lat"], r["arr_lon"]), 1)


def _minutes(start, end) -> int | None:
    m = minutes_between(end, start)
    return int(round(m)) if m is not None and m > 0 else None


def _number(v) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _board_delays(lv: dict, sched_dep) -> tuple | None:
    """A British train's delays as the departure board last had them. The board never gives actual times, and the
    history only has the run when someone looked at its stats soon after, so without this most trains would be
    archived with no delay at all. Only a reading from around departure counts: one from earlier was a guess."""
    if not lv.get("found") or lv.get("cancelled") or not sched_dep:
        return None
    seen = parse_dt(lv.get("fetched_at"))
    if not seen or seen < sched_dep - BOARD_FROM:
        return None
    dep, arr = _number(lv.get("dep_delay_now")), _number(lv.get("arr_delay_now"))
    return (dep, arr) if dep is not None or arr is not None else None


def snapshot(trip: dict, lv: dict | None) -> dict:
    """An archive row from the trip and the last live status it had."""
    lv = lv or {}
    obs = _observation(trip) or {}
    kind = trip["kind"]
    sched_dep, sched_arr = parse_dt(trip.get("sched_dep")), parse_dt(trip.get("sched_arr"))
    # A delay counts once the movement happened; before that it was only an estimate.
    dep_act, arr_act = parse_dt(lv.get("dep_act")), parse_dt(lv.get("arr_act"))
    dep_delay = arr_delay = None
    if dep_act:
        dep_delay = _number(lv.get("dep_delay_now"))
        if dep_delay is None:
            dep_delay = minutes_between(dep_act, parse_dt(lv.get("dep_sched")) or sched_dep)
    if arr_act:
        arr_delay = _number(lv.get("arr_delay_now"))
        if arr_delay is None:
            arr_delay = minutes_between(arr_act, parse_dt(lv.get("arr_sched")) or sched_arr)
    if dep_delay is None:
        dep_delay = _number(obs.get("dep_delay"))
    if arr_delay is None:
        arr_delay = _number(obs.get("arr_delay"))
    board = None
    if kind == "uk_rail" and dep_delay is None and arr_delay is None:
        board = _board_delays(lv, sched_dep)
        if board:
            dep_delay, arr_delay = board
    dep_act = dep_act or parse_dt(obs.get("act_dep"))
    arr_act = arr_act or parse_dt(obs.get("act_arr"))
    told = lv if lv.get("found") else obs
    inbound = lv.get("inbound") or {}
    extra = {"terminal": lv.get("terminal"), "terminal_arr": lv.get("terminal_arr"), "gate_arr": lv.get("gate_arr"),
             "baggage": lv.get("baggage"), "inbound": inbound.get("ident"), "platform": lv.get("platform"),
             "arr_platform": lv.get("arr_platform"), "delay_from": "board" if board else None}
    row = {
        "trip_id": trip.get("id"), "kind": kind, "code": trip.get("code"), "airline_icao": trip.get("airline_icao"),
        "operator": trip.get("operator") or lv.get("operator"),
        **{f"{side}_{f}": trip.get(f"{side}_{f}") for side in ("dep", "arr") for f in ("code", "name", "city", "lat", "lon", "tz")},
        "dep_country": _country(kind, trip.get("dep_code"), trip.get("dep_country")),
        "arr_country": _country(kind, trip.get("arr_code"), trip.get("arr_country")),
        "local_date": trip["local_date"], "sched_dep": iso(sched_dep), "sched_arr": iso(sched_arr),
        "act_dep": iso(dep_act), "act_arr": iso(arr_act), "dep_delay": dep_delay, "arr_delay": arr_delay,
        "cancelled": 1 if told.get("cancelled") else 0, "diverted": 1 if told.get("diverted") else 0,
        "aircraft_type": lv.get("aircraft_type"), "registration": lv.get("registration"),
        "seat": trip.get("seat"), "booking_ref": trip.get("booking_ref"), "gate": lv.get("gate"),
        "source": "trip", "extra": {k: v for k, v in extra.items() if v not in (None, "")},
    }
    row["distance_km"] = _distance(row)
    row["minutes"] = _minutes(dep_act, arr_act) if dep_act and arr_act else _minutes(sched_dep, sched_arr)
    return row


def _values(row: dict, cols) -> tuple:
    return tuple(json.dumps(row.get(c) or {}) if c == "extra" else row.get(c) for c in cols)


def insert(row: dict) -> int:
    """Store a row (a trip already archived is left as it is). Returns the new id."""
    cols = COLUMNS + ("created_at",)
    row = {**row, "cancelled": 1 if row.get("cancelled") else 0, "diverted": 1 if row.get("diverted") else 0,
           "source": row.get("source") or "trip", "created_at": row.get("created_at") or iso(now_utc())}
    return db.execute(f"INSERT INTO archive({', '.join(cols)}) VALUES({', '.join('?' for _ in cols)}) "
                      "ON CONFLICT(trip_id) DO NOTHING", _values(row, cols))


def _hidden(trip: dict) -> bool:
    """Its archive entry was deleted: it stays out. Options as stored (JSON text) or as read (a dict)."""
    opts = trip.get("options")
    if isinstance(opts, str) or opts is None:
        try:
            opts = json.loads(opts or "{}")
        except json.JSONDecodeError:
            return False
    return isinstance(opts, dict) and bool(opts.get("archive_hidden"))


def archive_finished(now=None) -> int:
    """Archive every trip that got in over SETTLE ago, and refresh the ones archived in the last REFRESH_FOR.
    Returns how many rows were added or refreshed."""
    now = now or now_utc()
    trips = db.rows("SELECT t.*, l.payload AS live_payload, l.fetched_at AS live_fetched_at "
                    "FROM trips t LEFT JOIN live l ON l.trip_id=t.id")
    done = {r["trip_id"]: r for r in db.rows("SELECT id, trip_id, source, created_at FROM archive WHERE trip_id IS NOT NULL")}
    changed = 0
    for trip in trips:
        raw, fetched_at = trip.pop("live_payload", None), trip.pop("live_fetched_at", None)
        had = done.get(trip["id"])
        if had and (had["source"] != "trip" or (parse_dt(had["created_at"]) or now) < now - REFRESH_FOR):
            continue
        if (not had and _hidden(trip)) or not parse_dt(trip.get("sched_dep")):
            continue
        try:
            lv = {**json.loads(raw), "fetched_at": fetched_at} if raw else None
        except (json.JSONDecodeError, TypeError):
            lv = None
        if live.arrival(trip, lv) > now - SETTLE:  # not over yet, or moved to a later day since: left as it is
            continue
        try:
            row = snapshot(trip, lv)
        except Exception:  # noqa: BLE001 - one odd trip must not keep the others out of the archive
            log.exception("trip %s could not be archived", trip["id"])
            continue
        if had:
            db.execute(f"UPDATE archive SET {', '.join(f'{c}=?' for c in REFRESHED)} WHERE id=?",
                       _values(row, REFRESHED) + (had["id"],))
        else:
            insert(row)
        changed += 1
    return changed


def keep_deleted(tid: int, now=None) -> None:
    """A trip deleted once it has got in goes into the archive first. The hourly job waits SETTLE after the
    arrival, so a trip deleted sooner (it shows as past an hour after landing) would otherwise never get there.
    One added when it was already over and deleted again is most likely a slip (the wrong day): not kept."""
    trip = db.get_trip(tid)
    if not trip or _hidden(trip) or not parse_dt(trip.get("sched_dep")):
        return
    lv = live.get_cached(tid)
    arrival, added = live.arrival(trip, lv), parse_dt(trip.get("created_at"))
    if arrival > (now or now_utc()) or (added and added >= arrival):
        return
    try:
        insert(snapshot(trip, lv))  # already archived: that row stays, and loses its link to the trip
    except Exception:  # noqa: BLE001 - the trip is deleted either way
        log.exception("trip %s could not be archived before it was deleted", tid)


def retimed(tid: int) -> None:
    """The trip now means another run (a new day or time): what was archived for the old one no longer stands.
    A cancellation did happen, so it stays, no longer tied to the trip; anything else goes, and the new run is
    archived once it is over."""
    db.execute("UPDATE archive SET trip_id=NULL WHERE trip_id=? AND source='trip' AND cancelled=1", (tid,))
    db.execute("DELETE FROM archive WHERE trip_id=? AND source='trip'", (tid,))


# ---------------------------------------------------------------- rows typed in by hand

def add_manual(body: dict) -> dict:
    """A past flight typed in by hand: date, from, to; the number, times, seat and notes if you have them."""
    day = str(body.get("date") or "").strip()
    try:
        d = date.fromisoformat(day)
    except ValueError:
        raise ValueError("Give the date like 2025-06-14.") from None
    if d.year < 1900:  # a typo for this century; the archive's years start there too
        raise ValueError("Give a date from 1900 on, like 2025-06-14.")
    day = d.isoformat()  # 20250614 reads as a date too; stored the one way the archive sorts by
    da, aa = refdata.airport(body.get("dep")), refdata.airport(body.get("arr"))
    for typed, found in ((body.get("dep"), da), (body.get("arr"), aa)):
        if not found:
            raise ValueError(f"Unknown airport {str(typed or '').strip().upper() or '(none)'}: "
                             "use codes like LCY, LIN, EGLC, or pick one from the list.")
    if da["iata"] == aa["iata"]:
        raise ValueError("From and to are the same airport.")
    if d > now_utc().astimezone(tz(da["tz"])).date():
        raise ValueError("That date is still to come: add it as a trip instead.")
    number = str(body.get("number") or "").strip()
    key = refdata.flight_key(number) if number else None
    if number and not key:
        raise ValueError("That doesn't look like a flight number (e.g. FR8346, BA2490).")
    dep_time, arr_time = (str(body.get(k) or "").strip() or None for k in ("dep_time", "arr_time"))
    try:
        if dep_time:
            sched_dep, sched_arr = local_span(day, dep_time, arr_time, da["tz"], aa["tz"])
        else:
            sched_dep, sched_arr = None, local_to_utc(day, arr_time, aa["tz"]) if arr_time else None
    except (ValueError, OverflowError):
        raise ValueError("Give times like 07:45.") from None
    if sched_dep and sched_dep > now_utc():
        raise ValueError("That flight hasn't left yet: add it as a trip instead.")
    notes = str(body.get("notes") or "").strip()
    row = {
        "trip_id": None, "kind": "flight", "code": key,
        "airline_icao": refdata.airlines().get(refdata.split_flight_number(key)[0]) if key else None,
        **{f"{side}_{f}": a.get(f) if a.get(f) != "" else None
           for side, a in (("dep", da), ("arr", aa)) for f in ("name", "city", "lat", "lon", "tz")},
        "dep_code": da["iata"] or da["icao"], "arr_code": aa["iata"] or aa["icao"],
        "dep_country": da.get("country"), "arr_country": aa.get("country"),
        "local_date": day, "sched_dep": iso(sched_dep), "sched_arr": iso(sched_arr),
        "seat": str(body.get("seat") or "").strip() or None, "source": "manual",
        "extra": {"notes": notes} if notes else {},
    }
    row["distance_km"] = _distance(row)
    row["minutes"] = _minutes(sched_dep, sched_arr) if sched_dep and sched_arr else None
    return get(insert(row))


# ---------------------------------------------------------------- rows out

def _out(r: dict | None) -> dict | None:
    if r is None:
        return None
    try:
        r["extra"] = json.loads(r.get("extra") or "{}")
    except json.JSONDecodeError:
        r["extra"] = {}
    r["cancelled"], r["diverted"] = bool(r["cancelled"]), bool(r["diverted"])
    r["year"] = int(r["local_date"][:4])
    return r


def get(aid: int) -> dict | None:
    return _out(db.row("SELECT * FROM archive WHERE id=?", (aid,)))


def list_rows(year: int | None = None, before: int | None = None) -> list[dict]:
    """Newest first: one year, every year before one, or everything."""
    sql, params = "SELECT * FROM archive", ()
    if year is not None:
        sql, params = sql + " WHERE local_date>=? AND local_date<?", (f"{year:04d}", f"{year + 1:04d}")
    elif before is not None:
        sql, params = sql + " WHERE local_date<?", (f"{before:04d}",)
    sql += " ORDER BY local_date DESC, COALESCE(act_dep, sched_dep) DESC, id DESC"
    return [_out(r) for r in db.rows(sql, params)]


def years() -> list[int]:
    return [int(r["y"]) for r in db.rows("SELECT DISTINCT substr(local_date, 1, 4) AS y FROM archive ORDER BY y DESC")]


def delete(aid: int) -> bool:
    r = db.row("SELECT trip_id FROM archive WHERE id=?", (aid,))
    if not r:
        return False
    if r["trip_id"] is not None:  # or the hourly job would put the trip straight back
        db.merge_options(r["trip_id"], {"archive_hidden": True})
    db.execute("DELETE FROM archive WHERE id=?", (aid,))
    return True


# ---------------------------------------------------------------- the map of where you've been

def label(r: dict, side: str) -> str:
    """LCY, SSD; an Italian station by its name (its code is a long timetable id)."""
    code, name = r.get(f"{side}_code"), r.get(f"{side}_name")
    return code if code and len(code) <= 4 else (name or code or "?")


def route_label(r: dict) -> str:
    return f"{label(r, 'dep')} → {label(r, 'arr')}"


def when(r: dict) -> tuple:
    """Sort key: the day, then the time it left."""
    return r["local_date"], r.get("sched_dep") or r.get("act_dep") or "", r.get("id") or 0


def _place(r: dict, side: str) -> dict:
    return {"code": r.get(f"{side}_code"), "label": label(r, side), "name": r.get(f"{side}_name"),
            "city": r.get(f"{side}_city"), "country": r.get(f"{side}_country"),
            "lat": r.get(f"{side}_lat"), "lon": r.get(f"{side}_lon")}


def countries(rows: list[dict]) -> list[str]:
    """Every country at either end, in the order you first went there."""
    seen: dict[str, None] = {}
    for r in sorted(rows, key=when):
        for side in ("dep", "arr"):
            c = (r.get(f"{side}_country") or "").upper()
            if c:
                seen.setdefault(c, None)
    return list(seen)


def map_data(rows: list[dict], kind: str = "all") -> dict:
    """Routes (grouped by from → to) and the places at their ends. A cancelled trip wasn't taken: it is in no
    route and no distance. A trip with no coordinates can't be drawn but still counts in the totals."""
    rows = [r for r in rows if kind == "all" or r["kind"] == "flight"]
    taken = sorted((r for r in rows if not r["cancelled"]), key=when)
    routes: dict[tuple, dict] = {}
    places: dict[tuple, dict] = {}
    for r in taken:
        mode = "air" if r["kind"] == "flight" else "rail"
        ends = {side: _place(r, side) for side in ("dep", "arr")}
        for side, p in ends.items():
            if p["lat"] is None or p["lon"] is None:
                continue
            k = (mode, p["code"] or p["name"])
            pl = places.setdefault(k, {**{f: p[f] for f in ("code", "label", "name", "city", "country", "lat", "lon")},
                                       "kind": "airport" if mode == "air" else "station", "visits": 0})
            pl["visits"] += 1
        if any(ends[s]["lat"] is None or ends[s]["lon"] is None for s in ends):
            continue
        k = (mode, ends["dep"]["code"] or ends["dep"]["name"], ends["arr"]["code"] or ends["arr"]["name"])
        g = routes.setdefault(k, {
            "dep": {f: ends["dep"][f] for f in ("code", "label", "name", "city", "lat", "lon")},
            "arr": {f: ends["arr"][f] for f in ("code", "label", "name", "city", "lat", "lon")},
            "count": 0, "kinds": [], "last_date": None, "ids": []})
        g["count"] += 1
        if r["kind"] not in g["kinds"]:
            g["kinds"].append(r["kind"])
        g["last_date"] = max(g["last_date"] or "", r["local_date"])
        g["ids"].append(r["id"])
    flights = [r for r in taken if r["kind"] == "flight"]
    airports = {r[f"{s}_code"] for r in flights for s in ("dep", "arr") if r.get(f"{s}_code")}
    totals = {"trips": len(taken), "flights": len(flights), "trains": len(taken) - len(flights),
              "cancelled": len(rows) - len(taken),
              "km": round(sum(r["distance_km"] for r in taken if r.get("distance_km") is not None)),
              "airports": len(airports), "countries": len(countries(taken))}
    newest = sorted(routes.values(), key=lambda g: g["last_date"] or "", reverse=True)
    return {"routes": sorted(newest, key=lambda g: -g["count"]),
            "airports": sorted(places.values(), key=lambda p: -p["visits"]), "totals": totals}
