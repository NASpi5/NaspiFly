"""Live status on travel day and the alerts it triggers (delay, cancellation, gate/platform, landed)."""
from __future__ import annotations

import json
import logging
from datetime import timedelta

from . import db, italy, refdata, tickets
from .providers import aerodatabox, flightaware, ldb
from .providers.http import NotConfigured, ProviderError
from .util import iso, local_span, minutes_between, now_utc, parse_dt, tz

log = logging.getLogger("puntuale.live")


def arrival(trip: dict, lv: dict | None = None):
    """When the trip gets in: the timetable, or the last live status `lv` when that says later."""
    arr = parse_dt(trip.get("sched_arr")) or parse_dt(trip["sched_dep"]) + timedelta(hours=2)
    lv = lv or {}
    known = parse_dt(lv.get("arr_act") or lv.get("arr_est") or lv.get("arr_sched"))
    return max(arr, known) if known else arr


def window(trip: dict, now=None, lv: dict | None = None) -> tuple[bool, int]:
    """(inside live window?, polling cadence in seconds). A trip running late stays inside until it's in."""
    now = now or now_utc()
    dep = parse_dt(trip["sched_dep"])
    arr = arrival(trip, lv)
    if trip["kind"] == "flight":
        inside = dep - timedelta(hours=4) <= now <= arr + timedelta(minutes=90)
        cadence = 600 if now <= dep + timedelta(minutes=30) else 1200
        if not flightaware.configured():
            cadence = max(cadence, 1800)  # AeroDataBox fallback: go easy on the free quota
        return inside, cadence
    if trip["kind"] == "uk_rail":
        return dep - timedelta(minutes=110) <= now <= max(dep + timedelta(minutes=60), arr + timedelta(minutes=15)), 300
    # Italian trains: until it's in (late ones too); once it has arrived a poll reads nothing.
    return dep - timedelta(minutes=90) <= now <= arr + timedelta(hours=3), 300


def get_cached(trip_id: int) -> dict | None:
    r = db.row("SELECT payload, fetched_at FROM live WHERE trip_id=?", (trip_id,))
    if not r:
        return None
    out = json.loads(r["payload"])
    out["fetched_at"] = r["fetched_at"]
    return out


def store(trip_id: int, payload: dict, alert_state: dict | None = None) -> None:
    prev = db.row("SELECT alert_state FROM live WHERE trip_id=?", (trip_id,))
    state = json.dumps(alert_state) if alert_state is not None else (prev["alert_state"] if prev else "{}")
    db.execute("INSERT INTO live(trip_id, payload, fetched_at, alert_state) VALUES(?,?,?,?) "
               "ON CONFLICT(trip_id) DO UPDATE SET payload=excluded.payload, fetched_at=excluded.fetched_at, "
               "alert_state=excluded.alert_state", (trip_id, json.dumps(payload), iso(now_utc()), state))


def alert_state(trip_id: int) -> dict:
    r = db.row("SELECT alert_state FROM live WHERE trip_id=?", (trip_id,))
    return json.loads(r["alert_state"]) if r else {}


async def poll(trip: dict) -> dict:
    if trip["kind"] == "flight":
        return await _poll_flight(trip)
    if trip["kind"] == "uk_rail":
        return await _poll_uk(trip)
    return await _poll_it(trip)


