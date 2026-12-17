"""Background loop: sends due reminders, polls live status on travel day, notes how late tracked Italian
trains arrive, and refreshes history once a day. Everything is persisted, so restarts don't lose reminders."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from . import archive, config, db, italy, itinerary, live, photos, refdata, reminders, stats, usage
from .providers import flightaware, kit, ntfy
from .providers.http import ProviderError
from .util import iso, now_utc, parse_dt, tz

log = logging.getLogger("puntuale.scheduler")
_last_live: dict[int, float] = {}
_last_track = [0.0]
STALE_AFTER = timedelta(hours=3)


async def run_forever():
    await asyncio.sleep(3)
    while True:
        try:
            await tick()
        except Exception:  # noqa: BLE001 - keep the loop alive whatever happens
            log.exception("scheduler tick failed")
        await asyncio.sleep(30)


async def tick(now=None):
    now = now or now_utc()
    await send_due_reminders(now)
    await poll_live(now)
    await track_italian(now)
    await maintenance(now)


async def send_due_reminders(now=None) -> int:
    now = now or now_utc()
    due = db.rows("SELECT * FROM reminders WHERE status='pending' AND enabled=1 AND due<=? ORDER BY due", (iso(now),))
    sent = 0
    for rem in due:
        if parse_dt(rem["due"]) < now - STALE_AFTER:
            db.execute("UPDATE reminders SET status='skipped' WHERE id=?", (rem["id"],))
            continue
        trip = db.get_trip(rem["trip_id"])
        if not trip:
            continue
        try:
            st = await stats.trip_stats(trip) if rem["kind"] == "night_before" else {}
        except Exception:  # noqa: BLE001 - the reminder goes out without the history line
            log.exception("history for the night-before reminder of trip %s failed", trip["id"])
            st = {}
        extra = await kit_unpacked(trip) if rem["kind"] in ("night_before", "leave") else []
        msg = reminders.render(rem, trip, stats.one_liner(st) if st else "", live.get_cached(trip["id"]), extra)
        try:
            await ntfy.send(msg["title"], msg["message"], msg["tags"], msg["priority"], msg["click"])
        except ProviderError as exc:  # stays pending: tried again every tick until it is STALE_AFTER late
            log.warning("ntfy failed for reminder %s: %s", rem["id"], exc.message)
            continue
        db.execute("UPDATE reminders SET status='sent', sent=? WHERE id=?", (iso(now_utc()), rem["id"]))
        sent += 1
    return sent


async def kit_unpacked(trip: dict) -> list[str]:
    """What Kit says is still to go into the trip's bags. Kit being down never holds a push back."""
    if not kit.configured():
        return []
    try:
        return kit.unpacked_for(trip, await kit.pieces())
    except Exception as exc:  # noqa: BLE001 - the push goes with the trip's own list
        log.warning("packing push without Kit's bags: %s", getattr(exc, "message", None) or exc.__class__.__name__)
        return []


def upcoming_trips(now, days_ahead: int) -> list[dict]:
    """Trips leaving between two days ago and days_ahead from now."""
    lo, hi = iso(now - timedelta(days=2)), iso(now + timedelta(days=days_ahead))
    return [t for t in db.list_trips() if lo <= t["sched_dep"] <= hi]


