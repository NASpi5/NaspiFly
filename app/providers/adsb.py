"""Live aircraft positions from free, community ADS-B feeds (adsb.lol, adsb.fi), by registration.

Free and keyless, so the map can show your plane while it is still flying in to collect you, and in the air,
without spending FlightAware money. Only the registration (e.g. EI-IMN) is sent. A plane parked at the gate,
or out of receiver range (over the sea), is simply not there: the caller falls back to FlightAware or an estimate.
"""
from __future__ import annotations

import re

from .. import config, db
from .http import ProviderError, json_body, request

PROVIDER = "adsb"
REG_RE = re.compile(r"^[A-Z0-9]{1,3}-?[A-Z0-9]{1,6}$")


def configured() -> bool:
    return bool(config.ADSB_POSITIONS and config.ADSB_URLS)


def _path(base: str, reg: str) -> str:
    # adsb.lol: /v2/reg/{reg}; adsb.fi: /api/v2/registration/{reg}
    return f"{base}/{'registration' if 'adsb.fi' in base else 'reg'}/{reg}"


def parse(data: dict) -> dict | None:
    """The freshest airborne-or-ground report in an answer, as the app's position dict."""
    best = None
    for ac in (data or {}).get("ac") or []:
        lat, lon = ac.get("lat"), ac.get("lon")
        if lat is None or lon is None:
            lat, lon = (ac.get("lastPosition") or {}).get("lat"), (ac.get("lastPosition") or {}).get("lon")
        if lat is None or lon is None:
            continue
        seen = float(ac.get("seen_pos", ac.get("seen", 0)) or 0)
        if best is None or seen < best[0]:
            best = (seen, ac, lat, lon)
    if not best:
        return None
    seen, ac, lat, lon = best
    if seen > 600:  # over ten minutes old: not where it is now
        return None
    alt = ac.get("alt_baro")
    ground = alt == "ground"
    now_ms = (data or {}).get("now")
    at = None
    if isinstance(now_ms, (int, float)):
        from datetime import datetime, timezone
        at = datetime.fromtimestamp(now_ms / 1000 - seen, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    heading = ac.get("track", ac.get("true_heading", ac.get("mag_heading")))
    return {"lat": round(float(lat), 4), "lon": round(float(lon), 4),
            "alt_ft": 0 if ground else (int(alt) if isinstance(alt, (int, float)) else None),
            "speed_kt": round(ac["gs"]) if isinstance(ac.get("gs"), (int, float)) else None,
            "heading": round(heading) if isinstance(heading, (int, float)) else None,
            "on_ground": ground, "at": at, "source": "adsb", "callsign": (ac.get("flight") or "").strip() or None}


async def position(registration: str | None) -> dict | None:
    """Where the aircraft with this registration is now, or None. Kept for a minute; feeds tried in turn."""
    reg = (registration or "").strip().upper()
    if not configured() or not REG_RE.match(reg):
        return None
    ck = f"adsb-{reg}"
    hit = db.cache_get(ck, max_age_s=60)
    if hit is not None:
        return hit or None
    errors = []
    for base in config.ADSB_URLS:
        try:
            resp = await request(PROVIDER, "GET", _path(base, reg), timeout=8.0)
            db.add_usage(PROVIDER, 1)
            pos = parse(json_body(PROVIDER, resp))
        except ProviderError as exc:
            errors.append(exc.message)
            continue
        if pos:
            db.cache_put(ck, pos)
            return pos
        db.cache_put(ck, {})
        return None  # the feed answered: the plane isn't broadcasting (parked, or out of range)
    if errors:
        raise ProviderError(PROVIDER, errors[-1])
    return None
