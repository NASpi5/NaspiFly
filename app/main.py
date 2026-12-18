"""NaspiFly: a private trip companion. FastAPI backend + static PWA, one container, data in SQLite."""
from __future__ import annotations

import asyncio
import logging
import mimetypes
import re
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import (archive, booking, config, db, explain, italy, itinerary, live, livemap, lookup, photos, refdata, reminders,
               routing, scheduler, stats, tickets, usage, wrapped)
from .providers import adsb, aerodatabox, flightaware, hsp, kit, ldb, metar, ntfy, rfi, transitous
from .providers.http import ProviderError, aclose, json_body, request
from .util import haversine_km, iso, local_span, now_utc, parse_dt, parse_hhmm, tz

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # at INFO it logs every request URL: keys, places, flights
log = logging.getLogger("puntuale")
STATIC = Path(__file__).resolve().parent.parent / "static"
mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("font/woff2", ".woff2")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.connect()
    task = asyncio.create_task(scheduler.run_forever()) if config.SCHEDULER_ENABLED else None
    log.info("NaspiFly %s started", config.VERSION)
    yield
    if task:
        task.cancel()
    await aclose()


app = FastAPI(title="NaspiFly", version=config.VERSION, lifespan=lifespan, docs_url=None, redoc_url=None)
# Compressed answers: the map's land and borders shrink from 270 KB to under 100 KB, which matters on plane Wi-Fi.
app.add_middleware(GZipMiddleware, minimum_size=1024)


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
async def value_error(request: Request, exc: ValueError):
    log.warning("400 for %s: %s", request.url.path, exc)
    return JSONResponse({"detail": str(exc)}, status_code=400)


# ---------------------------------------------------------------- config & settings

@app.get("/api/health")
def health():
    return {"ok": True, "version": config.VERSION, "time": iso(now_utc())}


@app.get("/api/config")
def get_config():
    try:
        rep = usage.report()
        warn = usage.warnings(rep)
        status = {p["key"]: p["status"] for p in rep["providers"]}
    except Exception:  # noqa: BLE001 - the app must open whatever the usage page's numbers do
        log.exception("usage report failed")
        warn, status = [], {}
    return {
        "version": config.VERSION, "home_tz": config.HOME_TZ,
        "photos": config.DESTINATION_PHOTOS,
        "providers": {
            "flightaware": {"configured": flightaware.configured(), "spend": flightaware.spend_this_month(),
                            "budget": usage.fa_budget(), "status": status.get("flightaware")},
            "aerodatabox": {"configured": aerodatabox.configured(), "units": aerodatabox.units_this_month(),
                            "cap": usage.adb_cap(), "via": config.AERODATABOX_VIA, "status": status.get("aerodatabox")},
            "hsp": {"configured": hsp.configured(), "calls": db.get_usage("hsp")["calls"]},
            "ldb": {"configured": ldb.configured(), "calls": db.get_usage("ldb")["calls"]},
            "rfi": {"configured": rfi.configured(), "calls": db.get_usage("rfi")["calls"]},
            "tfl": {"configured": True, "app_key": bool(config.TFL_APP_KEY), "calls": db.get_usage("tfl")["calls"]},
            "transitous": {"configured": transitous.configured(), "calls": db.get_usage("transitous")["calls"]},
            "ntfy": {"configured": ntfy.configured(), "topic": config.NTFY_TOPIC, "calls": db.get_usage("ntfy")["calls"]},
            "kit": {"configured": kit.configured()},
        },
        "usage_warn": warn,  # paid sources near or at a limit, for the nudge at home
    }


@app.get("/api/usage")
def get_usage():
    """Every data source: what it's for, what it costs, how much of it this month and today, the limits."""
    return usage.report()


class LimitsIn(BaseModel):
    flightaware_budget_usd: float | None = Field(default=None, ge=0, le=1000)
    aerodatabox_max_units: int | None = Field(default=None, ge=0, le=1_000_000)
    pause: dict[Literal["flightaware", "aerodatabox"], bool] | None = None  # a change: {"flightaware": true}
    reset: list[Literal["flightaware_budget_usd", "aerodatabox_max_units"]] = []
    recheck: list[Literal["flightaware", "aerodatabox"]] = []  # forget what the provider said, ask it again


