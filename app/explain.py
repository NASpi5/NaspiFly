"""Why a trip is (or is likely to be) late, in plain words, from what the app already knows.

Airlines rarely publish a reason, so this works it out from the evidence:
- the plane: most delays are knock-on, the aircraft arrives late from its previous flight. FlightAware names that
  flight; when it lands later than your departure minus the time needed to turn the plane round, you leave late;
- the weather at either airport (METAR): fog and low cloud, storms, snow and ice, strong wind;
- what the live source says: FlightAware's estimate, a cancellation or diversion, a rail operator's own reason.
"""
from __future__ import annotations

from datetime import timedelta

from . import refdata
from .providers import metar
from .util import iso, now_utc, parse_dt, tz

# Minutes needed on the ground between arriving at the gate and leaving it again, by aircraft family. Airlines
# plan a few minutes more; these are what a late plane can be turned round in.
TURN_MIN = (
    (("AT4", "AT7", "DH8", "SF3", "SB2", "J41", "E12"), 25),
    (("A31", "A32", "A2", "B73", "B3", "E17", "E19", "E29", "E7", "E9", "CRJ", "BCS", "A22", "CS1", "CS3"), 30),
    (("A33", "A34", "A35", "A38", "B76", "B77", "B78", "B74", "IL9"), 60),
)
DEFAULT_TURN = 35
TAXI_MAX_MIN = 30  # from the gate to the air, de-icing or a queue for the runway included
SOURCES = {"flightaware": "FlightAware", "aerodatabox": "AeroDataBox", "ldb": "The departure board",
           "rfi": "The station board"}


def turn_minutes(aircraft_type: str | None) -> int:
    t = (aircraft_type or "").upper()
    for prefixes, minutes in TURN_MIN:
        if t.startswith(prefixes):
            return minutes
    return DEFAULT_TURN


def _hhmm(dt, zone) -> str:
    return dt.astimezone(tz(zone)).strftime("%H:%M") if dt else "?"


def _mins(td: timedelta) -> int:
    return int(round(td.total_seconds() / 60))


def _city(code: str | None, fallback: str | None = None) -> str:
    ap = refdata.airport(code) or {}
    return fallback or ap.get("city") or code or "?"


def took_off(lv: dict, now=None) -> bool:
    """Off the ground. FlightAware's dep_act is the gate time (pushback), so a plane queueing for the runway or being
    de-iced isn't flying yet: its actual_off (dep_off) says when it is. Other sources' dep_act is all they know.
    FlightAware may never get a take-off time (no radar at that airport): half an hour after the gate it has gone."""
    if lv.get("dep_off") or lv.get("arr_act"):
        return True
    gate = parse_dt(lv.get("dep_act"))
    if not gate:
        return False
    return lv.get("source") != "flightaware" or (now or now_utc()) - gate >= timedelta(minutes=TAXI_MAX_MIN)


def inbound_coming(trip: dict, inb: dict | None) -> bool:
    """The flight linked as bringing your plane really is: not cancelled, not diverted, bound for your airport (a
    link to a flight elsewhere is an aircraft swap, or a wrong link)."""
    if not inb or inb.get("cancelled") or inb.get("diverted"):
        return False
    return not (inb.get("to_code") and trip.get("dep_code") and inb["to_code"] != trip["dep_code"])


def inbound_effect(trip: dict, lv: dict, now=None) -> dict | None:
    """What the incoming plane means for your departure: when it can leave again, and how late that is."""
    inb = (lv or {}).get("inbound") or {}
    sched = parse_dt(lv.get("dep_sched") or trip["sched_dep"])
    if not inbound_coming(trip, inb) or not sched or lv.get("dep_act"):
        return None
    now = now or now_utc()
    turn = turn_minutes(lv.get("aircraft_type"))
    landed = parse_dt(inb.get("arr_act"))
    at_gate = landed or parse_dt(inb.get("arr_est") or inb.get("arr_sched"))
    if not at_gate:
        return None
    ready = at_gate + timedelta(minutes=turn)
    late = max(0, _mins(ready - sched))
    if landed and ready < now:  # it has been here long enough: the plane is no longer the problem
        late = 0
    return {"turn_min": turn, "at_gate": iso(at_gate), "ready": iso(ready), "knock_on_min": late,
            "landed": bool(landed), "inbound_late_min": inb.get("arr_delay_now"),
            "expected_dep": iso(max(sched, ready) if late else sched)}


