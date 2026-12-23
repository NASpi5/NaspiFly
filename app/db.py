"""SQLite storage. One file in DATA_DIR, nothing leaves the Pi."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from typing import Any

from . import config
from .util import iso, now_utc

log = logging.getLogger("naspifly.db")
_lock = threading.RLock()
_conn: sqlite3.Connection | None = None

SCHEMA = [
    # v1
    """
    CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS places (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL,
        is_home INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS trips (
        id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,                -- flight | uk_rail | it_rail
        code TEXT,                         -- FR8346 / 9580 / headcode
        dep_code TEXT, dep_name TEXT, dep_city TEXT, dep_country TEXT, dep_lat REAL, dep_lon REAL, dep_tz TEXT,
        arr_code TEXT, arr_name TEXT, arr_city TEXT, arr_country TEXT, arr_lat REAL, arr_lon REAL, arr_tz TEXT,
        sched_dep TEXT NOT NULL, sched_arr TEXT, local_date TEXT NOT NULL,
        airline_icao TEXT, operator TEXT,
        vt_origin_code TEXT, vt_origin_name TEXT,
        booking_ref TEXT, seat TEXT, notes TEXT,
        stay_name TEXT, stay_lat REAL, stay_lon REAL,
        checklist TEXT NOT NULL DEFAULT '[]',
        options TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS trips_dep ON trips(sched_dep);
    CREATE TABLE IF NOT EXISTS reminders (
        id INTEGER PRIMARY KEY, trip_id INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
        kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
        due TEXT NOT NULL, offset_min INTEGER, auto INTEGER NOT NULL DEFAULT 1,
        enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'pending', sent TEXT);
    CREATE INDEX IF NOT EXISTS reminders_due ON reminders(status, due);
    CREATE TABLE IF NOT EXISTS observations (
        id INTEGER PRIMARY KEY, kind TEXT NOT NULL, key TEXT NOT NULL, service_date TEXT,
        dep_code TEXT, arr_code TEXT, sched_dep TEXT, act_dep TEXT, sched_arr TEXT, act_arr TEXT,
        dep_delay REAL, arr_delay REAL, cancelled INTEGER NOT NULL DEFAULT 0, diverted INTEGER NOT NULL DEFAULT 0,
        source TEXT NOT NULL, source_id TEXT NOT NULL, fetched_at TEXT NOT NULL,
        UNIQUE(source, source_id));
    CREATE INDEX IF NOT EXISTS obs_key ON observations(kind, key, service_date);
    CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT NOT NULL, fetched_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS live (
        trip_id INTEGER PRIMARY KEY REFERENCES trips(id) ON DELETE CASCADE,
        payload TEXT NOT NULL, fetched_at TEXT NOT NULL, alert_state TEXT NOT NULL DEFAULT '{}');
    CREATE TABLE IF NOT EXISTS usage (
        provider TEXT NOT NULL, month TEXT NOT NULL, calls INTEGER NOT NULL DEFAULT 0, cost REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (provider, month));
    """,
    # v2: drop "leave" records that hold no time, only the hourly job's once-a-day marker
    """
    UPDATE trips SET options=json_remove(options, '$.leave')
    WHERE json_valid(options) AND json_type(options, '$.leave') IS NOT NULL AND json_extract(options, '$.leave.at') IS NULL;
    """,
    # v3: the archive, every trip you've taken with what really happened; it outlives the trip it came from
    """
    CREATE TABLE IF NOT EXISTS archive (
        id INTEGER PRIMARY KEY,
        trip_id INTEGER UNIQUE REFERENCES trips(id) ON DELETE SET NULL,
        kind TEXT NOT NULL, code TEXT, airline_icao TEXT, operator TEXT,
        dep_code TEXT, dep_name TEXT, dep_city TEXT, dep_country TEXT, dep_lat REAL, dep_lon REAL, dep_tz TEXT,
        arr_code TEXT, arr_name TEXT, arr_city TEXT, arr_country TEXT, arr_lat REAL, arr_lon REAL, arr_tz TEXT,
        local_date TEXT NOT NULL, sched_dep TEXT, sched_arr TEXT, act_dep TEXT, act_arr TEXT,
        dep_delay REAL, arr_delay REAL,
        cancelled INTEGER NOT NULL DEFAULT 0, diverted INTEGER NOT NULL DEFAULT 0,
        distance_km REAL, minutes INTEGER, aircraft_type TEXT, registration TEXT,
        seat TEXT, booking_ref TEXT, gate TEXT,
        source TEXT NOT NULL DEFAULT 'trip',      -- trip | manual
        extra TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS archive_date ON archive(local_date);
    """,
    # v4: calls per provider per day, for the usage page's 30-day chart and the daily caps
    """
    CREATE TABLE IF NOT EXISTS usage_day (
        provider TEXT NOT NULL, day TEXT NOT NULL, calls INTEGER NOT NULL DEFAULT 0, cost REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (provider, day));
    """,
]

DEFAULT_SETTINGS: dict[str, Any] = {
    "night_before_time": "21:00",
    "checkin_hours": 24,
    "checkin_enabled": True,
    "night_before_enabled": True,
    "leave_enabled": True,
    "airport_buffer_min": 120,
    "station_buffer_min": 15,
    "live_alerts": True,
    "delay_alert_min": 15,
    "train_delay_alert_min": 5,
    "checklist_flight": ["Passport", "Boarding pass", "Phone charger", "Plug adapter"],
    "checklist_train": ["Ticket / railcard", "Phone charger"],
    "london_centre": {"name": "Charing Cross", "lat": 51.5080, "lon": -0.1247},
}


def _take_old_name() -> None:
    """Data saved when the app was called Puntuale takes the new name. Its journal is written into the file first,
    which SQLite allows only while nothing else has the file open: so an older copy of the app still running on the
    same data stops this start, before anything is moved from under it, and the move is then one rename."""
    old = getattr(config, "OLD_DB_PATH", None)
    if not old or not os.path.exists(old):
        return
    if os.path.exists(config.DB_PATH):
        # Left by going back to a version from before the rename: what it saved is in there, not here
        log.warning("%s is also there, from a version before the rename, and is not used", old)
        return
    for suffix in ("-wal", "-journal"):
        # The new name's journal without its file (renamed back to go to an old version, the journal left): it
        # would be read into the file moved in beside it
        if os.path.exists(config.DB_PATH + suffix):
            raise RuntimeError(f"{config.DB_PATH}{suffix} is there without {config.DB_PATH}: it goes with the data "
                               f"file renamed back to {old}; move it away, then start this again")
    c = sqlite3.connect(old, isolation_level=None)
    try:
        mode = c.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
    except sqlite3.OperationalError as e:
        if getattr(e, "sqlite_errorcode", None) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise  # the disk full, the folder not writable...: as SQLite says it
        mode = None
    finally:
        c.close()
    if mode != "delete":
        raise RuntimeError(f"{old} is open in another program, probably this app under its old name (docker stop "
                           "puntuale): stop that, then start this again")
    os.replace(old, config.DB_PATH)


def connect() -> sqlite3.Connection:
    global _conn
    with _lock:
        if _conn is None:
            os.makedirs(os.path.dirname(config.DB_PATH) or ".", exist_ok=True)
            _take_old_name()
            _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False, isolation_level=None)
            _conn.row_factory = sqlite3.Row
            _conn.execute("PRAGMA journal_mode=WAL")
            _conn.execute("PRAGMA foreign_keys=ON")
            version = _conn.execute("PRAGMA user_version").fetchone()[0]
            for i, script in enumerate(SCHEMA[version:], start=version + 1):
                _conn.executescript(script)
                _conn.execute(f"PRAGMA user_version={i}")
        return _conn


def rows(sql: str, params: tuple | dict = ()) -> list[dict]:
    with _lock:
        return [dict(r) for r in connect().execute(sql, params).fetchall()]


def row(sql: str, params: tuple | dict = ()) -> dict | None:
    with _lock:
        r = connect().execute(sql, params).fetchone()
        return dict(r) if r else None


def execute(sql: str, params: tuple | dict = ()) -> int:
    """Returns lastrowid (inserts) or rowcount."""
    with _lock:
        cur = connect().execute(sql, params)
        return cur.lastrowid if sql.lstrip().upper().startswith("INSERT") else cur.rowcount


# ---------- settings ----------

def get_settings() -> dict:
    out = dict(DEFAULT_SETTINGS)
    for r in rows("SELECT key, value FROM settings"):
        try:
            out[r["key"]] = json.loads(r["value"])
        except json.JSONDecodeError:
            pass
    return out


def put_settings(values: dict) -> dict:
    for k, v in values.items():
        execute("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (k, json.dumps(v)))
    return get_settings()


# ---------- cache ----------

def cache_get(key: str, max_age_s: float | None = None):
    r = row("SELECT value, fetched_at FROM cache WHERE key=?", (key,))
    if not r:
        return None
    if max_age_s is not None:
        from .util import parse_dt
        age = (now_utc() - parse_dt(r["fetched_at"])).total_seconds()
        if age > max_age_s:
            return None
    return json.loads(r["value"])


def cache_age_s(key: str) -> float | None:
    r = row("SELECT fetched_at FROM cache WHERE key=?", (key,))
    if not r:
        return None
    from .util import parse_dt
    return (now_utc() - parse_dt(r["fetched_at"])).total_seconds()


def cache_put(key: str, value) -> None:
    execute("INSERT INTO cache(key, value, fetched_at) VALUES(?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, fetched_at=excluded.fetched_at",
            (key, json.dumps(value), iso(now_utc())))


# ---------- usage ----------

def add_usage(provider: str, calls: int = 1, cost: float = 0.0) -> None:
    """Counts calls (API units for AeroDataBox) and list-price cost, per month and per UTC day."""
    from .util import month_key
    now = now_utc()
    with _lock:
        execute("INSERT INTO usage(provider, month, calls, cost) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(provider, month) DO UPDATE SET calls=calls+excluded.calls, cost=cost+excluded.cost",
                (provider, month_key(now), calls, cost))
        execute("INSERT INTO usage_day(provider, day, calls, cost) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(provider, day) DO UPDATE SET calls=calls+excluded.calls, cost=cost+excluded.cost",
                (provider, now.date().isoformat(), calls, cost))


def get_usage(provider: str) -> dict:
    from .util import month_key
    r = row("SELECT calls, cost FROM usage WHERE provider=? AND month=?", (provider, month_key()))
    return r or {"calls": 0, "cost": 0.0}


# ---------- trips ----------

TRIP_JSON_FIELDS = ("checklist", "options")


def _decode_trip(t: dict | None) -> dict | None:
    if t is None:
        return None
    for f in TRIP_JSON_FIELDS:
        try:
            t[f] = json.loads(t.get(f) or ("[]" if f == "checklist" else "{}"))
        except json.JSONDecodeError:
            t[f] = [] if f == "checklist" else {}
    return t


def get_trip(trip_id: int) -> dict | None:
    return _decode_trip(row("SELECT * FROM trips WHERE id=?", (trip_id,)))


def list_trips() -> list[dict]:
    return [_decode_trip(t) for t in rows("SELECT * FROM trips ORDER BY sched_dep")]


TRIP_COLUMNS = (
    "kind", "code", "dep_code", "dep_name", "dep_city", "dep_country", "dep_lat", "dep_lon", "dep_tz",
    "arr_code", "arr_name", "arr_city", "arr_country", "arr_lat", "arr_lon", "arr_tz",
    "sched_dep", "sched_arr", "local_date", "airline_icao", "operator",
    "booking_ref", "seat", "notes", "stay_name", "stay_lat", "stay_lon", "checklist", "options",
)


def save_trip(data: dict, trip_id: int | None = None) -> int:
    values = {}
    for c in TRIP_COLUMNS:
        if c in data:
            v = data[c]
            values[c] = json.dumps(v) if c in TRIP_JSON_FIELDS else v
    ts = iso(now_utc())
    if trip_id is None:
        values["created_at"] = ts
        values["updated_at"] = ts
        cols = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        return execute(f"INSERT INTO trips({cols}) VALUES({marks})", tuple(values.values()))
    values["updated_at"] = ts
    sets = ", ".join(f"{c}=?" for c in values)
    execute(f"UPDATE trips SET {sets} WHERE id=?", tuple(values.values()) + (trip_id,))
    return trip_id


def merge_options(trip_id: int, patch: dict) -> dict:
    """Atomically merge keys into a trip's options (a None value removes the key)."""
    with _lock:
        r = row("SELECT options FROM trips WHERE id=?", (trip_id,))
        if not r:
            return {}
        try:
            opts = json.loads(r["options"] or "{}")
        except json.JSONDecodeError:
            opts = {}
        for k, v in patch.items():
            if v is None:
                opts.pop(k, None)
            else:
                opts[k] = v
        execute("UPDATE trips SET options=?, updated_at=? WHERE id=?", (json.dumps(opts), iso(now_utc()), trip_id))
        return opts


def delete_trip(trip_id: int) -> None:
    execute("DELETE FROM trips WHERE id=?", (trip_id,))


# ---------- observations ----------

def upsert_observation(o: dict) -> None:
    execute(
        """INSERT INTO observations(kind, key, service_date, dep_code, arr_code, sched_dep, act_dep, sched_arr, act_arr,
               dep_delay, arr_delay, cancelled, diverted, source, source_id, fetched_at)
           VALUES(:kind, :key, :service_date, :dep_code, :arr_code, :sched_dep, :act_dep, :sched_arr, :act_arr,
               :dep_delay, :arr_delay, :cancelled, :diverted, :source, :source_id, :fetched_at)
           ON CONFLICT(source, source_id) DO UPDATE SET
               act_dep=excluded.act_dep, act_arr=excluded.act_arr, dep_delay=excluded.dep_delay,
               arr_delay=excluded.arr_delay, cancelled=excluded.cancelled, diverted=excluded.diverted,
               fetched_at=excluded.fetched_at""",
        {
            "kind": o["kind"], "key": o["key"], "service_date": o.get("service_date"),
            "dep_code": o.get("dep_code"), "arr_code": o.get("arr_code"),
            "sched_dep": o.get("sched_dep"), "act_dep": o.get("act_dep"),
            "sched_arr": o.get("sched_arr"), "act_arr": o.get("act_arr"),
            "dep_delay": o.get("dep_delay"), "arr_delay": o.get("arr_delay"),
            "cancelled": 1 if o.get("cancelled") else 0, "diverted": 1 if o.get("diverted") else 0,
            "source": o["source"], "source_id": str(o["source_id"]), "fetched_at": iso(now_utc()),
        },
    )


def observations(kind: str, key: str, dep_code: str | None = None, since_date: str | None = None) -> list[dict]:
    sql = "SELECT * FROM observations WHERE kind=? AND key=?"
    params: list = [kind, key]
    if dep_code:
        sql += " AND (dep_code IS NULL OR dep_code=?)"
        params.append(dep_code)
    if since_date:
        sql += " AND service_date>=?"
        params.append(since_date)
    return rows(sql + " ORDER BY service_date DESC", tuple(params))