async def _poll_flight(trip: dict) -> dict:
    sched = parse_dt(trip["sched_dep"])
    key = refdata.flight_key(trip.get("code") or "")
    if not key:  # e.g. a booking reference typed where the flight number goes: nothing to look up
        return {"source": None, "status": "Add the flight number to see live status", "found": False}
    if flightaware.configured():
        ident = refdata.flightaware_ident(trip.get("code") or "", trip.get("airline_icao"))
        found = await flightaware.flights(ident, start=sched - timedelta(hours=12), end=sched + timedelta(hours=12))
        best = None
        for f in found:
            n = flightaware.normalize(f)
            sd = parse_dt(n["sched_dep"])
            if not sd or abs((sd - sched).total_seconds()) > 4 * 3600:
                continue
            if trip.get("dep_code") and n["dep_code"] and n["dep_code"] != trip["dep_code"]:
                continue
            best = n
        if not best:
            return {"source": "flightaware", "status": "Not found yet", "found": False}
        if best["source_id"] and (best["act_arr"] or best["cancelled"]):
            db.upsert_observation({**best, "kind": "flight", "key": key})
        out = {
            "source": "flightaware", "found": True, "status": best["status"], "cancelled": best["cancelled"],
            "diverted": best["diverted"],
            "dep_sched": best["sched_dep"], "dep_est": best["est_dep"], "dep_act": best["act_dep"],
            "arr_sched": best["sched_arr"], "arr_est": best["est_arr"], "arr_act": best["act_arr"],
            "dep_delay_now": best["dep_delay_now"], "arr_delay_now": best["arr_delay_now"],
            "gate": best["gate_dep"], "terminal": best["terminal_dep"], "baggage": best["baggage"],
            "fa_id": best["source_id"],
            "registration": best.get("registration"), "aircraft_type": best.get("aircraft_type"),
            "dep_off": best.get("dep_off"), "dep_off_est": best.get("dep_off_est"), "arr_on_est": best.get("arr_on_est"),
            "dep_icao": best.get("dep_icao"), "arr_icao": best.get("arr_icao"),
            "gate_arr": best.get("gate_arr"), "terminal_arr": best.get("terminal_arr"),
        }
        out["inbound"] = await _inbound(trip, best)
        return out
    if aerodatabox.configured():
        local_date = trip["local_date"]
        found = await aerodatabox.flight_status(key, local_date)
        best = next((f for f in found if not trip.get("dep_code") or f["dep"]["iata"] == trip["dep_code"]), None)
        if not best:
            return {"source": "aerodatabox", "status": "Not found yet", "found": False}
        d, a = best["dep"], best["arr"]
        dep_est = d["revised"] or d["predicted"]
        arr_est = a["revised"] or a["predicted"]
        status = best.get("status") or ""
        # Runway times are often missing: once the status says it has gone (or landed), the revised time is when.
        gone = status.lower() in ("departed", "enroute", "approaching", "arrived")
        return {
            "source": "aerodatabox", "found": True, "status": status, "cancelled": status.lower().startswith("cancel"),
            "diverted": status.lower() == "diverted",
            "dep_sched": d["sched"], "dep_est": dep_est,
            "dep_act": (d["runway"] or d["revised"]) if gone else None, "dep_off": d["runway"] if gone else None,
            "arr_sched": a["sched"], "arr_est": arr_est,
            "arr_act": (a["runway"] or a["revised"]) if status.lower() == "arrived" else None,
            "dep_delay_now": minutes_between(parse_dt(dep_est), parse_dt(d["sched"])),
            "arr_delay_now": minutes_between(parse_dt(arr_est), parse_dt(a["sched"])),
            "gate": d["gate"], "terminal": d["terminal"], "baggage": a["baggage"],
        }
    raise NotConfigured("live", "no flight live source configured")


def _slim_inbound(n: dict) -> dict:
    ap = refdata.airport(n.get("dep_code")) or {}
    return {"fa_id": n.get("source_id"), "ident": n.get("ident_iata"), "status": n.get("status"), "from_tz": ap.get("tz"),
            "from_code": n.get("dep_code"), "from_city": n.get("dep_city") or ap.get("city"),
            "from_lat": ap.get("lat"), "from_lon": ap.get("lon"), "to_code": n.get("arr_code"),
            "dep_sched": n.get("sched_dep"), "dep_est": n.get("est_dep"), "dep_act": n.get("act_dep"),
            "dep_off": n.get("dep_off"), "arr_sched": n.get("sched_arr"), "arr_est": n.get("est_arr"),
            "arr_act": n.get("act_arr"), "arr_on_est": n.get("arr_on_est"),
            "dep_delay_now": n.get("dep_delay_now"), "arr_delay_now": n.get("arr_delay_now"),
            "cancelled": n.get("cancelled"), "diverted": n.get("diverted"), "registration": n.get("registration")}