def explain(trip: dict, lv: dict | None, weather: dict | None = None, now=None) -> dict:
    """{"headline", "expected_dep", "expected_delay", "reasons": [{"kind", "tone", "text"}]}."""
    lv = lv or {}
    now = now or now_utc()
    weather = weather or {}
    zone_d, zone_a = trip.get("dep_tz") or "UTC", trip.get("arr_tz") or trip.get("dep_tz") or "UTC"
    reasons: list[dict] = []
    flight = trip["kind"] == "flight"
    left = bool(lv.get("dep_act"))
    airborne = flight and took_off(lv, now)
    sched = parse_dt(lv.get("dep_sched") or trip["sched_dep"])
    expected = parse_dt(lv.get("dep_act") or lv.get("dep_est")) or sched
    if lv.get("cancelled"):
        reasons.append({"kind": "cancelled", "tone": "bad",
                        "text": "Cancelled. " + (lv.get("reason") or "No reason given: check with the "
                                                 + ("airline" if flight else "operator") + ".")})
        return {"headline": "Cancelled", "expected_dep": None, "expected_delay": None, "reasons": reasons}
    if lv.get("diverted"):
        reasons.append({"kind": "diverted", "tone": "bad", "text": "Diverted to another airport."})

    eff = inbound_effect(trip, lv, now) if flight else None
    inb = lv.get("inbound") or {}
    if eff:
        frm = _city(inb.get("from_code"), inb.get("from_city"))
        # the aircraft the incoming flight names (the one the map shows): after a swap, not the one first put on yours
        reg = inb.get("registration")
        plane = reg if reg and reg != lv.get("registration") else \
            " ".join(x for x in (lv.get("aircraft_type"), lv.get("registration")) if x)
        what = f"Your plane{f' ({plane})' if plane else ''} comes from {frm} as {inb.get('ident') or 'its previous flight'}"
        if eff["landed"]:
            text = f"{what}: it landed at {_hhmm(parse_dt(eff['at_gate']), zone_d)}."
            tone = "ok" if not eff["knock_on_min"] else "warn"
        else:
            dl = inb.get("arr_delay_now")
            went = parse_dt(inb.get("dep_act"))
            late_txt = f", {int(round(dl))} min late" if dl and dl >= 5 else (", on time" if dl is not None and dl < 5 else "")
            text = (f"{what}. It {'left' if went else 'leaves'} {frm} "
                    f"{_hhmm(went or parse_dt(inb.get('dep_est') or inb.get('dep_sched')), inb.get('from_tz') or zone_d)}"
                    f" and reaches the gate here about {_hhmm(parse_dt(eff['at_gate']), zone_d)}{late_txt}.")
            tone = "warn" if eff["knock_on_min"] else "ok"
        if eff["knock_on_min"]:
            text += (f" Turning it round takes about {eff['turn_min']} min, so expect to leave about "
                     f"{_hhmm(parse_dt(eff['ready']), zone_d)}, {eff['knock_on_min']} min late.")
        elif not eff["landed"]:
            text += f" That leaves enough time ({eff['turn_min']} min) to turn it round."
        reasons.append({"kind": "inbound", "tone": tone, "text": text})
        ready = parse_dt(eff["expected_dep"])
        if ready and ready > expected:
            expected = ready
    elif flight and inb and not left and (inb.get("cancelled") or inb.get("diverted")):
        frm = _city(inb.get("from_code"), inb.get("from_city"))
        what = "cancelled" if inb.get("cancelled") else "diverted to another airport"
        reasons.append({"kind": "aircraft", "tone": "warn",
                        "text": f"The flight that was to bring your plane here ({inb.get('ident') or 'its previous flight'}"
                                f" from {frm}) was {what}, so the airline needs another aircraft. That can mean a delay."})

    if flight:
        for side, code, zone in (("dep", lv.get("dep_icao") or (refdata.airport(trip.get("dep_code")) or {}).get("icao"), zone_d),
                                 ("arr", lv.get("arr_icao") or (refdata.airport(trip.get("arr_code")) or {}).get("icao"), zone_a)):
            w = weather.get((code or "").upper())
            if not w or (side == "dep" and airborne):  # once it is in the air, the weather there is behind you
                continue
            bad = metar.concerns(w)
            if bad:
                name = _city(trip.get(f"{side}_code"), trip.get(f"{side}_city"))
                reasons.append({"kind": "weather", "tone": "warn",
                                "text": f"Weather at {name}: {'; '.join(bad)}. This often slows "
                                        + ("departures." if side == "dep" else "arrivals (holding, or a slower approach).")})

    d_now = lv.get("dep_delay_now")
    if lv.get("reason"):
        reasons.append({"kind": "operator", "tone": "warn", "text": f"Reason given: {lv['reason']}"})
    elif not left and d_now is not None and d_now >= 10 and not (eff and eff["knock_on_min"]) \
            and not any(r["kind"] in ("weather", "aircraft") for r in reasons):
        src = SOURCES.get(lv.get("source"), "The live source")
        reasons.append({"kind": "status", "tone": "warn",
                        "text": f"{src} expects it to leave {int(round(d_now))} min late. "
                                + ("No reason has been published (airlines rarely give one): often air traffic control"
                                   " slots or a crew or ground delay." if flight else "No reason given by the operator yet.")})
    if left and flight:
        dl = lv.get("dep_delay_now")
        arr = parse_dt(lv.get("arr_act") or lv.get("arr_est"))
        # Pushback isn't take-off: with only the gate time it is taxiing (or queueing, or being de-iced).
        verb = "Left" if airborne else "Left the gate"
        if dl is not None and dl >= 5:
            bit = f"{verb} {int(round(dl))} min late"
        elif dl is not None:
            bit = f"{verb} on time"
        elif lv.get("dep_off") or (airborne and lv.get("source") != "flightaware"):
            bit = f"Took off at {_hhmm(parse_dt(lv.get('dep_off') or lv.get('dep_act')), zone_d)}"
        else:  # FlightAware's gate time, airborne or not: never given as the take-off
            bit = f"Left the gate at {_hhmm(parse_dt(lv.get('dep_act')), zone_d)}"
        if not airborne:
            bit += ", taxiing to the runway"
        if arr and not lv.get("arr_act"):
            ad = lv.get("arr_delay_now")
            caught = airborne and dl and ad is not None and dl - ad >= 5
            bit += f"; due in {_hhmm(arr, zone_a)}" + (f", making up {int(round(dl - ad))} min in the air" if caught else "")
        reasons.append({"kind": "progress", "tone": "info", "text": bit + "."})

    delay = max(0, _mins(expected - sched)) if expected and sched else None
    if left:
        if flight:
            headline = "Landed" if lv.get("arr_act") else ("In the air" if airborne else "Left the gate")
        else:
            headline = "Arrived" if lv.get("arr_act") else "On its way"
    elif expected and expected <= now:
        # The expected time has gone by and the source hasn't seen it leave: never a time already past as a forecast.
        so_far = max(0, _mins(now - sched)) if sched else 0
        if lv.get("error") or (lv.get("source") == "ldb" and lv.get("dep_est") and not lv.get("unknown_delay")):
            # the source isn't answering (what it last said is all there is), or it is the departure board, which
            # can't say when a train has gone
            headline = "Should have left by now"
        elif so_far >= 5:
            headline = f"No new time yet, {so_far} min late so far"
        else:
            headline = "On time so far" if reasons else ""
    elif lv.get("unknown_delay"):
        headline = "Delayed, no new time yet"
    elif delay and delay >= 5:
        cause = next((r["kind"] for r in reasons if r["tone"] in ("warn", "bad")), None)
        why = {"inbound": "the plane is coming in late", "aircraft": "the airline needs another plane", "weather": "weather",
               "operator": "see the reason below", "status": "no reason given"}.get(cause, "")
        headline = f"Likely to leave about {_hhmm(expected, zone_d)}, {delay} min late" + (f": {why}" if why else "")
    elif reasons:
        headline = "On time so far"
    else:
        headline = ""
    return {"headline": headline, "expected_dep": iso(expected) if expected else None,
            "expected_delay": delay, "reasons": reasons}
