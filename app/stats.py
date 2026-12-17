"""Turn raw runs and provider statistics into 'how often is this late?' panels."""
from __future__ import annotations

import asyncio
import logging
from datetime import date, timedelta

from . import db, refdata
from .providers import aerodatabox, flightaware, hsp
from .providers.http import ProviderError
from .util import day_type, iso, now_utc, parse_dt, parse_hhmm, percentile, tz

log = logging.getLogger("puntuale.stats")
FLIGHT_LIMIT = 15.0
TRAIN_LIMIT = 5.0
_bg_tasks: dict[str, asyncio.Task] = {}  # per-run detail fetches under way; holding the task keeps it alive


def trip_key(trip: dict) -> str:
    if trip["kind"] == "flight":
        return refdata.flight_key(trip.get("code") or "") or (trip.get("code") or "")
    if trip["kind"] == "uk_rail":
        return f"{trip['dep_code']}-{trip['arr_code']}-{local_hhmm(trip)}"
    return f"IT{trip.get('code')}"


def local_hhmm(trip: dict) -> str:
    return parse_dt(trip["sched_dep"]).astimezone(tz(trip.get("dep_tz") or "Europe/London")).strftime("%H%M")


def panel_from_observations(obs: list[dict], limit: float, label: str, source: str) -> dict | None:
    if not obs:
        return None
    cancelled = sum(1 for o in obs if o["cancelled"])
    delays = []
    basis_arr = 0
    for o in obs:
        if o["cancelled"]:
            continue
        if o["arr_delay"] is not None:
            delays.append(float(o["arr_delay"]))
            basis_arr += 1
        elif o["dep_delay"] is not None:
            delays.append(float(o["dep_delay"]))
    delays.sort()
    counted = len(delays) + cancelled
    if counted == 0:
        return None
    on_time = sum(1 for d in delays if d <= limit)
    buckets = [
        {"label": f"On time (≤{int(limit)} min)", "count": on_time, "tone": "good"},
        {"label": f"{int(limit) + 1}–30 min late", "count": sum(1 for d in delays if limit < d <= 30), "tone": "ok"},
        {"label": "31–60 min late", "count": sum(1 for d in delays if 30 < d <= 60), "tone": "warn"},
        {"label": "Over 1 h late", "count": sum(1 for d in delays if d > 60), "tone": "bad"},
        {"label": "Cancelled", "count": cancelled, "tone": "bad"},
    ]
    for b in buckets:
        b["pct"] = round(100.0 * b["count"] / counted, 1)
    recent = sorted(obs, key=lambda o: o.get("service_date") or "", reverse=True)[:14]
    dates = [o["service_date"] for o in obs if o.get("service_date")]
    return {
        "source": source,
        "label": label,
        "basis": "arrival" if basis_arr >= len(delays) / 2 else "departure",
        "n": counted,
        "on_time_pct": round(100.0 * on_time / counted, 1),
        "on_time_limit": limit,
        "median": percentile(delays, 0.5),
        "p90": percentile(delays, 0.9),
        "late30_pct": round(100.0 * (sum(1 for d in delays if d > 30) + cancelled) / counted, 1),
        "cancelled": cancelled,
        "buckets": buckets,
        "period_from": min(dates) if dates else None,
        "period_to": max(dates) if dates else None,
        "recent": [{"date": o.get("service_date"), "delay": o["arr_delay"] if o["arr_delay"] is not None else o["dep_delay"],
                    "cancelled": bool(o["cancelled"])} for o in recent],
        "estimated": False,
        "why": why_late(obs),
    }


WHY_RUNS = 5        # runs with both a departure and an arrival delay before anything is said
WHY_MIN = 5         # minutes: less than this is on time for these sentences
WHY_DAY_RUNS = 10   # runs before one weekday is singled out
WHY_DAY_WORSE = 10  # minutes worse than usual for a weekday to be named
WEEKDAYS = ["Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays", "Sundays"]


def _arrives(m: int) -> str:
    return f"arrives {m} min late" if m > 0 else ("arrives on time" if m == 0 else f"arrives {-m} min early")


def _weekday(day) -> int | None:
    try:
        return date.fromisoformat(str(day)[:10]).weekday()
    except ValueError:
        return None