@app.put("/api/usage/limits")
def put_limits(body: LimitsIn):
    """Lower limits for the paid sources than the .env ceiling, or a pause. Above the ceiling is refused."""
    values = body.model_dump(exclude={"reset"})
    if not values.get("recheck"):
        values.pop("recheck", None)
    values = {k: v for k, v in values.items() if v is not None}  # absent or null: unchanged
    for k in body.reset:
        values[k] = None  # back to the .env ceiling
    usage.set_limits(values)
    return usage.report()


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
        else:  # night_before_time
            clean[k] = time(*parse_hhmm(str(v))).strftime("%H:%M")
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
            db.add_usage("postcodes", 1)
            r = json_body("postcodes", resp).get("result") or {}
            if r.get("latitude") is not None:
                out.append({"name": r.get("postcode"), "area": r.get("admin_district"), "lat": r["latitude"], "lon": r["longitude"],
                            "type": "POSTCODE"})
        except ProviderError as exc:
            log.warning("postcode lookup failed: %s", exc.message)
    stations = [{"name": f"{s['name']} station", "area": s["crs"], "lat": s["lat"], "lon": s["lon"], "type": "STATION"}
                for s in refdata.search_stations(q, 3)]
    if transitous.configured():
        try:
            out += await transitous.geocode(q, limit=6)
        except ProviderError as exc:
            if not out and not stations:
                raise HTTPException(502, f"Search failed: {exc.message}")
            log.warning("place search without the geocoder: %s", exc.message)
    return {"results": (out + stations)[:10]}


@app.get("/api/search/stations")
def search_stations(q: str = Query(min_length=1, max_length=60)):
    return {"results": refdata.search_stations(q)}


@app.get("/api/search/it-stations")
async def search_it_stations(q: str = Query(min_length=2, max_length=60)):
    if not transitous.configured():
        return {"results": []}
    return {"results": await italy.search_stations(q)}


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
    data = bytearray()
    async for chunk in req.stream():
        data += chunk
        if len(data) > MAX_PASS_BYTES:
            raise HTTPException(413, "That file is too big (15 MB max)")
    if not data:
        raise HTTPException(400, "No file received")
    return await asyncio.to_thread(booking.read_boarding_pass, bytes(data), req.headers.get("content-type"))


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
    except asyncio.TimeoutError:
        log.warning("no time to leave for trip %s: routing took over 20 s", trip_id)
    trip = db.get_trip(trip_id)
    reminders.sync_auto(trip)
    return trip


def _joined() -> dict[int, int]:
    return itinerary.connected_from(db.list_trips())


def _rejoined(was: dict[int, int]) -> set[int]:
    """The legs whose connection changed since `was` (an edit): each now connects from another leg, or no longer."""
    now = _joined()
    return {i for i in was.keys() | now.keys() if was.get(i) != now.get(i)}


async def _settle_leave(ids: set[int]) -> None:
    """Legs whose connection may have changed with an edit: a time to leave home where one is now needed, none where
    you'll already be at the airport or station."""
    everything = db.list_trips()
    links = itinerary.Links(everything)
    for t in everything:
        if t["id"] not in ids or parse_dt(t["sched_dep"]) <= now_utc():
            continue
        joined = t["id"] in links.prev
        if joined != bool((t.get("options") or {}).get("leave")):
            continue  # already right
        try:
            await asyncio.wait_for(reminders.compute_leave(t), timeout=20)
        except asyncio.TimeoutError:
            log.warning("no time to leave for trip %s: routing took over 20 s", t["id"])
        except Exception:
            log.exception("time to leave for trip %s", t["id"])
        if t := db.get_trip(t["id"]):
            reminders.sync_auto(t)


def _trip(tid: int) -> dict:
    trip = db.get_trip(tid)
    if not trip:
        raise HTTPException(404, "Trip not found")
    return trip


