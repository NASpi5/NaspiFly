"""Reminder planning ('don't forget your passport') and rendering at send time."""
from __future__ import annotations

import logging
from datetime import datetime, time, timedelta

from . import config, db, itinerary, routing
from .util import iso, now_utc, parse_dt, parse_hhmm, tz

log = logging.getLogger("puntuale.reminders")
KIND_ICON = {"flight": "✈️", "uk_rail": "🚆", "it_rail": "🚄"}


def fmt_local(dt_iso: str | None, zone: str | None, with_day: bool = False) -> str:
    dt = parse_dt(dt_iso)
    if not dt:
        return "?"
    loc = dt.astimezone(tz(zone))
    return loc.strftime("%a %d %b %H:%M") if with_day else loc.strftime("%H:%M")


def fmt_minutes(m) -> str:
    if m is None:
        return "?"
    m = int(round(m))
    h, mm = divmod(m, 60)
    return f"{h} h {mm} min" if h else f"{mm} min"


def trip_title(trip: dict) -> str:
    icon = KIND_ICON.get(trip["kind"], "")
    a = trip.get("dep_city") or trip.get("dep_name") or trip.get("dep_code")
    b = trip.get("arr_city") or trip.get("arr_name") or trip.get("arr_code")
    code = f"{trip['code']} " if trip.get("code") else ""
    return f"{icon} {code}{a} → {b}".strip()


def click_url(trip_id: int) -> str | None:
    return f"{config.CLICK_URL}/#/trip/{trip_id}" if config.CLICK_URL else None


def _unpacked(trip: dict, extra: list[str] | None = None) -> list[str]:
    """What's still to pack: the trip's own list, then what Kit's bags for the trip still miss, each thing once.
    A thing ticked on the trip's list is packed, though Kit has one of the same name still to go in."""
    def key(text):
        return " ".join(str(text or "").split()).casefold()
    checklist = trip.get("checklist") or []
    out, seen = [], {key(c.get("text")) for c in checklist if c.get("done")}
    for text in [c.get("text") for c in checklist if not c.get("done")] + list(extra or []):
        k = key(text)
        if k and k not in seen:
            seen.add(k)
            out.append(str(text).strip())
    return out


def plan_auto(trip: dict, settings: dict) -> list[dict]:
    """The automatic reminders for a trip (times in UTC)."""
    dep = parse_dt(trip["sched_dep"])
    zone = trip.get("dep_tz") or config.HOME_TZ
    out: list[dict] = []
    train_home = trip["kind"] != "flight" and routing.homeward(trip)
    if settings.get("night_before_enabled", True) and not train_home:
        local_dep = dep.astimezone(tz(zone))
        h, m = parse_hhmm(settings.get("night_before_time") or "21:00")
        night = datetime.combine(local_dep.date() - timedelta(days=1), time(h, m), tzinfo=tz(zone))
        if local_dep.hour >= 15:  # afternoon/evening departures: remind the same morning instead
            night = datetime.combine(local_dep.date(), time(8, 30), tzinfo=tz(zone))
        out.append({"kind": "night_before", "due": night.astimezone(dep.tzinfo)})
    if trip["kind"] == "flight" and settings.get("checkin_enabled", True):
        hours = float(settings.get("checkin_hours") or 24)
        out.append({"kind": "checkin", "due": dep - timedelta(hours=hours)})
    if settings.get("leave_enabled", True) and not train_home:
        leave_at = parse_dt(((trip.get("options") or {}).get("leave") or {}).get("at"))
        if leave_at:  # only when a route from a saved place gave a time to leave
            out.append({"kind": "leave", "due": leave_at - timedelta(minutes=10)})
    if trip["kind"] != "flight":
        out.append({"kind": "departing_soon", "due": dep - timedelta(minutes=20)})
    return out


def sync_auto(trip: dict) -> None:
    """Bring the trip's automatic reminders in line with the plan. A reminder that stays keeps its id and its
    on/off switch; one that was sent is left as it is, unless its time is ahead again (the trip was moved)."""
    existing = {r["kind"]: r for r in db.rows("SELECT * FROM reminders WHERE trip_id=? AND auto=1", (trip["id"],))}
    now = now_utc()
    plan = {r["kind"]: r for r in plan_auto(trip, db.get_settings()) if r["due"] > now}
    for kind, old in existing.items():
        if kind in plan:
            db.execute("UPDATE reminders SET due=?, status='pending', sent=NULL WHERE id=?",
                       (iso(plan[kind]["due"]), old["id"]))
        elif old["status"] != "sent":
            db.execute("DELETE FROM reminders WHERE id=?", (old["id"],))
    for kind, r in plan.items():
        if kind not in existing:
            db.execute("INSERT INTO reminders(trip_id, kind, title, due, auto, enabled) VALUES(?,?,?,?,1,1)",
                       (trip["id"], kind, kind.replace("_", " ").title(), iso(r["due"])))


def add_custom(trip_id: int, text: str, due_utc: datetime) -> int:
    return db.execute("INSERT INTO reminders(trip_id, kind, title, due, auto, enabled) VALUES(?,?,?,?,0,1)",
                      (trip_id, "custom", text.strip()[:200], iso(due_utc)))