async def poll_live(now=None, force_trip: int | None = None) -> None:
    now = now or now_utc()
    settings = db.get_settings()
    for trip in upcoming_trips(now, days_ahead=1):
        inside, cadence = live.window(trip, now, live.get_cached(trip["id"]))
        if force_trip is None and not inside:
            continue
        if force_trip is not None and trip["id"] != force_trip:
            continue
        last = _last_live.get(trip["id"], 0)
        if force_trip is None and now.timestamp() - last < cadence:
            continue
        _last_live[trip["id"]] = now.timestamp()
        try:
            status = await live.poll(trip)
        except ProviderError as exc:  # keep the gate, delay and times it last had, with the error beside them
            last = live.get_cached(trip["id"]) or {}
            live.store(trip["id"], {**last, "error": exc.message} if last.get("found") else
                       {"found": False, "status": "Live data unavailable", "error": exc.message})
            continue
        state = live.alert_state(trip["id"])
        alerts, new_state = live.diff_alerts(trip, status, state, settings)
        if not settings.get("live_alerts", True) or (trip.get("options") or {}).get("live_alerts") is False:
            alerts = []
        if any(a.get("actions") for a in alerts) and \
                itinerary.connections(trip, itinerary.legs_of(trip, db.list_trips()))["after"]:
            alerts = [{k: v for k, v in a.items() if k != "actions"} for a in alerts]  # you change planes: no tickets
        try:
            for a in alerts:
                await ntfy.send(a["title"], a["message"], a["tags"], a["priority"], reminders.click_url(trip["id"]),
                                actions=a.get("actions"))
        except ProviderError as exc:
            log.warning("live alert not sent, the next poll tries again: %s", exc.message)
            new_state = state  # what you were told has not changed
        live.store(trip["id"], status, new_state)


async def maintenance(now=None) -> None:
    """Hourly housekeeping; daily jobs run at most once per day (tracked in the cache table)."""
    now = now or now_utc()
    hour_key = f"maint-{now.strftime('%Y%m%d%H')}"
    if db.cache_get(hour_key) is not None:
        return
    db.cache_put(hour_key, True)
    local = now.astimezone(tz(config.HOME_TZ))
    trips = upcoming_trips(now, days_ahead=45)
    # 1) Leave-by times: worked out once more in the 36 h before departure (a route answer up to 6 h old is
    #    reused); stale ones further out.
    budget = 3
    for trip in trips:
        dep = parse_dt(trip["sched_dep"])
        if now < dep <= now + timedelta(hours=36) and (trip.get("options") or {}).get("leave_checked") != trip["local_date"]:
            await reminders.compute_leave(trip)
            db.merge_options(trip["id"], {"leave_checked": trip["local_date"]})
            reminders.sync_auto(db.get_trip(trip["id"]))
        elif reminders.leave_stale(trip, now) and budget > 0:  # older code or an old timetable worked it out
            budget -= 1
            await reminders.compute_leave(trip)
            reminders.sync_auto(db.get_trip(trip["id"]))
    # 2) FlightAware history for upcoming flights, every 2nd day to stay inside its free budget.
    if local.hour == 3 and flightaware.configured() and local.toordinal() % 2 == 0:
        for trip in trips:
            key = refdata.flight_key(trip.get("code") or "") if trip["kind"] == "flight" else None
            if key and parse_dt(trip["sched_dep"]) > now:
                try:
                    await stats.flight_history(trip, key)
                except ProviderError as exc:
                    log.warning("history refresh failed for trip %s: %s", trip["id"], exc.message)
    # 3) Tidy up cache rows older than anything reads them (airport access points: 180 days). Photos are kept.
    if local.hour == 4:
        cutoff = iso(now - timedelta(days=180))
        db.execute("DELETE FROM cache WHERE fetched_at<? AND key NOT LIKE ?", (cutoff, f"{photos.CACHE}:%"))
        db.execute("DELETE FROM usage_day WHERE day<?", ((now - timedelta(days=400)).date().isoformat(),))
    # 4) Trips that are over go into the archive; ones archived lately pick up what live data came in late.
    try:
        archive.archive_finished(now)
    except Exception:  # noqa: BLE001 - the next hour tries again
        log.exception("archiving finished trips failed")
    # 5) A push when a paid source passes 80% of its monthly limit, and when it reaches it.
    try:
        await usage.check_alerts(now)
    except Exception:  # noqa: BLE001 - the next hour tries again
        log.exception("usage alerts failed")


async def track_italian(now=None) -> int:
    """Every minute or so: read the arrival board for tracked Italian trains that are due about now."""
    now = now or now_utc()
    if now.timestamp() - _last_track[0] < 60:
        return 0
    _last_track[0] = now.timestamp()
    trips = [t for t in upcoming_trips(now, days_ahead=45) if t["kind"] == "it_rail"]
    if not trips:
        return 0
    try:
        return await italy.track_runs(trips, now)
    except ProviderError as exc:
        log.info("Italian train tracking: %s", exc.message)
        return 0