def _trip_out(trip: dict, full: bool = False) -> dict:
    out = dict(trip)
    now = now_utc()
    lv = live.get_cached(trip["id"])
    out["state"] = "past" if live.arrival(trip, lv) < now - timedelta(hours=1) else \
        ("live" if live.window(trip, now, lv)[0] else "upcoming")
    out["verdict"] = (trip.get("options") or {}).get("verdict")
    out["live"] = lv if out["state"] != "upcoming" else None
    out["photo"] = photos.cached_for_trip(trip)
    out["track_url"] = track_url(trip, out["live"])
    if full:
        everything = db.list_trips()
        legs = itinerary.legs_of(trip, everything)
        links = itinerary.Links(everything)
        out["booking_legs"] = [
            {**{k: t.get(k) for k in ("id", "kind", "code", "dep_code", "arr_code", "dep_name", "arr_name", "arr_city",
                                      "sched_dep", "dep_tz", "sched_arr", "arr_tz")}, "connects_from": links.prev.get(t["id"])}
            for t in legs if t["id"] != trip["id"]]
        out["booking_issues"] = itinerary.issues(legs, routing.places())
        out["connection"] = links.connections(trip)  # a separately booked connection counts too
        out["connects_from"] = (out["connection"]["before"] or {}).get("id")
        out["reminders"] = db.rows("SELECT * FROM reminders WHERE trip_id=? ORDER BY due", (trip["id"],))
        for r in out["reminders"]:
            if r["auto"]:
                r["title"] = reminders.render(r, trip)["title"]
    return out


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


def _airport_geo(trip: dict, side: str) -> dict | None:
    lat, lon = trip.get(f"{side}_lat"), trip.get(f"{side}_lon")
    if lat is None or lon is None:
        return None
    return {"code": trip.get(f"{side}_code"), "name": trip.get(f"{side}_name"), "city": trip.get(f"{side}_city"),
            "lat": lat, "lon": lon, "tz": trip.get(f"{side}_tz")}


async def _fa_position(fa_id: str) -> tuple[dict | None, str | None]:
    """FlightAware's paid position ($0.01), at most one every 3 minutes per flight."""
    ck = f"fa-pos-{fa_id}"
    pos = db.cache_get(ck, max_age_s=180)
    if pos is not None:
        if pos.get("_error"):
            return None, pos["_error"]
        return (dict(pos, source="flightaware") if pos else None), None
    try:
        pos = await flightaware.position(fa_id)
    except ProviderError as exc:
        db.cache_put(ck, {"_error": exc.message})  # tried again in 3 minutes, not by every map and pulse meanwhile
        return None, exc.message
    db.cache_put(ck, pos or {})
    return (dict(pos, source="flightaware") if pos else None), None


def _estimate(a: tuple, b: tuple, off, on) -> dict | None:
    """Where a plane should be, from when it took off and when it is due to land (no radar)."""
    if not (off and on and on > off):
        return None
    frac = (now_utc() - off) / (on - off)
    lat, lon = livemap.along(a, b, max(0.0, min(0.98, frac)))
    return {"lat": round(lat, 4), "lon": round(lon, 4), "heading": livemap.bearing((lat, lon), b), "source": "estimate",
            "estimated": True}