def why_late(obs: list[dict]) -> list[str]:
    """Why it's usually late, in plain sentences, from the runs themselves: whether the delay starts before it
    leaves or builds up on the way, a weekday that is much worse, and cancellations. Nothing is said unless
    at least WHY_RUNS runs have both a departure and an arrival delay."""
    runs = [o for o in obs if not o["cancelled"] and o["dep_delay"] is not None and o["arr_delay"] is not None]
    if len(runs) < WHY_RUNS:
        return []
    out = []
    dep = percentile(sorted(float(o["dep_delay"]) for o in runs), 0.5)
    arr = percentile(sorted(float(o["arr_delay"]) for o in runs), 0.5)
    n, m = round(dep), round(arr)
    if dep >= WHY_MIN and dep - arr >= WHY_MIN:
        out.append(f"It usually makes up time on the way: leaves {n} min late, {_arrives(m)}.")
    elif dep >= WHY_MIN:
        where = "at the gate" if runs[0].get("kind") == "flight" else "at the station"
        out.append(f"Delays start {where}: it usually leaves {n} min late and {_arrives(m)}.")
    elif arr >= WHY_MIN:
        out.append(f"Delays build up on the way: it leaves on time but arrives {m} min late.")
    if len(runs) >= WHY_DAY_RUNS:
        days: dict[int, list[float]] = {}
        for o in runs:
            wd = _weekday(o.get("service_date"))
            if wd is not None:
                days.setdefault(wd, []).append(float(o["arr_delay"]))
        worst = max(((percentile(sorted(v), 0.5), wd, len(v)) for wd, v in days.items() if len(v) >= 2), default=None)
        if worst and worst[0] >= WHY_MIN and worst[0] >= arr + WHY_DAY_WORSE:
            out.append(f"Worst on {WEEKDAYS[worst[1]]}: a median of {round(worst[0])} min late ({worst[2]} runs).")
    cancelled = sum(1 for o in obs if o["cancelled"])
    if cancelled >= 2:
        out.append(f"{cancelled} of the last {len(obs)} runs were cancelled.")
    return out


def verdict(panel: dict | None) -> dict:
    if not panel or not panel.get("n") or panel.get("on_time_pct") is None:
        return {"label": "No data yet", "tone": "neutral"}
    if panel["n"] < 4:
        return {"label": "Too few runs to judge", "tone": "neutral"}
    p = panel["on_time_pct"]
    if p >= 85:
        return {"label": "Usually on time", "tone": "good"}
    if p >= 70:
        return {"label": "Sometimes late", "tone": "ok"}
    if p >= 50:
        return {"label": "Often late", "tone": "warn"}
    return {"label": "Usually late", "tone": "bad"}


def pick_primary(panels: list[dict]) -> dict | None:
    def score(p):
        n = p.get("n") or 0
        observed = 0 if p.get("estimated") else 1
        arrival = 1 if p.get("basis") == "arrival" else 0
        return (n >= 6, arrival, observed, n)
    usable = [p for p in panels if p.get("on_time_pct") is not None]
    return max(usable, key=score) if usable else None


async def trip_stats(trip: dict, refresh: bool = False) -> dict:
    panels: list[dict] = []
    errors: list[str] = []
    notes: list[str] = []
    key = trip_key(trip)
    today = now_utc().date()
    if trip["kind"] == "flight":
        await _flight_panels(trip, key, refresh, panels, errors, notes, today)
    elif trip["kind"] == "uk_rail":
        await _uk_rail_panels(trip, key, refresh, panels, errors, notes, today)
    else:
        obs = db.observations("it_rail", key, since_date=(today - timedelta(days=120)).isoformat())
        p = panel_from_observations(obs, TRAIN_LIMIT, "Recorded by NaspiFly", "rfi")
        if p:
            panels.append(p)
        started = (trip.get("created_at") or "")[:10]
        notes.append("Italian railways publish no delay history, so NaspiFly notes how late this train reaches "
                     f"{trip.get('arr_name') or 'your station'} each day, from RFI's arrival board, starting from the day "
                     f"you added it ({started}). The picture sharpens each day.")
    primary = pick_primary(panels)
    return {"key": key, "panels": panels, "primary": primary, "verdict": verdict(primary),
            "errors": errors, "notes": notes, "updated": iso(now_utc())}


async def flight_history(trip: dict, key: str, refresh: bool = False) -> None:
    """Store the flight's recent runs from FlightAware, unless that was done in the last 20 hours."""
    ck = f"fa-hist-{key}-{trip.get('dep_code')}"
    age = db.cache_age_s(ck)
    if age is None or age > 20 * 3600 or (refresh and age > 3600):
        await flightaware.history(refdata.flightaware_ident(trip.get("code") or "", trip.get("airline_icao")), key)
        db.cache_put(ck, {"ok": True})