def render(rem: dict, trip: dict, stats_line: str = "", live: dict | None = None,
           extra_unpacked: list[str] | None = None) -> dict:
    """Build the ntfy message at send time, so it reflects the current checklist and live data.
    extra_unpacked: what Kit says is still to go into the trip's bags."""
    zone_dep = trip.get("dep_tz") or config.HOME_TZ
    dep_t = fmt_local(trip["sched_dep"], zone_dep)
    where = trip.get("dep_name") or trip.get("dep_code") or ""
    pack = _unpacked(trip, extra_unpacked)
    pack_line = ("Pack: " + " · ".join(pack)) if pack else ""
    title_trip = trip_title(trip)
    kind = rem["kind"]
    tags = ["airplane"] if trip["kind"] == "flight" else ["train"]
    priority = 3
    lines: list[str] = []
    if kind == "night_before":
        when = "Tomorrow" if parse_dt(rem["due"]).astimezone(tz(zone_dep)).date() < \
            parse_dt(trip["sched_dep"]).astimezone(tz(zone_dep)).date() else "Today"
        title = f"{when} {dep_t}: {title_trip}"
        if "passport" in " ".join(pack).lower():
            lines.append("🛂 Don't forget your passport.")
        lines += [pack_line, stats_line]
        if trip.get("booking_ref"):
            lines.append(f"Booking ref {trip['booking_ref']}")
        tags.append("luggage")
    elif kind == "checkin":
        title = f"Check-in for {trip.get('code') or 'your flight'} should be open"
        lines.append(f"Departs {fmt_local(trip['sched_dep'], zone_dep, True)} from {where}.")
        lines.append("Most airlines open online check-in 24 h before departure.")
        if trip.get("booking_ref"):
            lines.append(f"Booking ref {trip['booking_ref']}")
        tags.append("ticket")
    elif kind == "leave":
        leave = (trip.get("options") or {}).get("leave") or {}
        at = fmt_local(leave.get("at"), zone_dep) if leave.get("at") else None
        title = f"Leave {'by ' + at if at else 'soon'} for {where}"
        if leave.get("summary"):
            lines.append(f"{leave['summary']} ({fmt_minutes(leave.get('minutes'))})")
        if live and live.get("dep_delay_now"):
            lines.append(f"Currently expected {fmt_delay_short(live['dep_delay_now'])}, don't rely on it.")
        if pack:
            lines.append("Got everything? " + " · ".join(pack))
        priority = 4
        tags.append("runner")
    elif kind == "departing_soon":
        plat = (live or {}).get("platform")
        title = f"{dep_t} from {where} in 20 min" + (f" · platform {plat}" if plat else "")
        if live and live.get("status"):
            lines.append(live["status"])
        priority = 4
    else:
        title = rem["title"]
        lines.append(title_trip + f" · {fmt_local(trip['sched_dep'], zone_dep, True)}")
        tags = ["bell"]
        priority = 4
    return {"title": title, "message": "\n".join(l for l in lines if l), "tags": tags, "priority": priority,
            "click": click_url(trip["id"])}


def fmt_delay_short(m) -> str:
    m = int(round(m or 0))
    return f"{m} min late" if m > 0 else ("on time" if m == 0 else f"{-m} min early")


# Bump when the way the leave-by time is worked out changes, so times stored by older code are worked out again.
LEAVE_VERSION = 3  # 3: no time to leave for a leg you connect to, on any booking
LEAVE_MAX_AGE = timedelta(days=3)  # timetables change (engineering works, Sunday service): check again


def leave_stale(trip: dict, now=None) -> bool:
    """A stored leave-by time that older code or an old timetable worked out, for a trip still to come."""
    now = now or now_utc()
    options = trip.get("options") or {}
    leave = options.get("leave")
    if parse_dt(trip["sched_dep"]) <= now:
        return False
    if not leave:  # none: worked out by older code (a leg it took for a connection), or not worked out yet
        return options.get("leave_v") != LEAVE_VERSION
    if leave.get("v") != LEAVE_VERSION or leave.get("for_date") != trip.get("local_date"):
        return True
    done = parse_dt(leave.get("computed_at"))
    return done is None or now - done > LEAVE_MAX_AGE


async def compute_leave(trip: dict, refresh: bool = False) -> dict | None:
    """Route from your nearest saved place to the departure point and store the leave-by time on the trip."""
    settings = db.get_settings()
    buffer = settings["airport_buffer_min"] if trip["kind"] == "flight" else settings["station_buffer_min"]
    if itinerary.connections(trip, db.list_trips())["before"]:  # you're already there: it's a connection
        trip["options"] = db.merge_options(trip["id"], {"leave": None, "leave_v": LEAVE_VERSION})
        return None
    g = await routing.getting_there(trip, buffer, refresh=refresh)
    if not g or not g.get("best"):
        if g and g.get("error"):
            log.warning("no time to leave for trip %s: %s", trip["id"], g["error"])
        trip["options"] = db.merge_options(trip["id"], {"leave_v": LEAVE_VERSION})  # tried: no way from a saved place
        return None
    best = g["best"]
    legs = [l for l in best.get("legs") or [] if l.get("mode") != "walk"]
    summary = " + ".join(dict.fromkeys((l.get("line") or l.get("mode") or "").strip() for l in legs if l)) or "Walk"
    leave = {"at": best.get("start"), "minutes": best.get("minutes"), "summary": summary, "from": g["from"],
             "legs": [{"mode": l.get("mode"), "line": l.get("line")} for l in legs],
             "provider": g.get("provider"), "buffer_min": buffer, "estimated": bool(best.get("estimated")),
             "computed_at": iso(now_utc()), "for_date": trip.get("local_date"), "v": LEAVE_VERSION,
             "arrive": best.get("end"), "target_arrival": g.get("target_arrival"), "to": trip.get("dep_name")}
    trip["options"] = db.merge_options(trip["id"], {"leave": leave, "leave_v": LEAVE_VERSION})
    return leave