async def _positions(trip: dict, lv: dict) -> dict:
    """Your plane now: in the air on your flight, or before take-off wherever it is (often flying in to collect
    you). Every free ADS-B feed first, FlightAware's paid position only while it is airborne, else an estimate."""
    origin, dest = (trip["dep_lat"], trip["dep_lon"]), (trip["arr_lat"], trip["arr_lon"])
    left = bool(lv.get("dep_act")) and not lv.get("arr_act") and not lv.get("cancelled")
    airborne = left and explain.took_off(lv)
    before = not lv.get("dep_act") and not lv.get("arr_act") and not lv.get("cancelled")
    inb = lv.get("inbound") or {}
    coming = before and explain.inbound_coming(trip, inb)
    inbound_flying = coming and bool(inb.get("dep_act")) and not inb.get("arr_act")
    out: dict = {"plane": None, "inbound_plane": None, "error": None}
    reg = lv.get("registration")
    if coming:
        # Before take-off the map shows the flight bringing your plane: look for the aircraft that flight names
        # (FlightAware may not have put one on yours yet, or it swapped them).
        reg = inb.get("registration") or reg
    elif before and inb:
        # The flight that was to bring it isn't coming: its aircraft isn't yours. Only a different one, if named, is.
        reg = reg if reg and inb.get("registration") and reg != inb["registration"] else None
    if (left or before) and reg and adsb.configured():
        try:
            seen = await adsb.position(reg)
        except ProviderError as exc:
            seen, out["error"] = None, exc.message
        if seen:
            out["plane" if left else "inbound_plane"] = seen
    if left and not out["plane"]:
        if airborne:
            if lv.get("fa_id") and flightaware.configured():
                out["plane"], err = await _fa_position(lv["fa_id"])
                out["error"] = out["error"] or err
            if not out["plane"]:
                # Take-off, not pushback: with only the gate time, allow for the taxi as the phone does.
                off = parse_dt(lv.get("dep_off")) or parse_dt(lv["dep_act"]) + timedelta(minutes=12)
                out["plane"] = _estimate(origin, dest, off, parse_dt(lv.get("arr_on_est") or lv.get("arr_est")
                                                                     or lv.get("arr_sched") or trip.get("sched_arr")))
        else:  # off the gate but not in the air (taxiing, queueing, de-icing): still at the airport
            out["plane"] = {"lat": origin[0], "lon": origin[1], "heading": livemap.bearing(origin, dest),
                            "source": "estimate", "estimated": True, "on_ground": True}
    if inbound_flying and not out["inbound_plane"] and inb.get("from_lat") is not None:
        if inb.get("fa_id") and flightaware.configured():
            out["inbound_plane"], err = await _fa_position(inb["fa_id"])
            out["error"] = out["error"] or err
        if not out["inbound_plane"]:
            out["inbound_plane"] = _estimate((inb["from_lat"], inb["from_lon"]), origin,
                                             parse_dt(inb.get("dep_off") or inb.get("dep_act")),
                                             parse_dt(inb.get("arr_on_est") or inb.get("arr_est")))
    for k in ("plane", "inbound_plane"):
        p = out[k]
        if p and p.get("heading") is None:
            p["heading"] = livemap.bearing((p["lat"], p["lon"]), dest if k == "plane" else origin)
    return out


INBOUND_KEYS = ("ident", "status", "from_code", "from_city", "from_lat", "from_lon", "from_tz", "dep_sched", "dep_est",
                "dep_act", "dep_off", "arr_sched", "arr_est", "arr_act", "arr_on_est", "arr_delay_now", "dep_delay_now",
                "cancelled", "registration")
# The same, in the order /pulse sends it: only what the map needs to draw it, say when it lands and name the plane
PULSE_INBOUND = ("ident", "from_code", "from_city", "from_lat", "from_lon", "from_tz", "dep_est", "dep_act", "dep_off",
                 "arr_est", "arr_on_est", "arr_act", "arr_delay_now", "registration")


def _inbound_out(trip: dict, lv: dict) -> dict | None:
    """The flight bringing your plane, for the map: before take-off, and only one that really is coming."""
    inb = lv.get("inbound") or {}
    if lv.get("dep_act") or lv.get("cancelled") or not explain.inbound_coming(trip, inb) or inb.get("from_lat") is None:
        return None
    return {k: inb.get(k) for k in INBOUND_KEYS}


@app.get("/api/trips/{tid}/map")
async def trip_map(tid: int):
    """The flight on a map: both airports, the plane where it is (before take-off too: flying in to collect you),
    and the flight bringing it. The phone draws it, from land and borders it keeps offline."""
    trip = _trip(tid)
    if trip["kind"] != "flight" or None in (trip.get("dep_lat"), trip.get("arr_lat")):
        return {"map": None}
    lv = live.get_cached(tid) or {}
    origin, dest = (trip["dep_lat"], trip["dep_lon"]), (trip["arr_lat"], trip["arr_lon"])
    airborne = bool(lv.get("dep_act")) and explain.took_off(lv) and not lv.get("arr_act") and not lv.get("cancelled")
    pos = await _positions(trip, lv) if lv.get("found") else {"plane": None, "inbound_plane": None, "error": None}
    plane_pos = pos["plane"]
    plane = (plane_pos["lat"], plane_pos["lon"]) if plane_pos else (dest if lv.get("arr_act") else None)
    total = haversine_km(*origin, *dest) or 1
    progress = 1.0 if lv.get("arr_act") else (min(1.0, haversine_km(*origin, *plane) / total) if plane_pos else 0.0)
    inbound = _inbound_out(trip, lv)
    times = {k: lv.get(k) for k in ("dep_sched", "dep_est", "dep_act", "dep_off", "dep_off_est", "arr_sched", "arr_est",
                                     "arr_act", "arr_on_est")}
    return {"map": livemap.render(origin, dest, plane), "airborne": airborne, "landed": bool(lv.get("arr_act")),
            "position": plane_pos, "estimated": bool(plane_pos and plane_pos.get("estimated")), "error": pos["error"],
            "progress": round(progress, 3), "km_total": round(total), "track_url": track_url(trip, lv),
            "dep": _airport_geo(trip, "dep"), "arr": _airport_geo(trip, "arr"), "times": times,
            "aircraft": {"type": lv.get("aircraft_type"), "registration": lv.get("registration")},
            "inbound": inbound, "inbound_position": pos["inbound_plane"], "fetched_at": lv.get("fetched_at")}