async def _flight_panels(trip, key, refresh, panels, errors, notes, today):
    if not refdata.flight_key(trip.get("code") or ""):
        code = trip.get("code") or ""
        notes.append(f"“{code}” doesn't look like a flight number (like BA2558 or FR8346), so there's nothing to "
                     "look up. Edit the trip and put the flight number in, and the booking reference in Booking ref."
                     if code else "Add the flight number (like BA2558) to see how often it's late.")
        return
    if flightaware.configured():
        try:
            await flight_history(trip, key, refresh)
        except ProviderError as exc:
            errors.append(f"FlightAware: {exc.message}")
    obs = db.observations("flight", key, dep_code=trip.get("dep_code"),
                          since_date=(today - timedelta(days=90)).isoformat())
    p = panel_from_observations(obs, FLIGHT_LIMIT, "Recent runs, FlightAware", "flightaware")
    if p:
        panels.append(p)
    elif flightaware.configured():
        notes.append("FlightAware shows the last ~10 days only; the history grows as NaspiFly keeps checking.")
    if aerodatabox.configured():
        ck = f"adb-delays-{key}"
        contract = db.cache_get(ck, 7 * 86400)
        age = db.cache_age_s(ck)
        if contract is None or (refresh and age is not None and age > 86400):
            try:
                contract = await aerodatabox.delay_stats(key) or {}
                db.cache_put(ck, contract)
            except ProviderError as exc:
                errors.append(f"AeroDataBox: {exc.message}")
                contract = db.cache_get(ck) or {}
        dep = refdata.airport(trip.get("dep_code")) or {}
        arr = refdata.airport(trip.get("arr_code")) or {}
        sd, sa = parse_dt(trip["sched_dep"]), parse_dt(trip.get("sched_arr"))
        panels.extend(aerodatabox.summarize_delays(contract, dep.get("icao"), arr.get("icao"),
                                                   sd.hour if sd else None, sa.hour if sa else None))
    if not flightaware.configured() and not aerodatabox.configured():
        errors.append("No flight data source configured (FLIGHTAWARE_API_KEY / AERODATABOX_API_KEY).")


async def _uk_rail_panels(trip, key, refresh, panels, errors, notes, today):
    if not hsp.configured():
        errors.append("HSP_API_KEY not set, so there is no National Rail history.")
    else:
        dep_local = parse_dt(trip["sched_dep"]).astimezone(tz("Europe/London"))
        dtype = day_type(dep_local.date())
        span = 28 if dtype == "WEEKDAY" else 84
        to_date = today - timedelta(days=1)
        from_date = to_date - timedelta(days=span - 1)
        hhmm = dep_local.strftime("%H%M")
        h, m = parse_hhmm(hhmm)
        total = min(h * 60 + m + 1, 23 * 60 + 59)
        to_time = f"{total // 60:02d}{total % 60:02d}"
        ck = f"hsp-metrics-{key}-{dtype}"
        metrics = db.cache_get(ck, 24 * 3600)
        age = db.cache_age_s(ck)
        if metrics is None or (refresh and age is not None and age > 3600):
            try:
                metrics = await hsp.service_metrics(trip["dep_code"], trip["arr_code"], hhmm, to_time,
                                                    from_date.isoformat(), to_date.isoformat(), dtype)
                db.cache_put(ck, metrics)
            except ProviderError as exc:
                errors.append(f"National Rail HSP: {exc.message}")
                metrics = db.cache_get(ck)
        panel = hsp.metrics_panel(hsp.matching_services(metrics or {}, hhmm))
        if panel:
            panel["label"] = f"National Rail HSP, last {span} days ({dtype.lower()}s)"
            panels.append(panel)
            missing = [r for r in panel.get("rids") or []
                       if not db.row("SELECT 1 FROM observations WHERE source='hsp' AND source_id=?", (str(r),))]
            if missing:
                start_hsp_details(trip, key, missing[:30])
                notes.append(f"Fetching per-run details for {min(30, len(missing))} runs (about 1 a second).")
        elif metrics is not None:
            notes.append("HSP found no service at exactly this time between these stations. "
                         "Check the departure time and stations.")
    obs = db.observations("uk_rail", key, since_date=(today - timedelta(days=120)).isoformat())
    p = panel_from_observations(obs, TRAIN_LIMIT, "Per-run detail, HSP", "hsp")
    if p:
        panels.append(p)


def start_hsp_details(trip: dict, key: str, rids: list[str]) -> None:
    if key in _bg_tasks:
        return

    async def run():
        try:
            for rid in rids:
                try:
                    det = await hsp.service_details(rid)
                except ProviderError as exc:
                    log.warning("HSP details %s failed: %s", rid, exc.message)
                    continue
                obs = hsp.parse_details(det, trip["dep_code"], trip["arr_code"], key)
                if obs:
                    db.upsert_observation(obs)
        finally:
            _bg_tasks.pop(key, None)

    _bg_tasks[key] = asyncio.get_running_loop().create_task(run())


def one_liner(stats: dict) -> str:
    p = stats.get("primary")
    if not p:
        return ""
    bits = [f"{stats['verdict']['label']}: {p['on_time_pct']:.0f}% on time"]
    if p.get("median") is not None:
        bits.append(f"typical delay {fmt_delay(p['median'])}")
    return " · ".join(bits)


def fmt_delay(m: float | None) -> str:
    if m is None:
        return "?"
    m = round(m)
    if m <= 0:
        return f"{abs(m)} min early" if m < 0 else "none"
    return f"+{m} min"
