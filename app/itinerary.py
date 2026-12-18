"""A booking's legs read together: the leg you connect from or to, and the mistakes the legs give away (a
connection saved on the wrong day, a booking reference typed where the flight number goes), each with the fix.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from . import refdata
from .providers import rfi
from .util import haversine_km, parse_dt, tz

MIN_CONNECT = timedelta(minutes=30)
MAX_CONNECT = timedelta(hours=24)
SELF_TRANSFER = timedelta(hours=6)  # on separate (or unknown) bookings only a short change counts as a connection
BACK_KM = 100  # landing this close to where you set off is going back, not onward


def booking_key(ref: str | None) -> str:
    return "".join((ref or "").split()).upper()


def legs_of(trip: dict, trips: list[dict]) -> list[dict]:
    """Every trip on the same booking, this one included."""
    ref = booking_key(trip.get("booking_ref"))
    if not ref:
        return [trip]
    return [t for t in trips if booking_key(t.get("booking_ref")) == ref]


def _end(t: dict, side: str) -> str:
    code = (t.get(f"{side}_code") or "").upper()
    if t.get("kind") == "flight" and code:
        return code
    if t.get("kind") == "it_rail":  # 'Milano C.le' on one ticket is 'Milano Centrale' on the next
        return rfi.norm(t.get(f"{side}_name")).lower()
    return re.sub(r"[^a-z0-9]+", " ", (t.get(f"{side}_name") or "").lower()).strip()


def _km(t: dict, side: str, o: dict, oside: str) -> float:
    return haversine_km(t.get(f"{side}_lat"), t.get(f"{side}_lon"), o.get(f"{oside}_lat"), o.get(f"{oside}_lon"))


def goes_back(a: dict, b: dict) -> bool:
    """b takes you back where a set off from: the return of a there-and-back (London to Milan and back to London,
    even Gatwick out and Luton back), not a leg onward."""
    if _end(b, "arr") == _end(a, "dep"):
        return True
    return _km(b, "arr", a, "dep") < min(BACK_KM, 0.5 * _km(a, "arr", a, "dep"))


def _label(t: dict) -> str:
    return t.get("code") or f"{t.get('dep_code') or t.get('dep_name')} to {t.get('arr_code') or t.get('arr_name')}"


def _day(dt: datetime, zone: str | None) -> str:
    return dt.astimezone(tz(zone)).strftime("%a %-d %b")


def _hhmm(dt: datetime, zone: str | None) -> str:
    return dt.astimezone(tz(zone)).strftime("%H:%M")


def _brief(t: dict, minutes: float, self_transfer: bool | None) -> dict:
    keep = ("id", "kind", "code", "dep_code", "dep_name", "arr_code", "arr_name", "arr_city", "sched_dep", "sched_arr",
            "dep_tz", "arr_tz")
    return {**{k: t.get(k) for k in keep}, "minutes": round(minutes), "self_transfer": self_transfer}


def _same_booking(a: dict, b: dict) -> bool:
    ref = booking_key(a.get("booking_ref"))
    return bool(ref) and ref == booking_key(b.get("booking_ref"))


def _separate(a: dict, b: dict) -> bool | None:
    """True when the two legs are on different bookings (bags and check-in again), None when a reference is missing."""
    ra, rb = booking_key(a.get("booking_ref")), booking_key(b.get("booking_ref"))
    return ra != rb if ra and rb else None


def _gap(a: dict, b: dict) -> timedelta | None:
    """How long you wait between landing on a and leaving on b, if b is your connection from a: b leaves from where
    a arrives, within a day on the same booking or 6 hours otherwise. Going back where a came from is the return of a
    there-and-back trip, not a connection."""
    a_arr, b_dep = parse_dt(a.get("sched_arr")), parse_dt(b.get("sched_dep"))
    here = _end(a, "arr")
    if not a_arr or not b_dep or not here or here != _end(b, "dep") or goes_back(a, b):
        return None
    gap = b_dep - a_arr
    return gap if timedelta(0) < gap <= (MAX_CONNECT if _same_booking(a, b) else SELF_TRANSFER) else None


def connections(trip: dict, trips: list[dict]) -> dict:
    """The leg you arrive on just before this one, and the one you leave on just after it, among your trips: the
    same airport or station, soon after (see _gap). Only the last leg's arrival is where you're going."""
    before = after = None
    bgap = agap = None
    for o in trips:
        if o["id"] == trip["id"]:
            continue
        g = _gap(o, trip)
        if g is not None and (bgap is None or g < bgap):
            before, bgap = o, g
        g = _gap(trip, o)
        if g is not None and (agap is None or g < agap):
            after, agap = o, g
    return {
        "before": _brief(before, bgap.total_seconds() / 60, _separate(before, trip)) if before else None,
        "after": _brief(after, agap.total_seconds() / 60, _separate(trip, after)) if after else None,
    }


def followers(trip: dict, trips: list[dict]) -> list[dict]:
    """Every leg that could connect from this one: leaving from where it lands, soon after (see _gap)."""
    return [o for o in trips if o["id"] != trip["id"] and _gap(trip, o) is not None]


def _connection_day(leaves: datetime, lands: datetime, zone: str | None):
    """The day a leg would be on if it were the connection: same clock time, 30 min to 24 h after landing."""
    clock = leaves.astimezone(tz(zone)).time()
    base = lands.astimezone(tz(zone)).date()
    for add in (0, 1):
        when = datetime.combine(base + timedelta(days=add), clock, tzinfo=tz(zone))
        if MIN_CONNECT <= when - lands <= MAX_CONNECT:
            return when.date()
    return None


def issues(legs: list[dict]) -> list[dict]:
    if len(legs) < 2:
        return []
    out = []
    flights = sorted((t for t in legs if t["kind"] == "flight"), key=lambda t: t["sched_dep"])
    numbered = [t for t in flights if refdata.flight_key(t.get("code") or "")]
    for t in flights:
        if refdata.flight_key(t.get("code") or "") or not numbered:
            continue
        code = t.get("code") or "This entry"
        names = ", ".join(dict.fromkeys(n["code"] for n in numbered))
        out.append({"kind": "not_a_flight", "trip_id": t["id"],
                    "text": f"“{code}” ({_day(parse_dt(t['sched_dep']), t.get('dep_tz'))}) isn't a flight number. It looks "
                            f"like the booking reference typed as a flight, and this booking's flights are already here: {names}.",
                    "action": {"label": f"Delete the {code} entry", "method": "DELETE", "trip_id": t["id"]}})
    for y in legs:
        y_dep, zone = parse_dt(y["sched_dep"]), y.get("dep_tz")
        if connections(y, legs)["before"]:
            continue  # it already follows a leg of this booking in time
        for x in legs:
            if x["id"] == y["id"] or not x.get("sched_arr") or _end(x, "arr") != _end(y, "dep") or goes_back(x, y):
                continue  # not from where x lands, or the way back home after x: the return, not a connection
            x_arr = parse_dt(x["sched_arr"])
            if y_dep >= x_arr:
                continue  # leaves after x gets there: a connection, or a later part of the trip
            day = _connection_day(y_dep, x_arr, zone)
            if not day:
                continue
            new = datetime.combine(day, y_dep.astimezone(tz(zone)).time(), tzinfo=tz(zone))
            where = y.get("dep_name") or y.get("dep_code")
            out.append({"kind": "connection_day", "trip_id": y["id"], "date": day.isoformat(),
                        "text": f"{_label(y)} is saved for {_day(y_dep, zone)}, but {_label(x)} only gets to {where} on "
                                f"{_day(x_arr, zone)} at {_hhmm(x_arr, zone)}. As your connection, {_label(y)} would be on "
                                f"{_day(new, zone)} at {_hhmm(new, zone)}.",
                        "action": {"label": f"Move {_label(y)} to {_day(new, zone)}", "method": "PUT", "trip_id": y["id"],
                                   "body": {"date": day.isoformat()}}})
            break
    return out


def booking_hint(number: str, trips: list[dict]) -> str | None:
    """What to say when a booking reference is typed where the flight number goes."""
    key = booking_key(number)
    if not key:
        return None
    mine = sorted((t for t in trips if booking_key(t.get("booking_ref")) == key and t["kind"] == "flight"
                   and refdata.flight_key(t.get("code") or "")), key=lambda t: t["sched_dep"])
    if mine:
        names = ", ".join(dict.fromkeys(t["code"] for t in mine))
        return (f"{key} is your booking reference, and its flights are already in your trips ({names}). "
                "Add any other flight by its own number, with the booking reference in Booking ref.")
    if re.fullmatch(r"[A-Z0-9]{5,7}", key) and not refdata.flight_key(key):
        return ("That looks like a booking reference. Each flight on it has its own number (like FR8346, on the booking "
                "email): add them one by one with the reference in Booking ref, or paste the booking email.")
    return None