async def _explain(trip: dict, lv: dict | None) -> dict | None:
    """Why it is (or will be) late. Airport weather is read only on travel day, for flights."""
    if not lv or not lv.get("found"):
        return None
    weather = {}
    if trip["kind"] == "flight" and metar.configured() and not lv.get("arr_act"):
        codes = [lv.get("dep_icao") or (refdata.airport(trip.get("dep_code")) or {}).get("icao"),
                 lv.get("arr_icao") or (refdata.airport(trip.get("arr_code")) or {}).get("icao")]
        try:
            weather = await metar.latest([c for c in codes if c])
        except ProviderError as exc:
            log.info("airport weather: %s", exc.message)
    return explain.explain(trip, lv, weather)


@app.get("/api/trips/{tid}/pulse")
async def trip_pulse(tid: int, request: Request):
    """Everything the in-flight view needs, in a few hundred bytes, for slow or metered Wi-Fi (on a plane):
    status, times, the plane's position and the reason for a delay. Same answer again: 304 with no body.
    Before take-off it also brings the flight bringing your plane (j), so the map keeps showing it."""
    trip = _trip(tid)
    lv = live.get_cached(tid) or {}
    pos = {"plane": None, "inbound_plane": None}
    mapped = trip["kind"] == "flight" and trip.get("dep_lat") is not None and trip.get("arr_lat") is not None
    if mapped and lv.get("found"):
        pos = await _positions(trip, lv)
    why = await _explain(trip, lv)
    inb = _inbound_out(trip, lv) if mapped and lv.get("found") else None

    def p(x):  # the last item credits whoever saw it (adsb.lol, adsb.fi, flightaware), or "estimate"
        return [x["lat"], x["lon"], x.get("heading"), x.get("alt_ft"), x.get("speed_kt"), x.get("at"),
                1 if x.get("estimated") else 0, x.get("source")] if x else None

    body = {"s": lv.get("status"), "n": 1 if lv.get("found") else 0, "e": lv.get("error"), "c": 1 if lv.get("cancelled") else 0,
            "t": [lv.get(k) for k in ("dep_sched", "dep_est", "dep_act", "dep_off", "arr_sched", "arr_est", "arr_act", "arr_on_est")],
            "g": lv.get("gate"), "b": lv.get("baggage"), "p": p(pos["plane"]), "i": p(pos["inbound_plane"]),
            "j": [inb[k] for k in PULSE_INBOUND] if inb else None,
            "h": (why or {}).get("headline"), "r": [r["text"] for r in (why or {}).get("reasons", [])][:4],
            "f": lv.get("fetched_at")}
    import hashlib
    import json as _json
    raw = _json.dumps(body, separators=(",", ":"))
    etag = '"' + hashlib.sha1(raw.encode()).hexdigest()[:16] + '"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    return Response(raw, media_type="application/json", headers={"ETag": etag})


@app.get("/api/trips/{tid}/photo")
async def trip_photo(tid: int):
    trip = _trip(tid)
    try:
        return {"photo": await asyncio.wait_for(photos.for_trip(trip), timeout=30)}
    except asyncio.TimeoutError:
        log.warning("destination photo for trip %s took over 30 s", tid)
        return {"photo": None}


