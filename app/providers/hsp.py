"""National Rail Historic Service Performance (HSP) via the Rail Data Marketplace.

serviceMetrics: punctuality summary for services between two stations in a time window over a date range.
serviceDetails: actual times per run (RID). The RDM gateway allows about 1 request per second and has been
known to return 502/504, so calls are serialised, spaced and retried.
"""
from __future__ import annotations

import asyncio
import time
from datetime import date, datetime
from datetime import time as dtime

from .. import config, db
from ..util import hhmm_delay, iso, parse_hhmm, tz
from .http import NotConfigured, json_body, request

PROVIDER = "hsp"
MIN_INTERVAL_S = 1.15  # the RDM gateway allows ~1 request/second
_lock: asyncio.Lock | None = None
_last = [0.0]


def configured() -> bool:
    return bool(config.HSP_API_KEY)


async def _post(path: str, body: dict) -> dict:
    if not configured():
        raise NotConfigured(PROVIDER, "HSP_API_KEY not set")
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    async with _lock:
        wait = MIN_INTERVAL_S - (time.monotonic() - _last[0])
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            resp = await request(PROVIDER, "POST", f"{config.HSP_URL}/{path}", json=body, retries=1,
                                 headers={"x-apikey": config.HSP_API_KEY, "Content-Type": "application/json"})
        finally:
            _last[0] = time.monotonic()
    db.add_usage(PROVIDER, 1, 0)
    return json_body(PROVIDER, resp)


async def service_metrics(from_crs: str, to_crs: str, from_time: str, to_time: str, from_date: str, to_date: str,
                          days: str, tolerance=("1", "5", "15")) -> dict:
    return await _post("serviceMetrics", {
        "from_loc": from_crs, "to_loc": to_crs, "from_time": from_time, "to_time": to_time,
        "from_date": from_date, "to_date": to_date, "days": days, "tolerance": list(tolerance),
    })


async def service_details(rid: str) -> dict:
    return await _post("serviceDetails", {"rid": str(rid)})


def matching_services(metrics: dict, hhmm: str) -> list[dict]:
    hhmm = hhmm.replace(":", "")
    out = []
    for s in metrics.get("Services") or []:
        attrs = s.get("serviceAttributesMetrics") or {}
        if (attrs.get("gbtt_ptd") or "").replace(":", "") == hhmm:
            out.append(s)
    return out


def _int(v) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def metrics_panel(services: list[dict]) -> dict | None:
    """Combine the Metrics blocks of the matching services into one punctuality summary."""
    if not services:
        return None
    totals: dict[int, list[int]] = {}
    rids: list[str] = []
    for s in services:
        rids.extend((s.get("serviceAttributesMetrics") or {}).get("rids") or [])
        for m in s.get("Metrics") or []:
            tol = _int(m.get("tolerance_value"))
            if tol <= 0:  # HSP always adds a right-time bucket; "within 0 min" reads as a bug
                continue
            ok, bad = _int(m.get("num_tolerance")), _int(m.get("num_not_tolerance"))
            t = totals.setdefault(tol, [0, 0])
            t[0] += ok
            t[1] += bad
    within = {}
    n = 0
    for tol, (ok, bad) in sorted(totals.items()):
        n = max(n, ok + bad)
        within[str(tol)] = round(100.0 * ok / (ok + bad), 1) if ok + bad else None
    attrs = services[0].get("serviceAttributesMetrics") or {}
    return {
        "source": PROVIDER,
        "label": "National Rail HSP",
        "basis": "arrival",
        "n": n,
        "within": within,  # {"1": 41.0, "5": 83.0, "15": 97.0} = % arriving within N minutes
        "on_time_pct": within.get("5"),
        "on_time_limit": 5,
        "toc": attrs.get("toc_code"),
        "origin": attrs.get("origin_location"), "destination": attrs.get("destination_location"),
        "rids": rids,
    }


def _local_iso(day: str, hhmm: str | None) -> str | None:
    if not hhmm:
        return None
    try:
        h, m = parse_hhmm(hhmm)
    except ValueError:
        return None
    return iso(datetime.combine(date.fromisoformat(day), dtime(h, m), tzinfo=tz("Europe/London")))


def parse_details(det: dict, from_crs: str, to_crs: str, key: str) -> dict | None:
    d = det.get("serviceAttributesDetails") or {}
    locs = d.get("locations") or []
    day = d.get("date_of_service")
    dep_i = next((i for i, l in enumerate(locs) if (l.get("location") or "").upper() == from_crs.upper()), None)
    if dep_i is None or not day:
        return None
    arr = next((l for l in locs[dep_i + 1:] if (l.get("location") or "").upper() == to_crs.upper()), None)
    dep = locs[dep_i]
    if arr is None:
        return None
    cancelled = not (arr.get("actual_ta") or "").strip()
    return {
        "kind": "uk_rail", "key": key, "service_date": day, "dep_code": from_crs, "arr_code": to_crs,
        "sched_dep": _local_iso(day, dep.get("gbtt_ptd")), "act_dep": _local_iso(day, dep.get("actual_td")),
        "sched_arr": _local_iso(day, arr.get("gbtt_pta")), "act_arr": _local_iso(day, arr.get("actual_ta")),
        "dep_delay": hhmm_delay(dep.get("gbtt_ptd"), dep.get("actual_td")),
        "arr_delay": None if cancelled else hhmm_delay(arr.get("gbtt_pta"), arr.get("actual_ta")),
        "cancelled": cancelled, "diverted": False,
        "reason": arr.get("late_canc_reason") or dep.get("late_canc_reason"),
        "source": PROVIDER, "source_id": d.get("rid"),
    }
