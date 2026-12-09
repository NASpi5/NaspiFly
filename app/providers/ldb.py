"""Darwin Live Departure Board (JSON) via the Rail Data Marketplace: live estimates and platforms.

Covers roughly the next two hours from a station.
"""
from __future__ import annotations

import re

from .. import config, db
from ..util import hhmm_delay
from .http import NotConfigured, json_body, request

PROVIDER = "ldb"


def configured() -> bool:
    return bool(config.LDB_API_KEY)


async def board(crs: str, filter_crs: str | None = None, offset: int = 0, window: int = 120, rows: int = 15) -> dict:
    if not configured():
        raise NotConfigured(PROVIDER, "LDB_API_KEY not set")
    params = {"numRows": rows, "timeOffset": max(-120, min(119, offset)), "timeWindow": max(1, min(120, window))}
    if filter_crs:
        params.update(filterCrs=filter_crs, filterType="to")
    resp = await request(PROVIDER, "GET", f"{config.LDB_URL}/GetDepBoardWithDetails/{crs}", params=params,
                         headers={"x-apikey": config.LDB_API_KEY}, retries=1)
    db.add_usage(PROVIDER, 1, 0)
    return json_body(PROVIDER, resp)


_HHMM = re.compile(r"^\d{1,2}:\d{2}$")


def _est_delay(st: str | None, et: str | None) -> float | None:
    if not et:
        return None
    if et.lower() == "on time":
        return 0.0
    if _HHMM.match(et) and st:
        return hhmm_delay(st, et)
    return None


def find_service(data: dict, std: str, to_crs: str) -> dict | None:
    want = std.replace(":", "")[:4]
    for s in data.get("trainServices") or []:
        if (s.get("std") or "").replace(":", "") != want:
            continue
        return normalize(s, to_crs)
    return None


def normalize(s: dict, to_crs: str) -> dict:
    etd = s.get("etd") or ""
    cancelled = bool(s.get("isCancelled")) or etd.lower() == "cancelled"
    arr_st = arr_et = None
    arr_cancelled = False
    for group in s.get("subsequentCallingPoints") or []:
        for cp in group.get("callingPoint") or []:
            if (cp.get("crs") or "").upper() == to_crs.upper():
                arr_st, arr_et = cp.get("st"), cp.get("et") or cp.get("at")
                arr_cancelled = bool(cp.get("isCancelled")) or (arr_et or "").lower() == "cancelled"
                break
    dep_delay = _est_delay(s.get("std"), etd)
    if etd.lower() == "delayed":
        status = "Delayed (no estimate yet)"
    elif cancelled:
        status = "Cancelled"
    elif dep_delay:
        status = f"Expected {etd}"
    else:
        status = "On time"
    return {
        "source": PROVIDER,
        "status": status,
        "std": s.get("std"), "etd": etd,
        "platform": s.get("platform"),
        "cancelled": cancelled or arr_cancelled,
        "dep_delay_now": dep_delay,
        "arr_st": arr_st, "arr_et": arr_et, "arr_delay_now": _est_delay(arr_st, arr_et),
        "operator": s.get("operator"),
        "reason": s.get("cancelReason") or s.get("delayReason"),
        "unknown_delay": etd.lower() == "delayed",
    }