@app.get("/api/photos/{name}")
def photo_file(name: str):
    if not re.fullmatch(r"[a-z0-9-]{1,80}\.jpg", name) or not (photos.photo_dir() / name).is_file():
        raise HTTPException(404, "No such photo")
    return FileResponse(photos.photo_dir() / name, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.get("/api/trips")
def list_trips():
    trips = db.list_trips()
    joined = itinerary.connected_from(trips)  # the itinerary says "connection" only where there is one
    return {"trips": [{**_trip_out(t), "connects_from": joined.get(t["id"])} for t in trips]}


@app.post("/api/trips")
async def create_trip(body: TripIn, background: BackgroundTasks):
    trip = await _build_trip(body)
    was = _joined()
    tid = db.save_trip(trip)
    trip = await _after_save(tid)
    background.add_task(_settle_leave, _rejoined(was) - {tid})  # a leg that now connects from this one
    return _trip_out(trip, full=True)


@app.get("/api/trips/{tid}")
def get_trip(tid: int):
    trip = _trip(tid)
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
    kit_bags: list[str] | None = None


KIT_BAG = re.compile(r"^[a-z0-9]{1,16}$")


@app.put("/api/trips/{tid}")
async def update_trip(tid: int, body: TripPatch, background: BackgroundTasks):
    trip = _trip(tid)
    was = _joined()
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
            db.merge_options(tid, {"verdict": None, "it": None})  # the stops were the other train's
            airline = refdata.split_flight_number(key)[0] if trip["kind"] == "flight" else None
            if airline and not (trip.get("code") or "").startswith(airline):
                patch.update({"airline_icao": refdata.airlines().get(airline), "operator": None})
    if body.checklist is not None:
        patch["checklist"] = _clean_checklist(body.checklist)
    if body.stay:
        patch.update({"stay_name": body.stay.name, "stay_lat": body.stay.lat, "stay_lon": body.stay.lon})
    if body.clear_stay:
        patch.update({"stay_name": None, "stay_lat": None, "stay_lon": None})
    if body.live_alerts is not None:
        db.merge_options(tid, {"live_alerts": body.live_alerts})
    if body.kit_bags is not None:  # Kit's bags this trip takes; [] is none of them
        if len(body.kit_bags) > 8 or not all(isinstance(b, str) and KIT_BAG.match(b) for b in body.kit_bags):
            raise ValueError("Kit bags: up to 8, each named by its Kit id (like case1).")
        db.merge_options(tid, {"kit_bags": list(dict.fromkeys(body.kit_bags))})
    retime = body.date or body.dep_time or body.arr_time
    if retime:
        day = body.date or trip["local_date"]
        zone_d, zone_a = trip.get("dep_tz") or config.HOME_TZ, trip.get("arr_tz") or config.HOME_TZ
        dep_time = body.dep_time or parse_dt(trip["sched_dep"]).astimezone(tz(zone_d)).strftime("%H:%M")
        arr_time = body.arr_time or (parse_dt(trip["sched_arr"]).astimezone(tz(zone_a)).strftime("%H:%M")
                                     if trip.get("sched_arr") else None)
        sched_dep, sched_arr = local_span(day, dep_time, arr_time, zone_d, zone_a)
        moved = day != trip["local_date"] or iso(sched_dep) != trip["sched_dep"]
        patch.update({"local_date": day, "sched_dep": iso(sched_dep)})
        if sched_arr:
            patch["sched_arr"] = iso(sched_arr)
        db.merge_options(tid, {"leave": None, "leave_v": None, "it": None})  # stop times and the run's id were that day's
    if patch:
        db.save_trip(patch, tid)
    if retime:
        if moved:  # another run now: the old one's archive entry would stand in for it
            archive.retimed(tid)
        trip = await _after_save(tid)
    else:
        trip = db.get_trip(tid)
        reminders.sync_auto(trip)
    if retime or "booking_ref" in patch:  # it may connect with other legs now, or no longer
        background.add_task(_settle_leave, _rejoined(was) - ({tid} if retime else set()))
    return _trip_out(trip, full=True)


@app.delete("/api/trips/{tid}")
def delete_trip(tid: int, background: BackgroundTasks):
    was = _joined()
    archive.keep_deleted(tid)  # what you took stays in the archive
    db.delete_trip(tid)
    background.add_task(_settle_leave, _rejoined(was))  # a leg that connected from this one: you now leave home for it
    return {"ok": True}


@app.get("/api/trips/{tid}/stats")
async def trip_stats(tid: int, refresh: bool = False):
    trip = _trip(tid)
    st = await stats.trip_stats(trip, refresh=refresh)
    p = st.get("primary") or {}
    db.merge_options(tid, {"verdict": {**st["verdict"], "on_time_pct": p.get("on_time_pct"), "median": p.get("median"),
                                       "n": p.get("n"), "limit": p.get("on_time_limit")}})
    return st


@app.get("/api/trips/{tid}/live")
async def trip_live(tid: int, refresh: bool = False):
    trip = _trip(tid)
    if refresh:
        await scheduler.poll_live(force_trip=tid)
    lv = live.get_cached(tid)
    return {"live": lv, "in_window": live.window(trip, lv=lv)[0], "explain": await _explain(trip, lv)}


STAY_NEAR_KM = 100


def _stays_here(trip: dict, onward: dict) -> bool:
    """The stay saved on a leg you connect from is a night at the connection: near where you land, nearer than
    where the next leg takes you."""
    if trip.get("stay_lat") is None or trip.get("stay_lon") is None:
        return False
    here = haversine_km(trip["stay_lat"], trip["stay_lon"], trip.get("arr_lat"), trip.get("arr_lon"))
    there = haversine_km(trip["stay_lat"], trip["stay_lon"], onward.get("arr_lat"), onward.get("arr_lon"))
    return here < STAY_NEAR_KM and here < there


@app.get("/api/trips/{tid}/routes")
async def trip_routes(tid: int, refresh: bool = False):
    trip = _trip(tid)
    stale = reminders.leave_stale(trip) and db.cache_get(f"leave-retry-{tid}", max_age_s=3600) is None
    if (refresh or stale) and parse_dt(trip["sched_dep"]) > now_utc():
        # The refresh button, or a time to leave from older code or an old timetable: work it out again.
        if stale:
            db.cache_put(f"leave-retry-{tid}", True)
        try:
            await asyncio.wait_for(reminders.compute_leave(trip, refresh=True), timeout=20)
        except asyncio.TimeoutError:
            log.warning("no time to leave for trip %s: routing took over 20 s", tid)
        trip = db.get_trip(tid)
        reminders.sync_auto(trip)
    conn = itinerary.connections(trip, db.list_trips())
    if conn["after"]:
        # You change planes (or trains) here: no ways into town, home or to the centre; only where you said you'd
        # stay, for a night between the two (a stay near here, not the one where the journey ends).
        onward = {"from": trip.get("arr_name") or trip.get("arr_code"), "routes": [], "note": None}
        if _stays_here(trip, db.get_trip(conn["after"]["id"]) or {}):
            onward = await routing.ways_from_arrival(trip, refresh=refresh, live=live.get_cached(tid), only_stay=True)
        onward["connection"] = conn["after"]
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
            "tickets": tix}


