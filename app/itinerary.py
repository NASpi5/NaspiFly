"""A booking's legs read together: the leg you connect from or to, and the mistakes the legs give away (a
connection saved on the wrong day, a booking reference typed where the flight number goes), each with the fix.

Connections: a leg that leaves from where another lands, soon after (a day on one booking, 6 hours otherwise), is
linked to it, nearest first. Linked legs make chains. A chain that comes back to where it started is a round trip:
its longest stop is where you went (London to Milan and back the same day; out through Frankfurt to Bologna, home
the next morning), and every other stop is a change.
"""
from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from . import refdata
from .providers import rfi
from .util import haversine_km, parse_dt, tz

MIN_CONNECT = timedelta(minutes=30)
MAX_CONNECT = timedelta(hours=24)
SELF_TRANSFER = timedelta(hours=6)  # on separate (or unknown) bookings only a short change counts as a connection
BACK_KM = 100  # landing this close to where you set off, after a visit, is going back, not onward
SAME_PLACE_KM = 15  # another station or airport this close is the same place (Paddington out, Marylebone back)
CITY_KM = 150  # the same city name this close is the same city (not London, Ontario)
HOME_KM = 100  # an airport or station this close to one of your saved places is where you live
VISIT = timedelta(hours=5)  # a stop this long on a short round trip is a visit, not only a change
INF = float("inf")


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


@dataclass(frozen=True)
class _Leg:
    id: int
    trip: dict
    dep: str
    arr: str
    leaves: datetime
    lands: datetime | None
    ref: str
    dep_at: tuple
    arr_at: tuple
    dep_city: str
    arr_city: str
    dep_country: str
    arr_country: str


def _leg(t: dict) -> _Leg | None:
    leaves = parse_dt(t.get("sched_dep"))
    if not leaves:
        return None
    city = lambda side: (t.get(f"{side}_city") or "").strip().lower()
    country = lambda side: (t.get(f"{side}_country") or "").strip().upper()
    return _Leg(t["id"], t, _end(t, "dep"), _end(t, "arr"), leaves, parse_dt(t.get("sched_arr")),
                booking_key(t.get("booking_ref")), (t.get("dep_lat"), t.get("dep_lon")), (t.get("arr_lat"), t.get("arr_lon")),
                city("dep"), city("arr"), country("dep"), country("arr"))


def _km(p: tuple, q: tuple) -> float:
    return haversine_km(p[0], p[1], q[0], q[1])


def _window(a: _Leg, b: _Leg) -> timedelta:
    return MAX_CONNECT if a.ref and a.ref == b.ref else SELF_TRANSFER


def _stop(chain: list[_Leg], i: int) -> timedelta:
    """How long you're on the ground between chain[i-1] and chain[i]."""
    return chain[i].leaves - chain[i - 1].lands


def _back_at(chain: list[_Leg], k: int, e: int) -> bool:
    """chain[e] lands back where chain[k] set off from: the same airport or station, another one in the same city (out
    from Gatwick, back to Luton; out from Paddington, back to Marylebone), or nearby after a visit on the way (a quick
    change between two islands is a connection)."""
    here, there = chain[e], chain[k]
    if here.arr and here.arr == there.dep:
        return True
    d = _km(here.arr_at, there.dep_at)
    if here.arr_city and here.arr_city == there.dep_city and \
            (d < CITY_KM or d == INF and here.arr_country == there.dep_country):
        return True
    if d < SAME_PLACE_KM:
        return True
    far = max((x for g in chain[k:e + 1] if (x := _km(there.dep_at, g.arr_at)) != INF), default=INF)
    return d < min(BACK_KM, 0.5 * far) and max(_stop(chain, i) for i in range(k + 1, e + 1)) >= VISIT


def _stays(chain: list[_Leg]) -> set[int]:
    """The stops of a chain that are stays, not changes, by index (i: between chain[i-1] and chain[i]). A run of legs
    that lands back where an earlier one set off is a round trip: each stop of 5 hours or more on it is a visit (a day
    in Bologna, a night in Munich on the way home), or the longest stop is where you went if none is that long. The
    rest of the chain after it is read the same way."""
    for e in range(1, len(chain)):
        k = next((k for k in range(e) if _back_at(chain, k, e)), None)
        if k is None:
            continue
        origin, stops = chain[k].dep_at, range(k + 1, e + 1)
        visits = {i for i in stops if _stop(chain, i) >= VISIT} or \
            {max(stops, key=lambda i: (_stop(chain, i), _km(origin, chain[i].dep_at)))}
        last = max(visits)
        return visits | {last + i for i in _stays(chain[last:])}
    return set()


