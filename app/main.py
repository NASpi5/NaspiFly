"""Puntuale: a private trip companion. FastAPI backend + static PWA, one container, data in SQLite."""
from __future__ import annotations

import asyncio
import logging
import math
import mimetypes
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import booking, config, db, italy, itinerary, live, livemap, lookup, photos, refdata, reminders, routing, scheduler, stats, tickets
from .providers import aerodatabox, flightaware, hsp, ldb, ntfy, rfi, tfl, transitous
from .providers.http import ProviderError, aclose, request
from .util import haversine_km, iso, local_to_utc, now_utc, parse_dt, tz

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("puntuale")
STATIC = Path(__file__).resolve().parent.parent / "static"
mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("font/woff2", ".woff2")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.connect()
    task = asyncio.create_task(scheduler.run_forever()) if config.SCHEDULER_ENABLED else None
    log.info("Puntuale %s listening on %s:%s", config.VERSION, config.HOST, config.PORT)
    yield
    if task:
        task.cancel()
    await aclose()


app = FastAPI(title="Puntuale", version=config.VERSION, lifespan=lifespan, docs_url=None, redoc_url=None)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("Content-Security-Policy",
                            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                            "script-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("Permissions-Policy", "geolocation=(self), camera=(), microphone=()")
    if request.url.path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


@app.exception_handler(ProviderError)
async def provider_error(_: Request, exc: ProviderError):
    return JSONResponse({"detail": f"{exc.provider}: {exc.message}"}, status_code=502)


@app.exception_handler(ValueError)
async def value_error(_: Request, exc: ValueError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


# ---------------------------------------------------------------- config & settings

@app.get("/api/health")
def health():
    return {"ok": True, "version": config.VERSION, "time": iso(now_utc())}


@app.get("/api/config")
def get_config():
    return {
        "version": config.VERSION, "home_tz": config.HOME_TZ, "public_url": config.PUBLIC_URL,
        "photos": config.DESTINATION_PHOTOS,
        "providers": {
            "flightaware": {"configured": flightaware.configured(), "spend": flightaware.spend_this_month(),
                            "budget": config.FLIGHTAWARE_BUDGET_USD},
            "aerodatabox": {"configured": aerodatabox.configured(), "units": aerodatabox.units_this_month(),
                            "cap": config.AERODATABOX_MAX_UNITS, "via": config.AERODATABOX_VIA},
            "hsp": {"configured": hsp.configured(), "calls": db.get_usage("hsp")["calls"]},
            "ldb": {"configured": ldb.configured(), "calls": db.get_usage("ldb")["calls"]},
            "rfi": {"configured": rfi.configured(), "calls": db.get_usage("rfi")["calls"]},
            "tfl": {"configured": True, "app_key": bool(config.TFL_APP_KEY), "calls": db.get_usage("tfl")["calls"]},
            "transitous": {"configured": transitous.configured(), "calls": db.get_usage("transitous")["calls"]},
            "ntfy": {"configured": ntfy.configured(), "topic": config.NTFY_TOPIC, "calls": db.get_usage("ntfy")["calls"]},
        },
    }


@app.get("/api/settings")
def get_settings():
    return {"settings": db.get_settings(), "places": routing.places()}


class SettingsIn(BaseModel):
    values: dict


@app.put("/api/settings")
def put_settings(body: SettingsIn):
    clean = {}
    for k, v in body.values.items():
        if k not in db.DEFAULT_SETTINGS:
            continue
        default = db.DEFAULT_SETTINGS[k]
        if isinstance(default, bool):
            clean[k] = bool(v)
        elif isinstance(default, int):
            clean[k] = int(v)
        elif isinstance(default, list):
            clean[k] = [str(x).strip()[:60] for x in v if str(x).strip()][:20]
        elif isinstance(default, dict):
            clean[k] = {"name": str(v.get("name", ""))[:80], "lat": float(v["lat"]), "lon": float(v["lon"])}
        else:
            clean[k] = str(v)[:40]
    return {"settings": db.put_settings(clean)}


class PlaceIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    is_home: bool = False


@app.post("/api/places")
def add_place(p: PlaceIn):
    if p.is_home:
        db.execute("UPDATE places SET is_home=0")
    pid = db.execute("INSERT INTO places(name, lat, lon, is_home, created_at) VALUES(?,?,?,?,?)",
                     (p.name.strip(), p.lat, p.lon, int(p.is_home), iso(now_utc())))
    return {"id": pid, "places": routing.places()}


@app.put("/api/places/{pid}")
def edit_place(pid: int, p: PlaceIn):
    if p.is_home:
        db.execute("UPDATE places SET is_home=0")
    db.execute("UPDATE places SET name=?, lat=?, lon=?, is_home=? WHERE id=?", (p.name.strip(), p.lat, p.lon, int(p.is_home), pid))
    return {"places": routing.places()}


@app.delete("/api/places/{pid}")
def delete_place(pid: int):
    db.execute("DELETE FROM places WHERE id=?", (pid,))
    return {"places": routing.places()}


POSTCODE = re.compile(r"^[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}$", re.I)


@app.get("/api/search/places")
async def search_places(q: str = Query(min_length=2, max_length=120)):
    out = []
    if POSTCODE.match(q.strip()):
        try:
            resp = await request("postcodes", "GET", f"https://api.postcodes.io/postcodes/{q.strip().replace(' ', '')}")
            r = resp.json().get("result") or {}
            if r.get("latitude") is not None:
                out.append({"name": r.get("postcode"), "area": r.get("admin_district"), "lat": r["latitude"], "lon": r["longitude"],
                            "type": "POSTCODE"})
        except ProviderError:
            pass
    if transitous.configured():
        try:
            out += await transitous.geocode(q, limit=6)
        except ProviderError as exc:
            if not out:
                raise HTTPException(502, f"Search failed: {exc.message}")
    for s in refdata.search_stations(q, 3):
        out.append({"name": f"{s['name']} station", "area": s["crs"], "lat": s["lat"], "lon": s["lon"], "type": "STATION"})
    return {"results": out[:10], "geocoder": transitous.configured()}


@app.get("/api/search/stations")
def search_stations(q: str = Query(min_length=1, max_length=60)):
    return {"results": refdata.search_stations(q)}


@app.get("/api/search/it-stations")
async def search_it_stations(q: str = Query(min_length=2, max_length=60)):
    if not transitous.configured():
        return {"results": []}
    try:
        return {"results": await italy.search_stations(q)}
    except ProviderError:
        return {"results": []}


@app.get("/api/search/airports")
def search_airports(q: str = Query(min_length=2, max_length=60)):
    return {"results": refdata.search_airports(q)}


# ---------------------------------------------------------------- lookups

class FlightLookup(BaseModel):
    number: str = Field(min_length=3, max_length=10)
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")


@app.post("/api/lookup/flight")
async def lookup_flight(body: FlightLookup):
    res = await lookup.lookup_flight(body.number, body.date)
    if not res.get("candidates") and not refdata.flight_key(body.number):
        res["error"] = itinerary.booking_hint(body.number, db.list_trips()) or res.get("error")
    return res


class TrainLookup(BaseModel):
    number: str = Field(min_length=1, max_length=8)
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    from_id: str | None = Field(default=None, max_length=80)
    from_name: str | None = Field(default=None, max_length=80)


@app.post("/api/lookup/it-train")
async def lookup_it_train(body: TrainLookup):
    return await lookup.lookup_it_train(body.number, body.date, body.from_id, body.from_name)


class BookingText(BaseModel):
    text: str = Field(min_length=1, max_length=100_000)


@app.post("/api/parse/booking")
def parse_booking(body: BookingText):
    """Find flight numbers, dates and the booking reference in a pasted confirmation email."""
    return booking.parse_booking_text(body.text)


MAX_PASS_BYTES = 15 * 1024 * 1024


@app.post("/api/parse/boarding-pass")
async def parse_boarding_pass(req: Request):
    """Body: the raw image or PDF. Reads the barcode on the pass (decoded here, on your Pi)."""
    data = await req.body()
    if not data:
        raise HTTPException(400, "No file received")
    if len(data) > MAX_PASS_BYTES:
        raise HTTPException(413, "That file is too big (15 MB max)")
    return await asyncio.to_thread(booking.read_boarding_pass, data, req.headers.get("content-type"))


# ---------------------------------------------------------------- trips

class Stay(BaseModel):
    name: str = Field(max_length=120)
    lat: float
    lon: float


class ItStop(BaseModel):
    name: str = Field(max_length=80)
    code: str | None = Field(default=None, max_length=80)
    lat: float | None = None
    lon: float | None = None
    arr: str | None = Field(default=None, max_length=40)
    dep: str | None = Field(default=None, max_length=40)


class TripIn(BaseModel):
    kind: Literal["flight", "uk_rail", "it_rail"]
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    number: str | None = Field(default=None, max_length=12)
    candidate: dict | None = None
    dep: str | None = Field(default=None, max_length=8)
    arr: str | None = Field(default=None, max_length=8)
    dep_time: str | None = Field(default=None, max_length=5)
    arr_time: str | None = Field(default=None, max_length=5)
    origin_code: str | None = Field(default=None, max_length=12)
    origin_name: str | None = Field(default=None, max_length=80)
    dep_name: str | None = Field(default=None, max_length=80)
    arr_name: str | None = Field(default=None, max_length=80)
    dep_code: str | None = Field(default=None, max_length=80)
    arr_code: str | None = Field(default=None, max_length=80)
    trip_id: str | None = Field(default=None, max_length=200)
    stops: list[ItStop] | None = Field(default=None, max_length=150)
    operator: str | None = Field(default=None, max_length=40)
    booking_ref: str | None = Field(default=None, max_length=40)
    seat: str | None = Field(default=None, max_length=20)
    notes: str | None = Field(default=None, max_length=2000)
    stay: Stay | None = None
    checklist: list[dict] | None = None


CANDIDATE_FIELDS = {"kind", "code", "airline_icao", "operator", "sched_dep", "sched_arr", "local_date"} | {
    f"{p}_{f}" for p in ("dep", "arr") for f in ("code", "name", "city", "country", "lat", "lon", "tz")}


def _clean_checklist(items) -> list[dict]:
    out = []
    for it in items or []:
        text = str((it or {}).get("text", "")).strip()[:60]
        if text:
            out.append({"text": text, "done": bool(it.get("done"))})
    return out[:30]


async def _build_trip(body: TripIn) -> dict:
    if body.kind == "flight":
        if body.candidate:
            trip = {k: v for k, v in body.candidate.items() if k in CANDIDATE_FIELDS}
            trip["kind"] = "flight"
            if not parse_dt(trip.get("sched_dep")):
                raise ValueError("Chosen flight has no departure time.")
        else:
            if not (body.number and body.dep and body.arr and body.dep_time):
                raise ValueError("Flight number, from, to and departure time are needed.")
            if not refdata.flight_key(body.number):
                raise ValueError(itinerary.booking_hint(body.number, db.list_trips())
                                 or "That doesn't look like a flight number (e.g. FR8346, BA2490).")
            trip = lookup.manual_flight(body.number, body.date, body.dep, body.arr, body.dep_time, body.arr_time)
    elif body.kind == "uk_rail":
        if not (body.dep and body.arr and body.dep_time):
            raise ValueError("From, to and departure time are needed.")
        trip = lookup.uk_train(body.dep, body.arr, body.date, body.dep_time, body.arr_time)
    else:
        if not (body.number and body.dep_name and body.arr_name and body.dep_time):
            raise ValueError("Train number, your stations and departure time are needed.")
        trip = await lookup.it_train(body.number, body.date, body.dep_name, body.arr_name, body.dep_time, body.arr_time,
                                     body.dep_code, body.arr_code, body.trip_id,
                                     [x.model_dump() for x in body.stops] if body.stops else None, body.operator)
    trip.update({"booking_ref": body.booking_ref, "seat": body.seat, "notes": body.notes})
    if body.stay:
        trip.update({"stay_name": body.stay.name, "stay_lat": body.stay.lat, "stay_lon": body.stay.lon})
    settings = db.get_settings()
    trip["checklist"] = _clean_checklist(body.checklist) if body.checklist is not None else \
        lookup.default_checklist(trip["kind"], settings)
    trip.setdefault("options", {})
    return trip


async def _after_save(trip_id: int) -> dict:
    trip = db.get_trip(trip_id)
    try:
        await asyncio.wait_for(reminders.compute_leave(trip), timeout=20)
    except (asyncio.TimeoutError, ProviderError):
        pass
    trip = db.get_trip(trip_id)
    reminders.sync_auto(trip)
    return trip


def _trip_out(trip: dict, full: bool = False) -> dict:
    out = dict(trip)
    now = now_utc()
    lv = live.get_cached(trip["id"])
    out["state"] = "past" if live.arrival(trip, lv) < now - timedelta(hours=1) else \
        ("live" if live.window(trip, now, lv)[0] else "upcoming")
    out["verdict"] = (trip.get("options") or {}).get("verdict")
    out["live"] = lv if out["state"] != "upcoming" else None
    nxt = db.row("SELECT kind, title, due FROM reminders WHERE trip_id=? AND status='pending' AND enabled=1 "
                 "ORDER BY due LIMIT 1", (trip["id"],))
    out["next_reminder"] = nxt
    out["photo"] = photos.cached_for_trip(trip)
    out["track_url"] = track_url(trip, out["live"])
    if full:
        legs = itinerary.legs_of(trip, db.list_trips())
        out["booking_legs"] = [
            {k: t.get(k) for k in ("id", "kind", "code", "dep_code", "arr_code", "dep_name", "arr_name", "arr_city",
                                   "sched_dep", "dep_tz", "sched_arr", "arr_tz")}
            for t in legs if t["id"] != trip["id"]]
        out["booking_issues"] = itinerary.issues(legs)
        out["connection"] = itinerary.connections(trip, legs)
        out["reminders"] = db.rows("SELECT * FROM reminders WHERE trip_id=? ORDER BY due", (trip["id"],))
        for r in out["reminders"]:
            if r["auto"]:
                r["title"] = reminders.render(r, trip)["title"]
    return out


booking_key = itinerary.booking_key


def track_url(trip: dict, lv: dict | None) -> str | None:
    """Where to follow the trip live outside the app: FlightAware for flights, a station board for trains."""
    if trip["kind"] == "flight":
        if lv and lv.get("fa_id"):
            return f"https://www.flightaware.com/live/flight/id/{quote(lv['fa_id'], safe='')}"
        ident = refdata.flightaware_ident(trip.get("code") or "", trip.get("airline_icao"))
        return f"https://www.flightaware.com/live/flight/{quote(ident, safe='')}" if ident else None
    if trip["kind"] == "uk_rail" and trip.get("dep_code"):
        return f"https://traintimes.org.uk/live/{quote(trip['dep_code'].lower(), safe='')}"
    if trip["kind"] == "it_rail":  # the station screen: where you get on, then where you get off
        left = bool(lv and lv.get("dep_act"))
        p = rfi.place_cached(trip.get("arr_name") if left else trip.get("dep_name"))
        return rfi.monitor_url(p[0], arrivals=left) if p else None
    return None


@app.get("/api/trips/{tid}/map")
async def trip_map(tid: int):
    """The flight on a map: route, and the plane where FlightAware last saw it (or where the timetable puts it)."""
    trip = db.get_trip(tid)
    if not trip:
        raise HTTPException(404, "Trip not found")
    if trip["kind"] != "flight" or None in (trip.get("dep_lat"), trip.get("arr_lat")):
        return {"map": None}
    lv = live.get_cached(tid) or {}
    origin, dest = (trip["dep_lat"], trip["dep_lon"]), (trip["arr_lat"], trip["arr_lon"])
    airborne = bool(lv.get("dep_act")) and not lv.get("arr_act") and not lv.get("cancelled")
    pos, estimated, error = None, False, None
    if airborne and lv.get("fa_id") and flightaware.configured():
        ck = f"fa-pos-{lv['fa_id']}"
        pos = db.cache_get(ck, max_age_s=180)  # at most one $0.01 lookup every 3 minutes
        if pos is None:
            try:
                pos = await flightaware.position(lv["fa_id"])
                db.cache_put(ck, pos or {})
            except ProviderError as exc:
                error = exc.message
        pos = pos or None
    if airborne and not pos:
        took_off = parse_dt(lv.get("dep_act"))
        lands = parse_dt(lv.get("arr_est") or lv.get("arr_sched") or trip.get("sched_arr"))
        if took_off and lands and lands > took_off:
            frac = (now_utc() - took_off) / (lands - took_off)
            lat, lon = livemap.along(origin, dest, max(0.0, min(0.97, frac)))
            pos, estimated = {"lat": lat, "lon": lon}, True
    plane = (pos["lat"], pos["lon"]) if pos else (dest if lv.get("arr_act") else None)
    total = haversine_km(*origin, *dest) or 1
    progress = 1.0 if lv.get("arr_act") else (min(1.0, haversine_km(*origin, *plane) / total) if pos else 0.0)
    if pos and pos.get("heading") is None:
        nxt = livemap.along(plane, dest, 0.05)
        pos["heading"] = round(math.degrees(math.atan2(nxt[1] - plane[1], nxt[0] - plane[0])) % 360)
    return {"map": livemap.render(origin, dest, plane), "airborne": airborne, "landed": bool(lv.get("arr_act")),
            "position": pos, "estimated": estimated, "error": error, "progress": round(progress, 3),
            "km_total": round(total), "track_url": track_url(trip, lv)}


@app.get("/api/trips/{tid}/photo")
async def trip_photo(tid: int):
    trip = db.get_trip(tid)
    if not trip:
        raise HTTPException(404, "Trip not found")
    try:
        return {"photo": await asyncio.wait_for(photos.for_trip(trip), timeout=30)}
    except asyncio.TimeoutError:
        return {"photo": None}


@app.get("/api/photos/{name}")
def photo_file(name: str):
    if not re.fullmatch(r"[a-z0-9-]{1,80}\.jpg", name) or not (photos.photo_dir() / name).is_file():
        raise HTTPException(404, "No such photo")
    return FileResponse(photos.photo_dir() / name, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.get("/api/trips")
def list_trips():
    return {"trips": [_trip_out(t) for t in db.list_trips()]}


@app.post("/api/trips")
async def create_trip(body: TripIn):
    trip = await _build_trip(body)
    tid = db.save_trip(trip)
    trip = await _after_save(tid)
    return _trip_out(trip, full=True)


@app.get("/api/trips/{tid}")
def get_trip(tid: int):
    trip = db.get_trip(tid)
    if not trip:
        raise HTTPException(404, "Trip not found")
    return _trip_out(trip, full=True)


class TripPatch(BaseModel):
    number: str | None = Field(default=None, max_length=12)
    booking_ref: str | None = Field(default=None, max_length=40)
    seat: str | None = Field(default=None, max_length=20)
    notes: str | None = Field(default=None, max_length=2000)
    checklist: list[dict] | None = None
    stay: Stay | None = None
    clear_stay: bool = False
    live_alerts: bool | None = None
    date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    dep_time: str | None = Field(default=None, max_length=5)
    arr_time: str | None = Field(default=None, max_length=5)


@app.put("/api/trips/{tid}")
async def update_trip(tid: int, body: TripPatch):
    trip = db.get_trip(tid)
    if not trip:
        raise HTTPException(404, "Trip not found")
    patch: dict = {}
    for f in ("booking_ref", "seat", "notes"):
        if getattr(body, f) is not None:
            patch[f] = getattr(body, f).strip() or None
    if body.number is not None and trip["kind"] in ("flight", "it_rail"):
        if trip["kind"] == "flight":
            key = refdata.flight_key(body.number)
            if not key:
                raise ValueError(itinerary.booking_hint(body.number, db.list_trips())
                                 or "That doesn't look like a flight number (e.g. FR8346, BA2490).")
        else:
            key = italy.digits(body.number)
            if not key:
                raise ValueError("Enter the train number (e.g. 9580).")
        if key != trip.get("code"):
            patch["code"] = key
            db.merge_options(tid, {"verdict": None})
    if body.checklist is not None:
        patch["checklist"] = _clean_checklist(body.checklist)
    if body.stay:
        patch.update({"stay_name": body.stay.name, "stay_lat": body.stay.lat, "stay_lon": body.stay.lon})
    if body.clear_stay:
        patch.update({"stay_name": None, "stay_lat": None, "stay_lon": None})
    if body.live_alerts is not None:
        db.merge_options(tid, {"live_alerts": body.live_alerts})
    retime = body.date or body.dep_time or body.arr_time
    if retime:
        day = body.date or trip["local_date"]
        zone_d, zone_a = trip.get("dep_tz") or config.HOME_TZ, trip.get("arr_tz") or config.HOME_TZ
        dep_time = body.dep_time or parse_dt(trip["sched_dep"]).astimezone(tz(zone_d)).strftime("%H:%M")
        sched_dep = local_to_utc(day, dep_time, zone_d)
        patch.update({"local_date": day, "sched_dep": iso(sched_dep)})
        arr_time = body.arr_time or (parse_dt(trip["sched_arr"]).astimezone(tz(zone_a)).strftime("%H:%M")
                                     if trip.get("sched_arr") else None)
        if arr_time:
            sched_arr = local_to_utc(day, arr_time, zone_a)
            if sched_arr < sched_dep:
                sched_arr += timedelta(days=1)
            patch["sched_arr"] = iso(sched_arr)
        db.merge_options(tid, {"leave": None})
    if patch:
        db.save_trip(patch, tid)
    if retime:
        trip = await _after_save(tid)
    else:
        trip = db.get_trip(tid)
        reminders.sync_auto(trip)
    return _trip_out(trip, full=True)


@app.delete("/api/trips/{tid}")
def delete_trip(tid: int):
    db.delete_trip(tid)
    return {"ok": True}


@app.get("/api/trips/{tid}/stats")
async def trip_stats(tid: int, refresh: bool = False):
    trip = db.get_trip(tid)
    if not trip:
        raise HTTPException(404, "Trip not found")
    st = await stats.trip_stats(trip, refresh=refresh)
    p = st.get("primary") or {}
    db.merge_options(tid, {"verdict": {**st["verdict"], "on_time_pct": p.get("on_time_pct"), "median": p.get("median"),
                                       "n": p.get("n"), "limit": p.get("on_time_limit")}})
    return st


@app.get("/api/trips/{tid}/live")
async def trip_live(tid: int, refresh: bool = False):
    trip = db.get_trip(tid)
    if not trip:
        raise HTTPException(404, "Trip not found")
    if refresh:
        await scheduler.poll_live(force_trip=tid)
    lv = live.get_cached(tid)
    inside, cadence = live.window(trip, lv=lv)
    return {"live": lv, "in_window": inside, "cadence_s": cadence}


@app.get("/api/trips/{tid}/routes")
async def trip_routes(tid: int, refresh: bool = False):
    trip = db.get_trip(tid)
    if not trip:
        raise HTTPException(404, "Trip not found")
    stale = reminders.leave_stale(trip) and db.cache_get(f"leave-retry-{tid}", max_age_s=3600) is None
    if (refresh or stale) and parse_dt(trip["sched_dep"]) > now_utc():
        # The refresh button, or a time to leave from older code or an old timetable: work it out again.
        if stale:
            db.cache_put(f"leave-retry-{tid}", True)
        try:
            await asyncio.wait_for(reminders.compute_leave(trip, refresh=True), timeout=20)
        except (asyncio.TimeoutError, ProviderError):
            pass
        trip = db.get_trip(tid)
        reminders.sync_auto(trip)
    conn = itinerary.connections(trip, itinerary.legs_of(trip, db.list_trips()))
    if conn["after"]:
        onward = {"from": trip.get("arr_name") or trip.get("arr_code"), "routes": [], "note": None,
                  "connection": conn["after"]}
    else:
        onward = await routing.ways_from_arrival(trip, refresh=refresh, live=live.get_cached(tid))
    # Where to head for at the start: the airport's own station or stop (not its runway reference point), or the station.
    departure = None
    if trip.get("dep_lat") is not None and trip.get("dep_lon") is not None:
        lat, lon = trip["dep_lat"], trip["dep_lon"]
        if trip["kind"] == "flight":
            lat, lon = await routing.airport_access(trip.get("dep_code"), lat, lon)
        departure = {"name": trip.get("dep_name") or trip.get("dep_code"), "lat": lat, "lon": lon}
    tix = tickets.for_trip(trip, onward.get("routes")) if not conn["after"] else None
    return {"onward": onward, "leave": (trip.get("options") or {}).get("leave"), "departure": departure,
            "tickets": tix,
            "attribution": {"tfl": "Powered by TfL Open Data", "transitous": "https://transitous.org/sources/",
                            "osm": "© OpenStreetMap contributors"}}


class ReminderIn(BaseModel):
    text: str = Field(min_length=1, max_length=200)
    due_local: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")
    offset_min: int | None = Field(default=None, ge=-60 * 24 * 14, le=60 * 24)


@app.post("/api/trips/{tid}/reminders")
def add_reminder(tid: int, body: ReminderIn):
    trip = db.get_trip(tid)
    if not trip:
        raise HTTPException(404, "Trip not found")
    if body.due_local:
        due = datetime.fromisoformat(body.due_local).replace(tzinfo=tz(trip.get("dep_tz") or config.HOME_TZ))
    elif body.offset_min is not None:
        due = parse_dt(trip["sched_dep"]) + timedelta(minutes=body.offset_min)
    else:
        raise ValueError("Give a time or an offset.")
    if due <= now_utc():
        raise ValueError("That time has already passed.")
    reminders.add_custom(tid, body.text, due.astimezone(parse_dt(trip["sched_dep"]).tzinfo))
    return _trip_out(db.get_trip(tid), full=True)


class ReminderPatch(BaseModel):
    enabled: bool


@app.put("/api/reminders/{rid}")
def toggle_reminder(rid: int, body: ReminderPatch):
    if not db.execute("UPDATE reminders SET enabled=? WHERE id=?", (int(body.enabled), rid)):
        raise HTTPException(404, "Reminder not found")
    return {"ok": True}


@app.delete("/api/reminders/{rid}")
def delete_reminder(rid: int):
    if not db.execute("DELETE FROM reminders WHERE id=? AND auto=0", (rid,)):
        raise HTTPException(404, "Reminder not found")
    return {"ok": True}


@app.post("/api/notify/test")
async def notify_test():
    await ntfy.send("Puntuale is connected 🛂", "Reminders and live alerts will arrive here.", ["white_check_mark"], 3,
                    f"{config.CLICK_URL}/" if config.CLICK_URL else None)
    return {"ok": True, "topic": config.NTFY_TOPIC}


# ---------------------------------------------------------------- your data

@app.get("/api/export")
def export(download: bool = False):
    data = {
        "exported_at": iso(now_utc()), "version": config.VERSION,
        "settings": db.get_settings(), "places": routing.places(), "trips": db.list_trips(),
        "reminders": db.rows("SELECT * FROM reminders"),
        "observations": db.rows("SELECT * FROM observations ORDER BY service_date DESC"),
    }
    if not download:
        return data
    name = f"puntuale-export-{now_utc().date().isoformat()}.json"
    return JSONResponse(data, headers={"Content-Disposition": f'attachment; filename="{name}"'})


class Wipe(BaseModel):
    confirm: str


@app.post("/api/wipe")
def wipe(body: Wipe):
    if body.confirm != "DELETE":
        raise ValueError('Type DELETE to confirm.')
    for t in ("reminders", "live", "trips", "places", "observations", "cache", "settings", "usage"):
        db.execute(f"DELETE FROM {t}")
    photos.wipe()  # they'd still say where you went
    return {"ok": True}


# ---------------------------------------------------------------- raw provider output, for debugging parsers

@app.get("/api/debug/{provider}")
async def debug(provider: str, req: Request):
    q = dict(req.query_params)
    if provider == "flightaware":
        return {"flights": await flightaware.flights(q["ident"])}
    if provider == "aerodatabox":
        if q.get("delays"):
            return await aerodatabox.delay_stats(q["number"]) or {}
        base, headers = aerodatabox._endpoint()
        resp = await request_raw("aerodatabox", f"{base}/flights/number/{q['number']}/{q['date']}", headers,
                                 aerodatabox.STATUS_UNITS)
        return resp
    if provider == "hsp":
        m = await hsp.service_metrics(q["from"], q["to"], q["from_time"], q["to_time"], q["from_date"], q["to_date"],
                                      q.get("days", "WEEKDAY"))
        return m
    if provider == "hsp-details":
        return await hsp.service_details(q["rid"])
    if provider == "ldb":
        return await ldb.board(q["crs"], q.get("to"))
    if provider == "rfi":
        p = await rfi.place(q["station"])
        if not p:
            raise HTTPException(404, "station not in RFI's list")
        rows = await rfi.board(p[0], q.get("arrivals") in ("1", "true"))
        if q.get("number"):
            rows = [r for r in [rfi.find(rows, q["number"])] if r]
        return {"place": p, "rows": rows}
    if provider == "it-train":
        return await lookup.lookup_it_train(q["number"], q["date"], q.get("from_id"), q.get("from"))
    if provider == "tfl":
        f, t = q["from"].split(","), q["to"].split(",")
        return {"journeys": await tfl.journeys(f[0], f[1], t[0], t[1], now_utc())}
    if provider == "transitous":
        async def point(v: str):
            if len(v) == 3 and v.isalpha():  # an airport code: route from its station, as trips do
                ap = refdata.airport(v)
                if not ap:
                    raise HTTPException(400, f"unknown airport {v}")
                return await routing.airport_access(v, ap["lat"], ap["lon"])
            a, b = v.split(",")
            return float(a), float(b)
        f, t = await point(q["from"]), await point(q["to"])
        return {"from": f, "to": t, "itineraries": await transitous.plan(f[0], f[1], t[0], t[1], now_utc())}
    raise HTTPException(404, "unknown provider")


async def request_raw(provider: str, url: str, headers: dict, units: int = 1):
    resp = await request(provider, "GET", url, headers=headers)
    db.add_usage(provider, units, 0)
    return resp.json() if resp.content.strip() else {}


# ---------------------------------------------------------------- the app itself

@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    return FileResponse(STATIC / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


app.mount("/", StaticFiles(directory=STATIC), name="static")