class ReminderIn(BaseModel):
    text: str = Field(min_length=1, max_length=200)
    due_local: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")
    offset_min: int | None = Field(default=None, ge=-60 * 24 * 14, le=60 * 24)


@app.post("/api/trips/{tid}/reminders")
def add_reminder(tid: int, body: ReminderIn):
    trip = _trip(tid)
    if body.due_local:
        due = datetime.fromisoformat(body.due_local).replace(tzinfo=tz(trip.get("dep_tz") or config.HOME_TZ))
    elif body.offset_min is not None:
        due = parse_dt(trip["sched_dep"]) + timedelta(minutes=body.offset_min)
    else:
        raise ValueError("Give a time or an offset.")
    if due <= now_utc():
        raise ValueError("That time has already passed.")
    reminders.add_custom(tid, body.text, due)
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
    await ntfy.send("NaspiFly is connected 🛂", "Reminders and live alerts will arrive here.", ["white_check_mark"], 3,
                    f"{config.CLICK_URL}/" if config.CLICK_URL else None)
    return {"ok": True, "topic": config.NTFY_TOPIC}


# ---------------------------------------------------------------- Kit, the packing app on this Pi

@app.get("/api/kit")
async def kit_state():
    """Kit's bags and what's packed. Kit being down is said, never a failure: the trip's own list still works."""
    if not kit.configured():
        return {"configured": False, "pieces": [], "error": None}
    try:
        return {"configured": True, "pieces": await kit.pieces(), "error": None}
    except ProviderError as exc:
        log.info("Kit: %s", exc.message)
        return {"configured": True, "pieces": [], "error": exc.message}