class Links:
    """Which leg connects to which, among a list of trips."""

    def __init__(self, trips: list[dict]):
        self.legs = {g.id: g for g in map(_leg, trips) if g}
        leaving: dict[str, list[_Leg]] = {}
        for g in self.legs.values():
            if g.dep:
                leaving.setdefault(g.dep, []).append(g)
        for bucket in leaving.values():
            bucket.sort(key=lambda g: g.leaves)
        starts = {k: [g.leaves for g in v] for k, v in leaving.items()}
        found = []
        for a in self.legs.values():
            if not a.lands or not a.arr or a.arr not in leaving:
                continue
            bucket = leaving[a.arr]
            i = bisect.bisect_right(starts[a.arr], a.lands)
            while i < len(bucket) and bucket[i].leaves - a.lands <= MAX_CONNECT:
                b = bucket[i]
                if b.id != a.id and b.leaves - a.lands <= _window(a, b):
                    found.append((b.leaves - a.lands, a.id, b.id))
                i += 1
        self.next: dict[int, int] = {}
        self.prev: dict[int, int] = {}
        for _, a, b in sorted(found):  # the nearest first, one each way
            if a not in self.next and b not in self.prev:
                self.next[a], self.prev[b] = b, a
        for first in [g for g in self.legs if g not in self.prev and g in self.next]:
            chain = self.chain(first)
            for i in _stays(chain):
                del self.next[chain[i - 1].id], self.prev[chain[i].id]

    def chain(self, first: int) -> list[_Leg]:
        out = [self.legs[first]]
        while out[-1].id in self.next:
            out.append(self.legs[self.next[out[-1].id]])
        return out

    def back_to_start(self, last: int) -> list[_Leg]:
        out = [self.legs[last]]
        while out[0].id in self.prev:
            out.insert(0, self.legs[self.prev[out[0].id]])
        return out

    def connections(self, trip: dict) -> dict:
        def brief(a: _Leg, b: _Leg, other: _Leg) -> dict:
            return _brief(other.trip, (b.leaves - a.lands).total_seconds() / 60, _separate(a.trip, b.trip))
        me = self.legs.get(trip["id"])
        before = self.legs[self.prev[me.id]] if me and me.id in self.prev else None
        after = self.legs[self.next[me.id]] if me and me.id in self.next else None
        return {"before": brief(before, me, before) if before else None,
                "after": brief(me, after, after) if after else None}

    def would_connect(self, x: _Leg, y: _Leg, leaves: datetime, places: list[dict] = ()) -> bool:
        """y, saved before x lands where y leaves, moved to `leaves`: would it be x's connection? Not when the stop
        would be a stay on the way round. Not when the whole would come back where it began, through where you live
        (or with no saved places to tell): that's the way out and the way back. Otherwise yes when y is saved just a
        day off (an overnight flight, a date typed wrong) away from home, or when the route carries on onward; not
        when it doubles back (an open jaw: out to Milan, home from Rome), or there's no telling."""
        before, after = self.back_to_start(x.id), self.chain(y.id)
        if {g.id for g in before} & {g.id for g in after}:
            return False
        moved = before + [replace(y, leaves=leaves, lands=y.lands + (leaves - y.leaves) if y.lands else None)] + after[1:]
        if len(before) in _stays(moved):
            return False
        hub = y.dep_at if y.dep_at[0] is not None else x.arr_at
        home = any(_km(hub, (p.get("lat"), p.get("lon"))) < HOME_KM for p in places)
        if _back_at(moved, 0, len(moved) - 1) and (home or not places):
            return False
        zone = tz(y.trip.get("dep_tz"))
        if not home and (leaves.astimezone(zone).date() - y.leaves.astimezone(zone).date()).days <= 1:
            return True
        start, end = before[0].dep_at, after[-1].arr_at
        apart, out, on = _km(start, end), _km(hub, start), _km(hub, end)
        return INF not in (apart, out, on) and apart >= min(out, on)


def connections(trip: dict, trips: list[dict]) -> dict:
    """The leg you arrive on just before this one, and the one you leave on just after it, among your trips (see
    Links). Only the last leg's arrival is where you're going."""
    return Links(trips).connections(trip)


def connected_from(trips: list[dict]) -> dict[int, int]:
    """For every leg that has one, the id of the leg it connects from."""
    return dict(Links(trips).prev)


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


def _separate(a: dict, b: dict) -> bool | None:
    """True when the two legs are on different bookings (bags and check-in again), None when a reference is missing."""
    ra, rb = booking_key(a.get("booking_ref")), booking_key(b.get("booking_ref"))
    return ra != rb if ra and rb else None


def _connection_day(leaves: datetime, lands: datetime, zone: str | None):
    """The day a leg would be on if it were the connection: same clock time, 30 min to 24 h after landing."""
    clock = leaves.astimezone(tz(zone)).time()
    base = lands.astimezone(tz(zone)).date()
    for add in (0, 1):
        when = datetime.combine(base + timedelta(days=add), clock, tzinfo=tz(zone))
        if MIN_CONNECT <= when - lands <= MAX_CONNECT:
            return when.date()
    return None


def issues(legs: list[dict], places: list[dict] = ()) -> list[dict]:
    """What the legs of one booking give away: a booking reference saved as a flight, a connection on the wrong day.
    places: your saved places, to tell your home airport from a hub."""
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
    links = Links(legs)
    for y in legs:
        yl = links.legs.get(y["id"])
        if not yl or yl.id in links.prev:
            continue  # it already follows a leg of this booking in time
        y_dep, zone = yl.leaves, y.get("dep_tz")
        for x in legs:
            xl = links.legs.get(x["id"])
            if not xl or xl.id == yl.id or not xl.lands or not xl.arr or xl.arr != yl.dep:
                continue
            x_arr = xl.lands
            if y_dep >= x_arr:
                continue  # leaves after x gets there: a connection, or a later part of the trip
            day = _connection_day(y_dep, x_arr, zone)
            if not day:
                continue
            new = datetime.combine(day, y_dep.astimezone(tz(zone)).time(), tzinfo=tz(zone))
            if not links.would_connect(xl, yl, new, places):
                continue  # y is on the way out and x on the way back, not a connection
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