async def _inbound(trip: dict, best: dict) -> dict | None:
    """The flight bringing your plane in, until your flight leaves: one extra $0.005 look per poll, and none once
    the plane is on the ground here (what it last said is kept)."""
    fid = best.get("inbound_fa_id")
    if not fid or best.get("act_dep") or best.get("cancelled"):
        return (get_cached(trip["id"]) or {}).get("inbound") if fid else None
    last = (get_cached(trip["id"]) or {}).get("inbound") or {}
    if last.get("fa_id") == fid and (last.get("arr_act") or last.get("cancelled")):
        return last  # here, or never coming: nothing new to pay for (a new link has a new id and is looked up)
    if parse_dt(best.get("sched_dep")) and parse_dt(best["sched_dep"]) - now_utc() > timedelta(hours=6):
        return last or None
    try:
        n = await flightaware.flight_by_id(fid)
    except ProviderError as exc:
        log.info("inbound flight for trip %s: %s", trip["id"], exc.message)
        return last or None
    return _slim_inbound(n) if n else (last or None)


async def _poll_uk(trip: dict) -> dict:
    dep = parse_dt(trip["sched_dep"])
    std = dep.astimezone(tz("Europe/London")).strftime("%H:%M")
    offset = int((dep - now_utc()).total_seconds() // 60) - 10
    data = await ldb.board(trip["dep_code"], trip["arr_code"], offset=offset, window=40)
    svc = ldb.find_service(data, std, trip["arr_code"])
    if not svc:
        last = get_cached(trip["id"]) or {}
        if last.get("found"):  # off the board once it has left: what the board last showed stays
            return {k: v for k, v in last.items() if k != "error"}
        return {"source": "ldb", "found": False,
                "status": "Not on the departure board" + (" yet" if now_utc() < dep else "")}
    day = dep.astimezone(tz("Europe/London")).date().isoformat()

    def to_iso(hhmm):  # a board time; "On time", "Delayed" and nothing at all are not times
        try:
            return iso(local_span(day, std, hhmm, "Europe/London", "Europe/London")[1])
        except ValueError:
            return None

    return {
        "source": "ldb", "found": True, "status": svc["status"], "cancelled": svc["cancelled"],
        "dep_sched": trip["sched_dep"], "dep_est": to_iso(svc["etd"]) or (trip["sched_dep"] if svc["dep_delay_now"] == 0 else None),
        "arr_sched": trip.get("sched_arr") or to_iso(svc["arr_st"]), "arr_est": to_iso(svc["arr_et"]),
        "dep_delay_now": svc["dep_delay_now"], "arr_delay_now": svc["arr_delay_now"],
        "platform": svc["platform"], "reason": svc["reason"], "operator": svc["operator"],
        "unknown_delay": svc["unknown_delay"],
    }


async def _poll_it(trip: dict) -> dict:
    return await italy.live_status(trip, get_cached(trip["id"]))


def diff_alerts(trip: dict, live: dict, state: dict, settings: dict,
                connection: dict | None = None) -> tuple[list[dict], dict]:
    """Compare the new live status with what we last told you; return alerts to send and the new state.
    connection: the leg you change to after this one (itinerary.connections), so landing says that, not the way
    into town."""
    alerts: list[dict] = []
    if not live.get("found"):
        return alerts, state
    new = dict(state)
    name = trip.get("code") or f"{trip.get('dep_name')} → {trip.get('arr_name')}"
    flight = trip["kind"] == "flight"
    threshold = float(settings.get("delay_alert_min", 15) if flight else settings.get("train_delay_alert_min", 5))
    step = 10.0 if flight else 5.0
    if live.get("cancelled") and not state.get("cancelled"):
        alerts.append({"title": f"❌ {name} is cancelled", "message": live.get("reason") or "Check with the operator.",
                       "priority": 5, "tags": ["rotating_light"]})
        new["cancelled"] = True
    if live.get("cancelled"):
        return alerts, new
    departed = bool(live.get("dep_act"))
    if not departed:
        d = live.get("dep_delay_now")
        told = state.get("bucket", 0)
        bucket = int((d - threshold) // step) + 1 if d is not None and d >= threshold else 0
        on_time = d is not None and d < 5
        if bucket > told:
            alerts.append({"title": f"⏱ {name} delayed {int(round(d))} min",
                           "message": f"Now expected {_hhmm(live.get('dep_est'), trip.get('dep_tz'))}."
                                      + (f" Reason: {live['reason']}" if live.get("reason") else ""),
                           "priority": 4, "tags": ["hourglass"]})
        elif on_time and not bucket and told:
            alerts.append({"title": f"✅ {name} is back on time", "message": "", "priority": 3, "tags": ["white_check_mark"]})
        # A delay that is unknown, or under the alert threshold without being on time, leaves what you were told standing.
        new["bucket"] = bucket if bucket or on_time else told
        if live.get("unknown_delay") and not state.get("unknown_delay"):
            alerts.append({"title": f"⏱ {name} is delayed", "message": "No new time yet.", "priority": 4,
                           "tags": ["hourglass"]})
            new["unknown_delay"] = True
    spot = live.get("gate") if flight else live.get("platform")
    if spot and spot != state.get("spot"):
        word = "Gate" if flight else "Platform"
        changed = " (changed)" if state.get("spot") else ""
        alerts.append({"title": f"{word} {spot}{changed} · {name}",
                       "message": f"Departs {_hhmm(live.get('dep_est') or live.get('dep_sched'), trip.get('dep_tz'))}"
                                  + (f", terminal {live['terminal']}" if flight and live.get("terminal") else ""),
                       "priority": 4, "tags": ["round_pushpin"]})
        new["spot"] = spot
    if live.get("arr_act") and not state.get("arrived"):
        d = live.get("arr_delay_now")
        when = "on time" if d is not None and abs(d) < 5 else (f"{int(round(d))} min late" if d and d > 0 else
                                                               (f"{int(round(-d))} min early" if d else ""))
        if connection:
            nxt = connection.get("code") or "your connection"
            to = connection.get("arr_city") or connection.get("arr_name") or connection.get("arr_code")
            msg = f"Next: {nxt}{f' to {to}' if to else ''}, leaving {_leaving(connection, live.get('arr_act'))}."
            if connection.get("self_transfer") is True:  # separate bookings, so nothing is carried through
                if flight and connection.get("kind", "flight") == "flight":  # the bags come off here and go in again
                    msg += " It's a separate booking: collect your bags and check in again." + \
                           (f" Baggage belt {live['baggage']}." if live.get("baggage") else "")
                else:
                    msg += " It's a separate ticket."
            alerts.append({"title": f"🛬 {name} has arrived{(' ' + when) if when else ''}", "message": msg,
                           "priority": 3, "tags": ["airplane" if flight else "train"]})
        else:
            alerts.append({"title": f"🛬 {name} has arrived{(' ' + when) if when else ''}",
                           "message": "Tap for ways home / to the centre." + (f" Baggage belt {live['baggage']}." if live.get("baggage") else ""),
                           "priority": 3, "tags": ["house"]})
        if flight and not connection:
            tix = tickets.for_trip(trip)
            if tix and tix["source"] == "known":
                alerts[-1]["actions"] = [{"action": "view", "label": l["name"][:40], "url": l["url"]}
                                         for l in tix["links"][:2]]
        new["arrived"] = True
    return alerts, new


def _leaving(connection: dict, landed_iso) -> str:
    """'19:25', or 'tomorrow at 08:25' for a connection on the next day where you land."""
    leaves, landed, zone = parse_dt(connection.get("sched_dep")), parse_dt(landed_iso), connection.get("dep_tz")
    at = _hhmm(connection.get("sched_dep"), zone)
    if not leaves or not landed:
        return at
    days = (leaves.astimezone(tz(zone)).date() - landed.astimezone(tz(zone)).date()).days
    if days == 1:
        return f"tomorrow at {at}"
    return f"{leaves.astimezone(tz(zone)).strftime('%a %-d %b')} at {at}" if days > 1 else at


def _hhmm(dt_iso, zone) -> str:
    dt = parse_dt(dt_iso)
    return dt.astimezone(tz(zone)).strftime("%H:%M") if dt else "?"
