"""Airport weather (METAR) from aviationweather.gov: free, no key. Only airport ICAO codes are sent.

Read for the two airports of a flight on travel day, so the app can name weather as a likely reason for a
delay: fog and low cloud (low-visibility procedures halve how many planes a runway takes), storms, snow and ice
(de-icing), strong or gusty wind.
"""
from __future__ import annotations

import re

from .. import config, db
from .http import ProviderError, json_body, request

PROVIDER = "metar"
ICAO_RE = re.compile(r"^[A-Z]{4}$")
DOWN_KEY, DOWN_S = "metar-down", 300  # after a failure, ask again in a few minutes, not on every update


def configured() -> bool:
    return bool(config.AIRPORT_WEATHER)


async def latest(icaos: list[str]) -> dict[str, dict]:
    """{ICAO: metar} for the given airports, each kept 20 minutes."""
    want = sorted({c.upper() for c in icaos if c and ICAO_RE.match(c.upper())})
    if not configured() or not want:
        return {}
    out, missing = {}, []
    for c in want:
        hit = db.cache_get(f"metar-{c}", max_age_s=1200)
        if hit is None:
            missing.append(c)
        elif hit:
            out[c] = hit
    if missing:
        if db.cache_get(DOWN_KEY, max_age_s=DOWN_S) is not None:
            return out  # it failed a moment ago (and that was reported): no wait on it for every /live and /pulse
        try:
            # A plain User-Agent: the service learns the airport codes, not who is asking.
            resp = await request(PROVIDER, "GET", config.METAR_URL, params={"ids": ",".join(missing), "format": "json"},
                                 timeout=10.0, headers={"User-Agent": config.user_agent(contact=False)})
            db.add_usage(PROVIDER, 1)
            body = json_body(PROVIDER, resp) if resp.content.strip() else []
        except ProviderError as exc:
            db.cache_put(DOWN_KEY, exc.message)
            raise
        got = {}
        for m in body if isinstance(body, list) else []:
            c = (m.get("icaoId") or "").upper()
            if c in missing and c not in got:
                got[c] = slim(m)
        for c in missing:
            db.cache_put(f"metar-{c}", got.get(c) or {})
            if got.get(c):
                out[c] = got[c]
    return out


def _visibility_m(v) -> int | None:
    """aviationweather.gov gives statute miles, as a number or a string like '6+' or '1/2'."""
    if v is None:
        return None
    s = str(v).strip().rstrip("+")
    try:
        if "/" in s:
            whole, _, frac = s.rpartition(" ")
            a, b = frac.split("/")
            miles = (float(whole) if whole else 0.0) + float(a) / float(b)
        else:
            miles = float(s)
    except (ValueError, ZeroDivisionError):
        return None
    return int(round(miles * 1609.344, -1))


def slim(m: dict) -> dict:
    ceiling = None
    for c in m.get("clouds") or []:
        if c.get("cover") in ("BKN", "OVC", "OVX") and isinstance(c.get("base"), (int, float)):
            ceiling = c["base"] if ceiling is None else min(ceiling, c["base"])
    vv = m.get("vertVis")
    if isinstance(vv, (int, float)) and (ceiling is None or vv < ceiling):
        ceiling = vv
    return {"icao": (m.get("icaoId") or "").upper(), "raw": m.get("rawOb"), "time": m.get("reportTime"),
            "vis_m": _visibility_m(m.get("visib")), "ceiling_ft": ceiling, "wx": m.get("wxString") or "",
            "wind_kt": m.get("wspd"), "gust_kt": m.get("wgst"), "temp_c": m.get("temp"), "cat": m.get("fltCat")}


def concerns(w: dict) -> list[str]:
    """Plain-words weather problems for flying, worst first; empty when the weather is fine."""
    out = []
    wx = f" {w.get('wx') or ''} "
    vis, ceil = w.get("vis_m"), w.get("ceiling_ft")
    if "TS" in wx:
        out.append("thunderstorms")
    if re.search(r"(FZ|SN|PL|GS|GR)", wx):
        out.append("snow or ice (planes may need de-icing)")
    if vis is not None and vis < 1500 or ceil is not None and ceil < 300:
        bits = []
        if vis is not None and vis < 1500:
            bits.append(f"visibility {vis} m")
        if ceil is not None and ceil < 500:
            bits.append(f"cloud at {int(ceil)} ft")
        word = "fog" if "FG" in wx or (vis is not None and vis < 1000) else "low cloud and poor visibility"
        out.append(f"{word} ({', '.join(bits)}): low-visibility rules space planes further apart")
    gust, wind = w.get("gust_kt") or 0, w.get("wind_kt") or 0
    if gust >= 35 or wind >= 30:
        out.append(f"strong wind ({int(wind)} kt" + (f", gusts {int(gust)} kt" if gust else "") + ")")
    return out