class KitTick(BaseModel):
    packed: bool


@app.put("/api/kit/items/{item_id}")
async def kit_tick(item_id: str, body: KitTick):
    if not kit.configured():
        raise HTTPException(404, "Kit isn't set up (KIT_URL).")
    return {"item": await kit.set_packed(item_id, body.packed)}


# ---------------------------------------------------------------- archive and the year in travel

@app.get("/api/archive")
def archive_list(year: int | None = Query(default=None, ge=1900, le=2999)):
    archive.archive_finished()
    return {"trips": archive.list_rows(year), "years": archive.years()}


class ArchiveIn(BaseModel):
    date: str = Field(max_length=10)
    dep: str = Field(max_length=8)
    arr: str = Field(max_length=8)
    number: str | None = Field(default=None, max_length=12)
    dep_time: str | None = Field(default=None, max_length=5)
    arr_time: str | None = Field(default=None, max_length=5)
    seat: str | None = Field(default=None, max_length=20)
    notes: str | None = Field(default=None, max_length=2000)


@app.post("/api/archive")
def archive_add(body: ArchiveIn):
    return archive.add_manual(body.model_dump())


@app.delete("/api/archive/{aid}")
def archive_delete(aid: int):
    if not archive.delete(aid):
        raise HTTPException(404, "Not in the archive")
    return {"ok": True}


@app.get("/api/archive/map")
def archive_map(year: int | None = Query(default=None, ge=1900, le=2999), kind: Literal["flight", "all"] = "all"):
    archive.archive_finished()
    return archive.map_data(archive.list_rows(year), kind)


@app.get("/api/wrapped/{year}")
def wrapped_year(year: int):
    if not 1900 <= year <= 2999:
        raise HTTPException(404, "No such year")
    archive.archive_finished()
    rows = archive.list_rows(year)
    return {**wrapped.build(year, rows, archive.list_rows(before=year)), "map": archive.map_data(rows, "all")}


# ---------------------------------------------------------------- your data

@app.get("/api/export")
def export(download: bool = False):
    archive.archive_finished()  # trips that are over are in it, as they are on the archive page
    data = {
        "exported_at": iso(now_utc()), "version": config.VERSION,
        "settings": db.get_settings(), "places": routing.places(), "trips": db.list_trips(),
        "reminders": db.rows("SELECT * FROM reminders"),
        "observations": db.rows("SELECT * FROM observations ORDER BY service_date DESC"),
        "archive": archive.list_rows(),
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
    # What the paid APIs have cost stays, and so do the limits and the pause: they guard against charges for calls
    # already made. The free sources' counts go: by day they'd show when you used Italian or London journeys.
    for t in ("reminders", "live", "archive", "trips", "places", "observations"):
        db.execute(f"DELETE FROM {t}")
    paid = tuple(usage.PAUSABLE)
    db.execute(f"DELETE FROM usage WHERE provider NOT IN ({','.join('?' * len(paid))})", paid)
    db.execute(f"DELETE FROM usage_day WHERE provider NOT IN ({','.join('?' * len(paid))})", paid)
    db.execute("DELETE FROM settings WHERE key<>?", (usage.LIMITS_KEY,))
    db.execute("DELETE FROM cache WHERE key NOT LIKE 'usage-alert-%' AND key NOT IN (?, ?) "
               "AND key NOT LIKE 'transitous-plans-%'", tuple(f"ratelimit:{p}" for p in paid))
    photos.wipe()  # they'd still say where you went
    return {"ok": True}


# ---------------------------------------------------------------- the app itself

@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    return FileResponse(STATIC / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


app.mount("/", StaticFiles(directory=STATIC), name="static")
