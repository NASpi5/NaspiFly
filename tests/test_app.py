import asyncio
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app import config, db, italy, live, refdata, reminders, routing, scheduler, stats
from app.providers import rfi, tfl, transitous
from app.providers.http import ProviderError
from app.util import hhmm_delay, iso, local_to_utc, now_utc, parse_dt, parse_timespan

UTC = timezone.utc


def future_day(days=7):
    return (datetime.now(UTC) + timedelta(days=days)).date().isoformat()


def _home(client):
    client.post("/api/places", json={"name": "Home", "lat": 51.51945, "lon": -0.12697, "is_home": True})


def london(day, hhmm):
    """A London clock time on `day` as the app stores it (UTC), summer or winter."""
    return iso(local_to_utc(day, hhmm, "Europe/London"))


# ------------------------------------------------------------------ pure helpers

def test_parsing_helpers():
    assert iso(parse_dt("2026-12-03 06:25Z")) == "2026-12-03T06:25:00Z"
    assert iso(parse_dt("2026-12-03 10:05+01:00")) == "2026-12-03T09:05:00Z"
    assert parse_timespan("00:12:00") == 12
    assert parse_timespan("-00:05:30") == -5.5
    assert parse_timespan("1.02:00:00") == 1560
    assert hhmm_delay("2358", "0004") == 6
    assert hhmm_delay("0440", "0441") == 1
    assert refdata.flight_key("FR 08346") == "FR8346"
    assert refdata.flight_key("RYR8346") == "FR8346"
    assert refdata.flight_key("U28346") == "U28346"
    assert refdata.flightaware_ident("FR8346") == "RYR8346"
    assert refdata.flightaware_ident("BA2490") == "BAW2490"
    assert refdata.airport("BRI")["tz"] == "Europe/Rome"
    assert refdata.search_stations("liverpool st")[0]["crs"] == "LST"


def test_rdm_urls_accept_operation_urls():
    from app.config import rdm_base
    hsp = "https://api1.raildata.org.uk/1010-historical-service-performance-_hsp_1_1"
    ldb = "https://api1.raildata.org.uk/1010-live-departure-board-dep1_2/LDBWS/api/20220120"
    assert rdm_base(hsp + "/serviceDetails") == rdm_base(hsp + "/serviceMetrics/") == rdm_base(hsp) == hsp
    assert rdm_base(ldb + "/GetDepartureBoard/{crs}") == rdm_base(ldb + "/GetDepBoardWithDetails/LST") == ldb
    assert rdm_base(ldb + "/") == ldb


# ------------------------------------------------------------------ flights

def test_flight_lookup_create_stats(client, mock):
    day = future_day()
    r = client.post("/api/lookup/flight", json={"number": "FR8346", "date": day})
    assert r.status_code == 200, r.text
    cands = r.json()["candidates"]
    assert len(cands) == 1
    c = cands[0]
    assert (c["dep_code"], c["arr_code"], c["airline_icao"]) == ("STN", "BRI", "RYR")
    assert c["sched_dep"] == f"{day}T06:25:00Z" and c["arr_tz"] == "Europe/Rome"

    r = client.post("/api/trips", json={"kind": "flight", "date": day, "number": "FR8346", "candidate": c, "booking_ref": "ABC123"})
    assert r.status_code == 200, r.text
    trip = r.json()
    kinds = {x["kind"] for x in trip["reminders"]}
    assert kinds == {"night_before", "checkin"}

    st = client.get(f"/api/trips/{trip['id']}/stats").json()
    labels = [p["label"] for p in st["panels"]]
    assert any("FlightAware" in l for l in labels) and any("AeroDataBox" in l for l in labels)
    fa = next(p for p in st["panels"] if p["source"] == "flightaware")
    assert fa["n"] == 10 and fa["cancelled"] == 1
    # arrival delays d-2: [3,-2,18,43,-5,10,-2,68,6] -> 6 of 9 within 15 + 1 cancelled -> 6/10
    assert fa["on_time_pct"] == 60.0
    adb = [p for p in st["panels"] if p["source"] == "aerodatabox"]
    assert {p["basis"] for p in adb} == {"arrival", "departure"}
    assert 70 <= adb[0]["on_time_pct"] <= 80
    assert st["verdict"]["label"] in ("Often late", "Sometimes late")
    # FlightAware queried with the ICAO ident and its cost was recorded
    fa_calls = [c for c in mock.calls if c.url.host == "aeroapi.flightaware.com"]
    assert fa_calls and fa_calls[0].url.path.endswith("/flights/RYR8346")
    assert db.get_usage("flightaware")["cost"] > 0
    # second call is served from cache (no new FlightAware call)
    n = len(mock.calls)
    client.get(f"/api/trips/{trip['id']}/stats")
    assert len([c for c in mock.calls[n:] if c.url.host == "aeroapi.flightaware.com"]) == 0
    # AeroDataBox is metered in units: lookup (2) + delay stats (6); the cached second view costs nothing
    assert db.get_usage("aerodatabox")["calls"] == 8
    # the list shows the verdict now
    lst = client.get("/api/trips").json()["trips"]
    assert lst[0]["verdict"]["label"] == st["verdict"]["label"]


def test_flight_budget_guard(client, mock, monkeypatch):
    monkeypatch.setattr(config, "FLIGHTAWARE_BUDGET_USD", 0.0)
    day = future_day(1)
    r = client.post("/api/trips", json={"kind": "flight", "date": day, "number": "FR8346", "dep": "STN", "arr": "BRI",
                                        "dep_time": "06:25", "arr_time": "10:05"})
    st = client.get(f"/api/trips/{r.json()['id']}/stats").json()
    assert any("budget" in e for e in st["errors"])
    assert not [c for c in mock.calls if c.url.host == "aeroapi.flightaware.com"]


def test_aerodatabox_unit_cap(client, mock, monkeypatch):
    monkeypatch.setattr(config, "AERODATABOX_MAX_UNITS", 7)
    day = future_day()
    c = client.post("/api/lookup/flight", json={"number": "FR8346", "date": day}).json()["candidates"][0]
    trip = client.post("/api/trips", json={"kind": "flight", "date": day, "number": "FR8346", "candidate": c}).json()
    st = client.get(f"/api/trips/{trip['id']}/stats").json()
    assert any("cap of 7 units" in e for e in st["errors"])
    assert db.get_usage("aerodatabox")["calls"] == 2


def test_flight_lookup_advice_fits_the_keys_you_have(client, mock, monkeypatch):
    body = {"number": "ZZ999", "date": future_day(30)}
    mock.adb_status = lambda date: []
    err = client.post("/api/lookup/flight", json=body).json()["error"]
    assert err == "FlightAware only sees ~2 days ahead; enter the route manually."
    monkeypatch.setattr(config, "AERODATABOX_API_KEY", None)
    err = client.post("/api/lookup/flight", json=body).json()["error"]
    assert err == "FlightAware only sees ~2 days ahead; enter the route manually or add an AeroDataBox key."


def test_nightly_history_refresh_asks_flightaware_only(client, mock):
    _flight(client, future_day(5), "FR8346", "STN", "BRI", "06:25", "10:05")
    night = datetime.now(ZoneInfo(config.HOME_TZ)).replace(hour=3, minute=10) + timedelta(days=1)
    night += timedelta(days=night.toordinal() % 2)  # the refresh runs every second day
    mock.calls.clear()
    asyncio.run(scheduler.maintenance(night.astimezone(UTC)))
    hosts = {c.url.host for c in mock.calls}
    assert "aeroapi.flightaware.com" in hosts and "aerodatabox.p.rapidapi.com" not in hosts
    assert db.observations("flight", "FR8346")


def test_hourly_job_leaves_no_empty_leave_record(client, mock):
    tomorrow = (now_utc() + timedelta(hours=20)).replace(second=0)
    tid = _flight(client, tomorrow.date().isoformat(), "AZ201", "LCY", "LIN", tomorrow.strftime("%H:%M"), None)
    asyncio.run(scheduler.maintenance())
    trip = db.get_trip(tid)
    assert "leave" not in trip["options"] and not reminders.leave_stale(trip)  # no saved place: no time to leave
    n = len(mock.calls)
    db.execute("DELETE FROM cache WHERE key LIKE 'maint-%'")
    asyncio.run(scheduler.maintenance())  # checked once for that day, not every hour
    assert len(mock.calls) == n and "leave" not in db.get_trip(tid)["options"]
    # Records the job left behind before are cleared when the database is opened.
    other = _flight(client, future_day(9), "FR8346", "STN", "BRI", "06:25", "10:05")
    db.merge_options(tid, {"leave": {"recomputed": "2026-12-01"}, "verdict": "ok"})
    db.merge_options(other, {"leave": {"at": "2026-12-01T03:20:00Z", "recomputed": "2026-12-01"}})
    db.connect().executescript(db.SCHEMA[1])
    assert db.get_trip(tid)["options"] == {"leave_checked": db.get_trip(tid)["local_date"], "verdict": "ok",
                                           "leave_v": reminders.LEAVE_VERSION}  # tried, with nothing to store
    assert db.get_trip(other)["options"]["leave"]["at"] == "2026-12-01T03:20:00Z"


def test_cache_tidy_up_keeps_what_is_still_read(client, mock):
    from app import photos
    ages = {"airport-access3-STN": 100, f"{photos.CACHE}:IT:Bari": 400, "route-old": 200, "centre-paris": 200, "route-new": 0}
    for key, days in ages.items():
        db.cache_put(key, {"x": 1})
        db.execute("UPDATE cache SET fetched_at=? WHERE key=?", (iso(now_utc() - timedelta(days=days)), key))
    four = datetime.now(ZoneInfo(config.HOME_TZ)).replace(hour=4, minute=10)
    asyncio.run(scheduler.maintenance(four.astimezone(UTC)))
    left = {r["key"] for r in db.rows("SELECT key FROM cache WHERE key NOT LIKE 'maint-%'")}
    # airport access points are read for 180 days and photos for good; a centre point is no use after 60 days
    assert left == {"airport-access3-STN", f"{photos.CACHE}:IT:Bari", "route-new"}


def test_live_flight_alerts(client, mock):
    soon = datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(hours=2)
    trip_id = db.save_trip({
        "kind": "flight", "code": "FR8346", "airline_icao": "RYR", "dep_code": "STN", "arr_code": "BRI",
        "dep_name": "London Stansted", "arr_name": "Bari", "dep_tz": "Europe/London", "arr_tz": "Europe/Rome",
        "sched_dep": iso(soon), "sched_arr": iso(soon + timedelta(hours=2, minutes=40)), "local_date": soon.date().isoformat(),
        "checklist": [], "options": {},
    })
    r = client.get(f"/api/trips/{trip_id}/live?refresh=1").json()
    assert r["in_window"] is True
    l = r["live"]
    assert l["found"] and l["gate"] == "47" and l["dep_delay_now"] == 35
    titles = [m["title"] for m in mock.ntfy]
    assert any("delayed 35 min" in t for t in titles), titles
    assert any(t.startswith("Gate 47") for t in titles), titles
    assert all(m["click"].endswith(f"#/trip/{trip_id}") for m in mock.ntfy)
    # same status again -> no duplicate alerts
    n = len(mock.ntfy)
    scheduler._last_live.clear()
    client.get(f"/api/trips/{trip_id}/live?refresh=1")
    assert len(mock.ntfy) == n


def _late_flight(sched_dep, sched_arr, lands):
    """A flight that should have landed at sched_arr and is now expected at `lands`."""
    tid = db.save_trip({
        "kind": "flight", "code": "FR8346", "airline_icao": "RYR", "dep_code": "STN", "arr_code": "BRI",
        "dep_name": "London Stansted", "arr_name": "Bari", "dep_tz": "Europe/London", "arr_tz": "Europe/Rome",
        "sched_dep": iso(sched_dep), "sched_arr": iso(sched_arr), "local_date": sched_dep.date().isoformat(),
        "checklist": [], "options": {},
    })
    live.store(tid, {"source": "flightaware", "found": True, "status": "En Route / Delayed",
                     "dep_act": iso(lands - timedelta(hours=3)), "arr_sched": iso(sched_arr), "arr_est": iso(lands)})
    return tid


def test_late_flight_is_followed_until_it_lands(client, mock):
    now = now_utc()
    # Due two and a half hours ago, now expected in half an hour.
    tid = _late_flight(now - timedelta(hours=5, minutes=30), now - timedelta(hours=2, minutes=30), now + timedelta(minutes=30))
    t = client.get(f"/api/trips/{tid}").json()
    assert t["state"] == "live" and t["live"]["arr_est"] == iso(now + timedelta(minutes=30))
    assert client.get(f"/api/trips/{tid}/live").json()["in_window"] is True
    scheduler._last_live.clear()
    asyncio.run(scheduler.poll_live())
    assert len([c for c in mock.calls if c.url.host == "aeroapi.flightaware.com"]) == 1
    # An overnight delay: it was due yesterday and still hasn't landed.
    late = _late_flight(now - timedelta(hours=30), now - timedelta(hours=27), now + timedelta(minutes=30))
    assert client.get(f"/api/trips/{late}").json()["state"] == "live"
    asyncio.run(scheduler.poll_live())
    assert len([c for c in mock.calls if c.url.host == "aeroapi.flightaware.com"]) == 2


def test_failed_poll_keeps_the_last_live_status(client, mock, monkeypatch):
    now = now_utc().replace(microsecond=0)
    tid = _late_flight(now - timedelta(hours=1), now + timedelta(hours=1), now + timedelta(hours=1))
    before = live.get_cached(tid)
    poll = live.poll

    async def bad_gateway(trip):
        raise ProviderError("flightaware", "HTTP 502: bad gateway", 502)
    monkeypatch.setattr(live, "poll", bad_gateway)
    asyncio.run(scheduler.poll_live(force_trip=tid))
    after = live.get_cached(tid)
    assert after.pop("error") == "HTTP 502: bad gateway" and after.pop("fetched_at") and before.pop("fetched_at")
    assert after == before and after["dep_act"]
    # Nothing known before the failure: that is what it says.
    new = _flight(client, now.date().isoformat(), "AZ201", "LCY", "LIN", "10:05", "12:55")
    asyncio.run(scheduler.poll_live(force_trip=new))
    assert live.get_cached(new)["status"] == "Live data unavailable" and not live.get_cached(new)["found"]
    # A train that has left is off the departure board: its last status stays, and "not yet" is not said after its time.
    monkeypatch.setattr(live, "poll", poll)
    left = now - timedelta(minutes=4)
    train = db.save_trip({"kind": "uk_rail", "dep_code": "LST", "arr_code": "SSD", "dep_name": "Ashby", "arr_name": "Brill",
                          "dep_tz": "Europe/London", "sched_dep": iso(left), "sched_arr": iso(left + timedelta(minutes=47)),
                          "local_date": left.date().isoformat(), "checklist": [], "options": {}})
    mock.ldb_board = lambda: {"trainServices": []}
    asyncio.run(scheduler.poll_live(force_trip=train))
    assert live.get_cached(train)["status"] == "Not on the departure board"
    live.store(train, {"source": "ldb", "found": True, "status": "Expected 10:12", "platform": "5", "dep_delay_now": 6})
    asyncio.run(scheduler.poll_live(force_trip=train))
    lv = live.get_cached(train)
    assert (lv["found"], lv["status"], lv["platform"]) == (True, "Expected 10:12", "5")


def test_live_window_ends_with_the_trip():
    now = now_utc()
    trip = {"kind": "flight", "sched_dep": iso(now - timedelta(hours=6)), "sched_arr": iso(now - timedelta(hours=3))}
    assert live.window(trip, now)[0] is False  # on time: over 90 min after it landed
    assert live.window(trip, now, {"arr_est": iso(now + timedelta(minutes=10))})[0] is True
    assert live.window(trip, now, {"arr_act": iso(now - timedelta(minutes=80))})[0] is True
    assert live.window(trip, now, {"arr_act": iso(now - timedelta(minutes=100))})[0] is False
    # An early arrival doesn't end it before the timetable does.
    soon = {"kind": "flight", "sched_dep": iso(now - timedelta(hours=3)), "sched_arr": iso(now - timedelta(minutes=30))}
    assert live.window(soon, now, {"arr_act": iso(now - timedelta(hours=2))})[0] is True
    train = {"kind": "uk_rail", "sched_dep": iso(now - timedelta(minutes=90)), "sched_arr": iso(now - timedelta(minutes=40))}
    assert live.window(train, now)[0] is False
    assert live.window(train, now, {"arr_est": iso(now + timedelta(minutes=5))})[0] is True


def test_diff_alerts_rules():
    trip = {"kind": "flight", "code": "FR8346", "dep_tz": "Europe/London"}
    s = db.DEFAULT_SETTINGS
    a, st = live.diff_alerts(trip, {"found": True, "dep_delay_now": 10, "dep_est": "2026-12-03T06:35:00Z"}, {}, s)
    assert a == [] and st["bucket"] == 0
    a, st = live.diff_alerts(trip, {"found": True, "dep_delay_now": 16, "dep_est": "2026-12-03T06:41:00Z"}, st, s)
    assert len(a) == 1 and "16 min" in a[0]["title"]
    a, st = live.diff_alerts(trip, {"found": True, "dep_delay_now": 20}, st, s)
    assert a == []  # same 10-minute bucket
    a, st = live.diff_alerts(trip, {"found": True, "dep_delay_now": 2}, st, s)
    assert "back on time" in a[0]["title"]
    a, st = live.diff_alerts(trip, {"found": True, "cancelled": True}, st, s)
    assert a[0]["priority"] == 5
    a, st2 = live.diff_alerts(trip, {"found": True, "arr_act": "2026-12-03T09:00:00Z", "dep_act": "x", "arr_delay_now": -5, "baggage": "3"}, {}, s)
    assert "arrived" in a[0]["title"] and "Baggage belt 3" in a[0]["message"]


def test_back_on_time_is_only_said_when_it_is():
    flight = {"kind": "flight", "code": "FR8346", "dep_tz": "Europe/London"}
    s = db.DEFAULT_SETTINGS
    a, st = live.diff_alerts(flight, {"found": True, "dep_delay_now": 25, "dep_est": "2026-12-03T06:50:00Z"}, {}, s)
    assert "delayed 25 min" in a[0]["title"]
    a, st = live.diff_alerts(flight, {"found": True, "dep_delay_now": 14}, st, s)
    assert a == []  # under the alert threshold, still 14 minutes late
    a, st = live.diff_alerts(flight, {"found": True, "dep_delay_now": 3}, st, s)
    assert [x["title"] for x in a] == ["✅ FR8346 is back on time"]
    assert live.diff_alerts(flight, {"found": True, "dep_delay_now": 0}, st, s)[0] == []
    # A train expected 10 minutes late whose board then says just "Delayed": the delay is unknown, not gone.
    train = {"kind": "uk_rail", "code": None, "dep_name": "Ashby", "arr_name": "Brill", "dep_tz": "Europe/London"}
    a, st = live.diff_alerts(train, {"found": True, "dep_delay_now": 10, "dep_est": "2026-12-03T10:25:00Z"}, {}, s)
    assert "delayed 10 min" in a[0]["title"]
    a, st = live.diff_alerts(train, {"found": True, "dep_delay_now": None, "unknown_delay": True}, st, s)
    assert [x["title"] for x in a] == ["⏱ Ashby → Brill is delayed"]
    a, st = live.diff_alerts(train, {"found": True, "dep_delay_now": 12, "dep_est": "2026-12-03T10:27:00Z"}, st, s)
    assert a == []  # the delay it already told you about
    a, st = live.diff_alerts(train, {"found": True, "dep_delay_now": 0}, st, s)
    assert [x["title"] for x in a] == ["✅ Ashby → Brill is back on time"]


# ------------------------------------------------------------------ UK rail

def test_uk_rail_history_and_live(client, mock):
    day = future_day(3)
    r = client.post("/api/trips", json={"kind": "uk_rail", "date": day, "dep": "LST", "arr": "SSD", "dep_time": "04:40", "arr_time": "05:27"})
    assert r.status_code == 200, r.text
    tid = r.json()["id"]
    st = client.get(f"/api/trips/{tid}/stats").json()
    hsp_panel = next(p for p in st["panels"] if p["source"] == "hsp" and "within" in p)
    assert hsp_panel["within"] == {"1": 60.0, "5": 85.0, "15": 95.0} and hsp_panel["n"] == 20
    body = next(c for c in mock.calls if c.url.path.endswith("/serviceMetrics")).content
    assert b'"from_time":"0440"' in body.replace(b" ", b"") and b'"to_time":"0441"' in body.replace(b" ", b"")
    for _ in range(50):  # background per-run details
        if db.row("SELECT COUNT(*) AS n FROM observations WHERE source='hsp'")["n"] == 3:
            break
        time.sleep(0.05)
    st = client.get(f"/api/trips/{tid}/stats").json()
    runs = next(p for p in st["panels"] if p["label"].startswith("Per-run"))
    assert runs["n"] == 3 and runs["cancelled"] == 1 and runs["median"] == 3.0

    # live board: move the trip to ~1 h from now
    soon = datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(minutes=60)
    db.save_trip({"sched_dep": iso(soon), "sched_arr": iso(soon + timedelta(minutes=47))}, tid)
    mock.ldb_board = lambda: {"trainServices": [{**Mock_ldb_service(), "std": soon.astimezone(_lon()).strftime("%H:%M"),
                                                 "etd": (soon + timedelta(minutes=12)).astimezone(_lon()).strftime("%H:%M")}]}
    lv = client.get(f"/api/trips/{tid}/live?refresh=1").json()["live"]
    assert lv["found"] and lv["platform"] == "5" and lv["dep_delay_now"] == 12
    titles = [m["title"] for m in mock.ntfy]
    assert any("delayed 12 min" in t for t in titles) and any(t.startswith("Platform 5") for t in titles)


def Mock_ldb_service():
    return {"platform": "5", "operator": "Stansted Express", "isCancelled": False,
            "subsequentCallingPoints": [{"callingPoint": [{"locationName": "Stansted Airport", "crs": "SSD", "st": "05:27", "et": "05:39"}]}]}


def _lon():
    return ZoneInfo("Europe/London")


def test_uk_train_arriving_after_midnight(client, mock):
    day = future_day(1)
    r = client.post("/api/trips", json={"kind": "uk_rail", "date": day, "dep": "LST", "arr": "SSD", "dep_time": "23:50"})
    mock.ldb_board = lambda: {"trainServices": [{**Mock_ldb_service(), "std": "23:50", "etd": "On time",
                                                 "subsequentCallingPoints": [{"callingPoint": [
                                                     {"crs": "SSD", "st": "00:37", "et": "00:41"}]}]}]}
    lv = asyncio.run(live.poll(db.get_trip(r.json()["id"])))
    assert lv["dep_est"] == london(day, "23:50")
    assert (lv["arr_sched"], lv["arr_est"]) == (london(future_day(2), "00:37"), london(future_day(2), "00:41"))


def test_failures_are_said_not_swallowed(client, mock, monkeypatch, caplog):
    from app import util

    async def down(q):
        raise ProviderError("transitous", "HTTP 503: busy", 503)
    monkeypatch.setattr(italy, "search_stations", down)
    r = client.get("/api/search/it-stations?q=bari")
    assert r.status_code == 502 and r.json()["detail"] == "transitous: HTTP 503: busy"
    monkeypatch.setenv("FLIGHTAWARE_BUDGET_USD", "5,00")
    assert config.env_number("FLIGHTAWARE_BUDGET_USD", 4.50) == 4.50
    assert "FLIGHTAWARE_BUDGET_USD='5,00' is not a number" in caplog.text
    assert str(util.tz("Nowhere/Zone")) == "Europe/London" and "unknown time zone 'Nowhere/Zone'" in caplog.text


def test_provider_answer_that_is_not_json_is_a_provider_failure(client, mock, monkeypatch):
    import httpx
    from app.providers import ldb
    soon = now_utc() + timedelta(minutes=30)
    tid = db.save_trip({"kind": "uk_rail", "dep_code": "LST", "arr_code": "SSD", "dep_name": "Ashby", "arr_name": "Brill",
                        "dep_tz": "Europe/London", "sched_dep": iso(soon), "local_date": soon.date().isoformat(),
                        "checklist": [], "options": {}})

    async def html_page(*a, **k):
        return httpx.Response(200, text="<html>Service busy</html>")
    monkeypatch.setattr(ldb, "request", html_page)
    r = client.get(f"/api/trips/{tid}/live?refresh=1")
    assert r.status_code == 200 and r.json()["live"]["error"] == "the answer was not JSON"


def test_bad_reminder_time_is_refused_when_it_is_set(client, mock, caplog):
    r = client.put("/api/settings", json={"values": {"night_before_time": "late"}})
    assert r.status_code == 400 and "bad time" in r.json()["detail"] and "bad time" in caplog.text
    assert client.put("/api/settings", json={"values": {"night_before_time": "25:00"}}).status_code == 400
    assert client.put("/api/settings", json={"values": {"night_before_time": "7:30"}}).json()["settings"]["night_before_time"] == "07:30"
    _flight(client, future_day(6), "AZ201", "LCY", "LIN", "10:05", "12:55")  # trips can still be saved


def test_request_urls_stay_out_of_the_log(client, mock, caplog):
    import logging
    caplog.set_level(logging.INFO)
    client.get("/api/search/places?q=Liverpool Street")
    assert any(c.url.host == "api.transitous.org" for c in mock.calls)
    assert [r.getMessage() for r in caplog.records if r.name == "httpx"] == []


def test_switches_in_the_environment_read_alike(monkeypatch):
    for value, on in (("1", True), ("true", True), ("0", False), ("off", False), ("False", False)):
        monkeypatch.setenv("ITALIAN_TRAINS_ENABLED", value)
        assert config.env_on("ITALIAN_TRAINS_ENABLED") is on
    monkeypatch.delenv("ITALIAN_TRAINS_ENABLED")
    assert config.env_on("ITALIAN_TRAINS_ENABLED") is True


def test_hsp_gateway_errors_are_reported(client, mock):
    mock.hsp_fail = True
    r = client.post("/api/trips", json={"kind": "uk_rail", "date": future_day(2), "dep": "LST", "arr": "SSD", "dep_time": "04:40"})
    st = client.get(f"/api/trips/{r.json()['id']}/stats").json()
    assert any("504" in e for e in st["errors"])


# ------------------------------------------------------------------ Italian trains

def _clear_boards():
    db.execute("DELETE FROM cache WHERE key LIKE 'rfi-board-%'")  # boards are kept for a minute


def _add_italian_trip(client, day):
    res = client.post("/api/lookup/it-train", json={"number": "2549", "date": day, "from_name": "Bari Centrale"}).json()
    c = res["candidates"][0]
    r = client.post("/api/trips", json={"kind": "it_rail", "date": day, "number": c["number"],
                                        "dep_name": c["stops"][0]["name"], "arr_name": c["stops"][2]["name"],
                                        "dep_code": c["stops"][0]["code"], "arr_code": c["stops"][2]["code"],
                                        "trip_id": c["trip_id"], "stops": c["stops"], "operator": c["operator"],
                                        "dep_time": "07:05", "arr_time": "08:25"})
    assert r.status_code == 200, r.text
    return c, db.get_trip(r.json()["id"])


def test_rfi_station_names_match_timetable_names(client, mock):
    idx = asyncio.run(rfi.stations())

    def m(name):
        hit = rfi.match(name, idx)
        return hit[1] if hit else None

    assert m("BARI CENTRALE") == "BARI CENTRALE" and m("Gioia Del Colle") == "GIOIA DEL COLLE"
    assert m("FIRENZE S.MARIA NOVELLA") == "FIRENZE SANTA MARIA NOVELLA"
    assert rfi.norm("Sant'Agata di Militello") == rfi.norm("S.AGATA DI MILITELLO") == "S AGATA DI MILITELLO"
    assert rfi.norm("Reggio nell'Emilia") == rfi.norm("REGGIO NELL`EMILIA")
    assert m("CIVITANOVA MARCHE") == "CIVITANOVA MARCHE-MONTEGRANARO"
    assert m("Rho Fiera Milano") == "RHO FIERA"
    assert m("Trieste Aeroporto") == "TRIESTE AIRPORT"
    assert m("REGGIO EMILIA AV") == "REGGIO EMILIA AV MEDIOPADANA" and m("REGGIO EMILIA") == "REGGIO EMILIA"
    assert m("Bologna C.le/AV") == "BOLOGNA C.LE/AV" and m("BOLOGNA CENTRALE") == "BOLOGNA CENTRALE"
    assert m("S.DONA' DI PIAVE") == "S.DONA' DI PIAVE-JESOLO"
    assert m("Forli'") == "FORLI'"
    assert m("Nowhere Junction") is None


def test_rfi_board_parsing(mock):
    html = ('<table id="monitor">'
            + mock.rfi_row("2549", "TARANTO", "07:05", delay="12", platform="4", now=True, note="CARROZZA 1 IN CODA")
            + mock.rfi_row("3047", "LECCO", "07:10", delay="Cancellato")
            + mock.rfi_row("2965", "GALLARATE", "07:20", delay="RITARDO", note="IN RITARDO-DELAYED")
            + "</table>")
    a, b, c = rfi.parse_board(html)
    assert (a["number"], a["delay"], a["platform"], a["now"], a["operator"]) == ("2549", 12, "4", True, "TRENITALIA")
    assert a["note"] == "CARROZZA 1 IN CODA"
    assert b["cancelled"] and b["delay"] is None and not b["now"]
    assert c["delay"] is None and c["delay_unknown"] and not c["cancelled"]
    assert rfi.find([a, b, c], "REG 2549") is a and rfi.find([a, b, c], "999") is None


def test_rfi_board_parsing_real_page():
    from pathlib import Path
    rows = rfi.parse_board((Path(__file__).parent / "data" / "rfi_arrivals.html").read_text())
    assert [(r["number"], r["operator"], r["delay"]) for r in rows] == [("9944", "ITALO", 140), ("8830", "FRECCIAROSSA", 45)]
    assert rows[0]["platform"] is None and not rows[0]["now"]


def test_italian_train_lookup_and_live(client, mock):
    day = future_day(5)
    stations = client.get("/api/search/it-stations", params={"q": "Bari Centrale"}).json()["results"]
    assert [x["name"] for x in stations] == ["Bari Centrale"]  # its bus stop is left out
    c, trip = _add_italian_trip(client, day)
    assert c["name"] == "REG 2549" and c["operator"] == "Trenitalia" and c["board_index"] == 0
    assert [s["name"] for s in c["stops"]] == ["Bari Centrale", "Gioia Del Colle", "Taranto"]
    assert [s["name"] for s in trip["options"]["it"]["stops"]] == ["Bari Centrale", "Gioia Del Colle", "Taranto"]
    assert (trip["dep_lat"], trip["arr_lon"], trip["operator"]) == (41.1178, 17.2154, "Trenitalia")
    dep, arr = parse_dt(trip["sched_dep"]), parse_dt(trip["sched_arr"])
    row, boards = mock.rfi_row, mock.rfi_boards

    def poll(at, prev):
        _clear_boards()
        return asyncio.run(italy.live_status(trip, prev, now=at))

    s0 = poll(dep - timedelta(minutes=80), {})
    assert not s0["found"] and s0["status"] == "Not on the departure board yet"
    boards[("595", "d")] = [row("2549", "TARANTO", "07:05", platform="3")]
    s1 = poll(dep - timedelta(minutes=50), s0)
    assert (s1["found"], s1["phase"], s1["status"], s1["platform"]) == (True, "departure", "On time", "3")
    boards[("595", "d")] = [row("2549", "TARANTO", "07:05", delay="5", platform="4")]
    s2 = poll(dep + timedelta(minutes=2), s1)
    assert s2["dep_delay_now"] == 5 and s2["platform"] == "4" and s2["platform_changed"]
    assert s2["dep_est"] == iso(dep + timedelta(minutes=5)) and s2["status"] == "5 min late"
    # It leaves: off the departure board, on the next stop's arrival board.
    boards[("595", "d")] = []
    boards[("1500", "a")] = [row("2549", "BARI CENTRALE", "07:45", delay="7", arrivals=True)]
    s3 = poll(dep + timedelta(minutes=9), s2)
    assert s3["dep_act"] == iso(dep + timedelta(minutes=5)) and s3["phase"] == "running"
    assert s3["status"] == "Running 7 min late, next stop Gioia Del Colle" and s3["arr_est"] == iso(arr + timedelta(minutes=7))
    boards[("1500", "a")] = []
    boards[("2700", "a")] = [row("2549", "BARI CENTRALE", "08:25", delay="9", platform="2", arrivals=True)]
    s4 = poll(arr - timedelta(minutes=5), s3)
    assert (s4["phase"], s4["status"], s4["arr_platform"]) == ("arrival", "Arriving 9 min late", "2")
    boards[("2700", "a")] = []
    s5 = poll(arr + timedelta(minutes=12), s4)
    assert s5["arr_act"] == iso(arr + timedelta(minutes=9)) and s5["status"] == "Arrived 9 min late"
    n = len(mock.calls)
    assert poll(arr + timedelta(minutes=20), s5) == s5 and len(mock.calls) == n  # finished: nothing to read
    st = client.get(f"/api/trips/{trip['id']}/stats").json()
    p = st["panels"][0]
    assert p["n"] == 1 and p["recent"][0]["delay"] == 9.0 and p["source"] == "rfi"
    assert st["verdict"]["label"] == "Too few runs to judge"
    # Away from the trip's own screens, the app links to the station board.
    t = client.get(f"/api/trips/{trip['id']}").json()
    assert t["track_url"] == "https://iechub.rfi.it/ArriviPartenze/ArrivalsDepartures/Monitor?placeId=595&arrivals=False"


def test_italian_train_cancelled_and_rfi_down(client, mock, monkeypatch):
    _c, trip = _add_italian_trip(client, future_day(6))
    dep = parse_dt(trip["sched_dep"])
    mock.rfi_boards[("595", "d")] = [mock.rfi_row("2549", "TARANTO", "07:05", delay="Cancellato", note="SOPPRESSO")]
    _clear_boards()
    s = asyncio.run(italy.live_status(trip, {}, now=dep - timedelta(minutes=30)))
    assert s["cancelled"] and s["status"] == "Cancelled" and s["reason"] is None

    async def down(*a, **k):
        raise ProviderError("rfi", "HTTP 503: busy", 503)
    monkeypatch.setattr(rfi, "board", down)
    s = asyncio.run(italy.live_status(trip, {}, now=dep - timedelta(minutes=30)))
    assert not s["found"] and s["status"] == "Live data unavailable" and "503" in s["error"]


def test_italian_train_absent_from_the_boards_is_not_called_left_or_arrived(client, mock):
    _c, trip = _add_italian_trip(client, future_day(5))
    dep, arr = parse_dt(trip["sched_dep"]), parse_dt(trip["sched_arr"])
    row, boards = mock.rfi_row, mock.rfi_boards

    def poll(at, prev, t=trip):
        _clear_boards()
        return asyncio.run(italy.live_status(t, prev, now=at))

    # On no board at all, before or after its time: nothing is known about it.
    gone = poll(dep + timedelta(minutes=10), poll(dep - timedelta(minutes=20), {}))
    assert not gone["found"] and "dep_act" not in gone and gone["status"] == "Not on the station boards"
    assert "arr_act" not in poll(arr + timedelta(minutes=15), gone)
    # Watched on the departure board, then gone: it left. Never on the arrival board: not called arrived.
    boards[("595", "d")] = [row("2549", "TARANTO", "07:05", platform="3")]
    s1 = poll(dep - timedelta(minutes=10), {})
    boards[("595", "d")] = []
    s2 = poll(dep + timedelta(minutes=5), s1)
    assert s2["found"] and s2["dep_act"] == iso(dep) and s2["status"] == "On its way, last seen on time"
    s3 = poll(arr + timedelta(minutes=15), s2)
    assert "arr_act" not in s3 and s3["status"] == "On its way, last seen on time"
    assert db.observations("it_rail", "IT2549") == []
    # A station RFI has no board for is said so, not waited for; a board down the line still follows the train.
    elsewhere = {**trip, "dep_name": "Nowhere Junction", "options": {}}
    s = poll(dep - timedelta(minutes=30), {}, elsewhere)
    assert not s["found"] and s["status"] == "Live data unavailable" and "Nowhere Junction" in s["error"]
    boards[("2700", "a")] = [row("2549", "BARI CENTRALE", "08:25", delay="4", arrivals=True)]
    s = poll(dep + timedelta(minutes=30), s, elsewhere)
    assert s["found"] and s["status"] == "Arriving 4 min late" and s["dep_act"]


def test_italian_train_state_survives_a_failed_poll(client, mock, monkeypatch):
    _c, trip = _add_italian_trip(client, future_day(5))
    dep, arr = parse_dt(trip["sched_dep"]), parse_dt(trip["sched_arr"])
    row, boards = mock.rfi_row, mock.rfi_boards

    def poll(at, prev):
        _clear_boards()
        return asyncio.run(italy.live_status(trip, prev, now=at))

    boards[("595", "d")] = [row("2549", "TARANTO", "07:05", delay="9", platform="3")]
    s1 = poll(dep - timedelta(minutes=5), {})
    boards[("595", "d")] = []
    boards[("2700", "a")] = [row("2549", "BARI CENTRALE", "08:25", delay="9", platform="2", arrivals=True)]
    s2 = poll(arr - timedelta(minutes=5), s1)
    assert s2["phase"] == "arrival" and s2["arr_delay_now"] == 9
    real_board = rfi.board

    async def down(*a, **k):
        raise ProviderError("rfi", "HTTP 503: busy", 503)
    monkeypatch.setattr(rfi, "board", down)
    s3 = poll(arr, s2)  # RFI down, Transitous has no live times: what was known stays, with the error
    assert "503" in s3["error"] and {k: v for k, v in s3.items() if k != "error"} == s2
    base_trip = mock.tr_trip

    def running_late(trip_id):
        data = base_trip(trip_id)
        leg = data["legs"][0]
        leg["realTime"] = True
        leg["to"]["arrival"] = iso(parse_dt(leg["to"]["scheduledArrival"]) + timedelta(minutes=11))
        return data
    mock.tr_trip = running_late
    s4 = poll(arr + timedelta(minutes=2), s3)  # Transitous' live times stand in for the boards
    assert (s4["source"], s4["status"], s4["arr_delay_now"], s4["phase"]) == ("transitous", "11 min late", 11, "arrival")
    assert s4["dep_act"] == s2["dep_act"] and "error" not in s4
    monkeypatch.setattr(rfi, "board", real_board)
    boards[("2700", "a")] = []
    s5 = poll(arr + timedelta(minutes=12), s4)
    assert s5["status"] == "Arrived 11 min late" and s5["arr_act"] == iso(arr + timedelta(minutes=11)) and "error" not in s5
    assert [o["arr_delay"] for o in db.observations("it_rail", "IT2549")] == [11]


def test_italian_history_from_arrival_board(client, mock):
    _c, trip = _add_italian_trip(client, future_day(7))
    today = now_utc().astimezone(ZoneInfo("Europe/Rome")).date()
    sched = datetime.combine(today, datetime.min.time().replace(hour=8, minute=25), tzinfo=ZoneInfo("Europe/Rome"))
    mock.rfi_boards[("2700", "a")] = [mock.rfi_row("2549", "BARI CENTRALE", "08:25", delay="4", arrivals=True)]
    _clear_boards()
    assert asyncio.run(italy.track_runs([trip], sched - timedelta(minutes=10))) == 0
    mock.rfi_boards[("2700", "a")] = []
    _clear_boards()
    assert asyncio.run(italy.track_runs([trip], sched + timedelta(minutes=6))) == 1
    obs = db.observations("it_rail", "IT2549")
    assert len(obs) == 1 and obs[0]["arr_delay"] == 4 and obs[0]["service_date"] == today.isoformat()
    # A train that isn't on the board by 30 min after its time doesn't run that day: nothing is noted.
    tomorrow = sched + timedelta(days=1)
    _clear_boards()
    assert asyncio.run(italy.track_runs([trip], tomorrow + timedelta(minutes=31))) == 0
    assert asyncio.run(italy.track_runs([trip], tomorrow + timedelta(minutes=40))) == 0
    assert len(db.observations("it_rail", "IT2549")) == 1


# ------------------------------------------------------------------ one booking, several legs

def _flight(client, day, number, dep, arr, dep_time, arr_time, ref="K7XQ2D"):
    r = client.post("/api/trips", json={"kind": "flight", "date": day, "number": number, "dep": dep, "arr": arr,
                                        "dep_time": dep_time, "arr_time": arr_time, "booking_ref": ref})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_booking_checks_and_connection(client, mock):
    day = future_day(14)
    today = datetime.now(UTC).date().isoformat()
    first = _flight(client, day, "AZ201", "LCY", "LIN", "10:05", "12:55")
    second = _flight(client, today, "AZ1651", "LIN", "BRI", "15:30", "17:15", ref="k7xq2d")  # saved on the wrong day
    # The booking reference typed as a flight number: refused now, with a pointer to the booking's flights...
    r = client.post("/api/trips", json={"kind": "flight", "date": day, "number": "K7XQ2D", "dep": "LCY", "arr": "BRI",
                                        "dep_time": "10:10", "booking_ref": "K7XQ2D"})
    assert r.status_code == 400 and "its flights are already in your trips (AZ1651, AZ201)" in r.json()["detail"]
    res = client.post("/api/lookup/flight", json={"number": "K7XQ2D", "date": day}).json()
    assert "booking reference" in res["error"] and "AZ201" in res["error"]
    # ...but one saved before that is flagged, as is the connection on the wrong day.
    from app import lookup
    old_entry = lookup.manual_flight("AZ201", day, "LCY", "BRI", "10:10", None)
    placeholder = db.save_trip({**old_entry, "code": "K7XQ2D", "booking_ref": "K7XQ2D", "checklist": [], "options": {}})
    t = client.get(f"/api/trips/{first}").json()
    kinds = {i["kind"]: i for i in t["booking_issues"]}
    assert set(kinds) == {"not_a_flight", "connection_day"}
    assert kinds["not_a_flight"]["action"] == {"label": "Delete the K7XQ2D entry", "method": "DELETE", "trip_id": placeholder}
    fix = kinds["connection_day"]["action"]
    assert fix["trip_id"] == second and fix["body"] == {"date": day} and fix["label"].startswith("Move AZ1651 to ")
    assert len(t["booking_legs"]) == 2
    # The fixes, as the buttons send them.
    assert client.put(f"/api/trips/{second}", json=fix["body"]).status_code == 200
    assert client.delete(f"/api/trips/{placeholder}").status_code == 200
    t = client.get(f"/api/trips/{first}").json()
    assert t["booking_issues"] == [] and t["connection"]["after"]["id"] == second and t["connection"]["after"]["minutes"] == 155
    t2 = client.get(f"/api/trips/{second}").json()
    assert t2["connection"]["before"]["code"] == "AZ201" and t2["local_date"] == day
    assert (t2.get("options") or {}).get("leave") is None  # no "leave home by" for a connecting flight
    # After AZ201 lands you change planes: no routes into Milan.
    n = len(mock.calls)
    rt = client.get(f"/api/trips/{first}/routes").json()
    assert rt["onward"]["connection"]["code"] == "AZ1651" and rt["onward"]["routes"] == []
    assert not [c for c in mock.calls[n:] if c.url.host == "api.tfl.gov.uk" or c.url.path.endswith("/plan")]


def test_edit_flight_number(client, mock):
    tid = _flight(client, future_day(14), "AZ201", "LCY", "LIN", "10:05", "12:55")
    assert client.put(f"/api/trips/{tid}", json={"number": "az 203"}).json()["code"] == "AZ203"
    r = client.put(f"/api/trips/{tid}", json={"number": "K7XQ2D"})
    assert r.status_code == 400 and "booking reference" in r.json()["detail"]


def test_leave_by_prefers_the_obvious_route(client, mock, monkeypatch):
    client.post("/api/places", json={"name": "Home", "lat": 51.508, "lon": -0.128, "is_home": True})
    day = future_day(14)
    trip = db.get_trip(_flight(client, day, "AZ201", "LCY", "LIN", "10:05", "12:55"))

    def opt(start, end, mins, lines, walks=(12, 3), bus=()):
        legs = [{"mode": "walk", "line": "", "minutes": walks[0]}]
        legs += [{"mode": "bus" if x in bus else "subway", "line": x, "minutes": 10} for x in lines]
        legs += [{"mode": "walk", "line": "", "minutes": w} for w in walks[1:]]
        return {"start": london(day, start), "end": london(day, end), "minutes": mins, "legs": legs,
                "transfers": len(lines) - 1}

    # The shape of TfL's answer for such a journey: its quickest three, then rail only.
    options = [opt("07:02", "07:51", 49, ["Mildmay", "Jubilee", "300"], (12, 4), bus=("300",)),
               opt("07:11", "07:59", 48, ["Mildmay", "Jubilee", "DLR"], (12, 6, 3)),
               opt("07:11", "08:04", 53, ["200", "Victoria", "DLR"], (5, 6, 3), bus=("200",)),
               opt("07:01", "07:49", 48, ["District", "DLR"]),
               opt("07:10", "07:59", 49, ["District", "DLR"])]

    async def fake_route(src, dst, when, refresh=False, arrive_by=False):
        return {"provider": "tfl", "options": options, "error": None}

    async def access(code, lat, lon):
        return lat, lon
    monkeypatch.setattr(routing, "route", fake_route)
    monkeypatch.setattr(routing, "airport_access", access)
    best = asyncio.run(routing.getting_there(trip, 120))["best"]
    assert routing.signature(best) == ("District", "DLR") and best["start"] == london(day, "07:10")
    assert [routing.signature(o) for o in routing.rank(options)][0] == ("District", "DLR")
    # The refresh button works the time to leave out again (a stored one may predate a better route).
    db.merge_options(trip["id"], {"leave": {"at": f"{day}T07:11:00Z", "legs": [{"mode": "rail", "line": "Mildmay"}]}})
    client.get(f"/api/trips/{trip['id']}/routes?refresh=1")
    leave = db.get_trip(trip["id"])["options"]["leave"]
    assert [x["line"] for x in leave["legs"]] == ["District", "DLR"] and leave["at"] == london(day, "07:10")


def test_tfl_asks_for_rail_options_too(client, mock):
    opts = asyncio.run(tfl.journeys(51.508, -0.128, 51.5034, 0.0487, datetime(2026, 12, 17, 8, 5, tzinfo=UTC), arrive_by=True))
    modes = [c.url.params.get("mode") for c in mock.calls if c.url.host == "api.tfl.gov.uk"]
    assert modes == [None, tfl.RAIL_MODES] and len(opts) == 1  # same journey twice: kept once


# ------------------------------------------------------------------ routes & leave time

def test_routes_home_and_centre(client, mock):
    _home(client)
    day = future_day(10)
    r = client.post("/api/trips", json={"kind": "flight", "date": day, "number": "FR8347", "dep": "BRI", "arr": "STN",
                                        "dep_time": "10:35", "arr_time": "12:20"})
    tid = r.json()["id"]
    rt = client.get(f"/api/trips/{tid}/routes").json()
    kinds = [x["kind"] for x in rt["onward"]["routes"]]
    assert kinds == ["home", "centre"]
    home = rt["onward"]["routes"][0]
    assert home["provider"] == "tfl" and home["options"][0]["minutes"] == 52 and home["options"][0]["fare"] == 21.4
    tfl_call = next(c for c in mock.calls if c.url.host == "api.tfl.gov.uk")
    assert "51.519,-0.127" in str(tfl_call.url)  # home rounded to ~100 m before leaving the Pi

    r = client.post("/api/trips", json={"kind": "flight", "date": day, "number": "FR8346", "dep": "STN", "arr": "BRI",
                                        "dep_time": "06:25", "arr_time": "10:05"})
    t = r.json()
    leave = t["options"]["leave"]
    # departs 06:25, be at the airport 120 min early -> arrive by 04:25 -> TfL: 03:20 -> 04:12 (London time)
    assert leave["at"] == london(day, "03:20") and leave["summary"] == "Central + Stansted Express"
    assert leave["estimated"] is False
    lv = next(x for x in t["reminders"] if x["kind"] == "leave")
    assert lv["due"] == london(day, "03:10") and lv["title"].startswith("Leave by 03:20 for")
    rt = client.get(f"/api/trips/{t['id']}/routes").json()
    centre = next(x for x in rt["onward"]["routes"] if x["kind"] == "centre")
    assert centre["provider"] == "transitous" and centre["label"] == "Bari centre"
    legs = centre["options"][0]["legs"]
    assert [l["mode"] for l in legs] == ["walk", "rail", "walk"] and legs[1]["line"] == "FM2" and legs[2]["minutes"] == 4


def test_airport_routes_use_the_airport_station(client, mock, monkeypatch):
    asked = []

    async def fake_geocode(text, near=None, place_type=None, limit=6):
        asked.append((text, place_type))
        return [{"name": "London Stansted Airport", "lat": 51.885, "lon": 0.235, "type": "STOP"},  # flight feed, on the runway
                {"name": "Stansted Mountfitchet", "lat": 51.9015, "lon": 0.1995, "type": "STOP"},
                {"name": "Stansted Airport", "lat": 51.88883, "lon": 0.26087, "type": "STOP"},
                {"name": "Bishop's Stortford", "lat": 51.8665, "lon": 0.1648, "type": "STOP"}]
    monkeypatch.setattr(transitous, "geocode", fake_geocode)
    _home(client)
    r = client.post("/api/trips", json={"kind": "flight", "date": future_day(10), "number": "FR8347", "dep": "BRI",
                                        "arr": "STN", "dep_time": "10:35", "arr_time": "12:20"})
    client.get(f"/api/trips/{r.json()['id']}/routes")
    tfl_call = next(c for c in mock.calls if c.url.host == "api.tfl.gov.uk")
    assert "51.88883,0.26087" in str(tfl_call.url)  # the station under the terminal, not the runway
    assert asked and all(t == "STOP" for _, t in asked)
    n = len(asked)
    client.get(f"/api/trips/{r.json()['id']}/routes?refresh=1")
    assert len(asked) == n  # looked up once, then kept
    out = client.post("/api/trips", json={"kind": "flight", "date": future_day(12), "number": "FR8346", "dep": "STN",
                                          "arr": "BRI", "dep_time": "06:25", "arr_time": "10:05"}).json()
    dep = client.get(f"/api/trips/{out['id']}/routes").json()["departure"]
    assert (dep["lat"], dep["lon"]) == (51.88883, 0.26087)  # "Directions to Stansted" points at the station too


def _airborne_flight(client):
    r = client.post("/api/trips", json={"kind": "flight", "date": future_day(0), "number": "FR8346", "dep": "STN", "arr": "BRI",
                                        "dep_time": "06:25", "arr_time": "10:05"})
    tid = r.json()["id"]
    now = datetime.now(UTC)
    live.store(tid, {"source": "flightaware", "found": True, "status": "En Route", "dep_act": (now - timedelta(minutes=50)).isoformat(),
                     "dep_off": (now - timedelta(minutes=40)).isoformat(),
                     "arr_est": (now + timedelta(minutes=110)).isoformat(), "fa_id": "RYR8346-1796-airline-0001"})
    return tid


def test_flight_map_with_live_position(client, mock):
    from app.providers import flightaware
    tid = _airborne_flight(client)
    before = flightaware.spend_this_month()
    m = client.get(f"/api/trips/{tid}/map").json()
    assert m["airborne"] and not m["estimated"] and m["position"]["alt_ft"] == 37000 and m["position"]["heading"] == 138
    assert m["map"]["land"].startswith("M") and m["map"]["route"].startswith("M") and m["map"]["flown"]
    x, y = m["map"]["plane"]
    assert 0 <= x <= m["map"]["w"] and 0 <= y <= m["map"]["h"]
    assert 0.3 < m["progress"] < 0.9
    assert m["track_url"] == "https://www.flightaware.com/live/flight/id/RYR8346-1796-airline-0001"
    assert round(flightaware.spend_this_month() - before, 3) == 0.01
    n = len([c for c in mock.calls if c.url.path.endswith("/position")])
    client.get(f"/api/trips/{tid}/map")
    assert len([c for c in mock.calls if c.url.path.endswith("/position")]) == n  # kept for 3 minutes


def test_flight_map_estimated_without_flightaware(client, mock, monkeypatch):
    tid = _airborne_flight(client)
    monkeypatch.setattr(config, "FLIGHTAWARE_API_KEY", "")
    m = client.get(f"/api/trips/{tid}/map").json()
    assert m["estimated"] and m["map"]["plane"] and 0 < m["progress"] < 1
    assert not any(c.url.path.endswith("/position") for c in mock.calls)


def test_booking_legs_and_track_links(client, mock):
    a = client.post("/api/trips", json={"kind": "flight", "date": future_day(10), "number": "FR8346", "dep": "STN", "arr": "BRI",
                                        "dep_time": "06:25", "arr_time": "10:05", "booking_ref": "qx7 j2p"}).json()
    b = client.post("/api/trips", json={"kind": "flight", "date": future_day(14), "number": "FR8347", "dep": "BRI", "arr": "STN",
                                        "dep_time": "10:35", "arr_time": "12:20", "booking_ref": "QX7J2P"}).json()
    c = client.post("/api/trips", json={"kind": "uk_rail", "date": future_day(3), "dep": "LST", "arr": "SSD", "dep_time": "04:40"}).json()
    full = client.get(f"/api/trips/{a['id']}").json()
    assert [l["id"] for l in full["booking_legs"]] == [b["id"]]
    assert full["track_url"] == "https://www.flightaware.com/live/flight/RYR8346"
    assert client.get(f"/api/trips/{c['id']}").json()["booking_legs"] == []
    assert client.get(f"/api/trips/{c['id']}").json()["track_url"] == "https://traintimes.org.uk/live/lst"


def test_destination_photo_from_commons(client, mock):
    r = client.post("/api/trips", json={"kind": "flight", "date": future_day(10), "number": "FR8346", "dep": "STN", "arr": "BRI",
                                        "dep_time": "06:25", "arr_time": "10:05"})
    tid = r.json()["id"]
    assert client.get("/api/trips").json()["trips"][0]["photo"] is None  # not fetched yet
    ph = client.get(f"/api/trips/{tid}/photo").json()["photo"]
    assert ph["place"] == "Bari" and ph["credit"] == "Jane Doe" and ph["license"] == "CC BY-SA 4.0"
    assert ph["source"] == "https://commons.wikimedia.org/wiki/File:Bari_lungomare.jpg"  # the Wikidata image, not the collage
    img = client.get(ph["url"])
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg" and img.content.startswith(b"\xff\xd8\xff")
    wiki = [c.url.host for c in mock.calls if c.url.host.endswith("wikipedia.org")]
    assert wiki[0] == "en.wikipedia.org"  # airport lists name cities in English
    n = len(mock.calls)
    assert client.get(f"/api/trips/{tid}/photo").json()["photo"]["url"] == ph["url"]
    assert len(mock.calls) == n  # kept on the Pi
    assert client.get("/api/trips").json()["trips"][0]["photo"]["url"] == ph["url"]
    assert client.get("/api/photos/..%2Fnaspifly.db").status_code == 404


def test_photo_is_of_the_city_not_a_namesake(client, mock):
    from app import photos
    r = client.post("/api/trips", json={"kind": "flight", "date": future_day(10), "number": "AZ201", "dep": "LCY", "arr": "LIN",
                                        "dep_time": "10:05", "arr_time": "12:55"})
    ph = client.get(f"/api/trips/{r.json()['id']}/photo").json()["photo"]
    assert ph["place"] == "Milan" and ph["source"].endswith("Milano_Duomo.jpg")
    # Looked up in Italian first (as for an Italian station), "Milan" is AC Milan: skipped for the city.
    meta = asyncio.run(photos._resolve({"name": "Milan", "lang": "it", "country": "IT", "lat": 45.449, "lon": 9.278}))
    assert meta["place"] == "Milan" and "Duomo" in meta["source"]


def test_train_photo_and_wipe(client, mock):
    r = client.post("/api/trips", json={"kind": "uk_rail", "date": future_day(3), "dep": "LST", "arr": "SSD", "dep_time": "04:40"})
    ph = client.get(f"/api/trips/{r.json()['id']}/photo").json()["photo"]
    assert ph["place"] == "London Stansted Airport"  # a train to the airport shows the airport, not the station
    assert client.get(ph["url"]).status_code == 200
    client.post("/api/wipe", json={"confirm": "DELETE"})
    assert client.get(ph["url"]).status_code == 404  # photos go with the trips


def test_place_search_postcode(client, mock):
    res = client.get("/api/search/places?q=WC1B 3DG").json()["results"]
    assert res[0]["type"] == "POSTCODE" and abs(res[0]["lat"] - 51.5194) < 1e-6


def test_place_search_keeps_local_matches_when_the_geocoder_is_down(client, mock, monkeypatch):

    async def down(*a, **k):
        raise ProviderError("transitous", "HTTP 503: busy", 503)
    monkeypatch.setattr(transitous, "geocode", down)
    r = client.get("/api/search/places?q=Liverpool Street")
    assert r.status_code == 200 and [x["area"] for x in r.json()["results"]] == ["LST"]
    assert client.get("/api/search/places?q=Zzyzx").status_code == 502


# ------------------------------------------------------------------ reminders

def test_scheduler_sends_due_reminders(client, mock):
    day = future_day(2)
    r = client.post("/api/trips", json={"kind": "flight", "date": day, "number": "FR8346", "dep": "STN", "arr": "BRI",
                                        "dep_time": "06:25", "arr_time": "10:05"})
    tid = r.json()["id"]
    client.post(f"/api/trips/{tid}/reminders", json={"text": "Don't forget your passport", "offset_min": -60})
    nb = db.row("SELECT * FROM reminders WHERE trip_id=? AND kind='night_before'", (tid,))
    db.execute("UPDATE reminders SET due=? WHERE id=?", (iso(now_utc() - timedelta(minutes=1)), nb["id"]))
    old = db.row("SELECT * FROM reminders WHERE trip_id=? AND kind='checkin'", (tid,))
    db.execute("UPDATE reminders SET due=? WHERE id=?", (iso(now_utc() - timedelta(hours=5)), old["id"]))
    sent = asyncio.run(scheduler.send_due_reminders())
    assert sent == 1
    msg = mock.ntfy[-1]
    assert msg["topic"] == "travel" and "FR8346" in msg["title"] and "passport" in msg["message"].lower()
    assert "Pack: Passport" in msg["message"] and "Booking ref" not in msg["message"]
    assert db.row("SELECT status FROM reminders WHERE id=?", (nb["id"],))["status"] == "sent"
    assert db.row("SELECT status FROM reminders WHERE id=?", (old["id"],))["status"] == "skipped"
    # ticking "Passport" removes it from the next push
    trip = client.get(f"/api/trips/{tid}").json()
    cl = trip["checklist"]
    cl[0]["done"] = True
    client.put(f"/api/trips/{tid}", json={"checklist": cl})
    out = reminders.render({"kind": "leave"}, db.get_trip(tid))
    assert "Passport" not in out["message"] and "Boarding pass" in out["message"]


def test_disabled_reminder_kinds_stay_disabled_after_edit(client, mock):
    r = client.post("/api/trips", json={"kind": "uk_rail", "date": future_day(4), "dep": "LST", "arr": "SSD", "dep_time": "04:40"})
    t = r.json()
    nb = next(x for x in t["reminders"] if x["kind"] == "night_before")
    client.put(f"/api/reminders/{nb['id']}", json={"enabled": False})
    t2 = client.put(f"/api/trips/{t['id']}", json={"dep_time": "05:10"}).json()
    nb2 = next(x for x in t2["reminders"] if x["kind"] == "night_before")
    assert nb2["enabled"] == 0
    dep = next(x for x in t2["reminders"] if x["kind"] == "departing_soon")
    assert dep["due"] == london(t["local_date"], "04:50")


def test_pushes_are_sent_once_ntfy_is_back(client, mock, monkeypatch):
    from app.providers import ntfy
    soon = now_utc().replace(microsecond=0) + timedelta(hours=1)
    tid = db.save_trip({"kind": "flight", "code": "FR8346", "dep_code": "STN", "arr_code": "BRI", "dep_tz": "Europe/London",
                        "sched_dep": iso(soon), "sched_arr": iso(soon + timedelta(hours=3)),
                        "local_date": soon.date().isoformat(), "checklist": [], "options": {}})
    rid = reminders.add_custom(tid, "Passport", now_utc() - timedelta(minutes=1))

    async def cancelled(trip):
        return {"found": True, "cancelled": True, "reason": "Strike"}
    monkeypatch.setattr(live, "poll", cancelled)
    send = ntfy.send

    async def down(*a, **k):
        raise ProviderError("ntfy", "network error: ConnectError")
    monkeypatch.setattr(ntfy, "send", down)
    for _ in range(6):  # three minutes of ticks
        assert asyncio.run(scheduler.send_due_reminders()) == 0
    asyncio.run(scheduler.poll_live(force_trip=tid))
    assert live.get_cached(tid)["cancelled"] and mock.ntfy == []
    monkeypatch.setattr(ntfy, "send", send)
    assert asyncio.run(scheduler.send_due_reminders()) == 1
    assert db.row("SELECT status FROM reminders WHERE id=?", (rid,))["status"] == "sent"
    asyncio.run(scheduler.poll_live(force_trip=tid))
    asyncio.run(scheduler.poll_live(force_trip=tid))
    assert [m["title"] for m in mock.ntfy] == ["Passport", "❌ FR8346 is cancelled"]


def test_reminder_switch_works_after_the_trip_was_edited(client, mock):
    older = client.post("/api/trips", json={"kind": "uk_rail", "date": future_day(4), "dep": "LST", "arr": "SSD",
                                            "dep_time": "04:40"}).json()
    _flight(client, future_day(9), "AZ201", "LCY", "LIN", "10:05", "12:55")  # its reminders take the next ids
    nb = next(x for x in older["reminders"] if x["kind"] == "night_before")
    cl = older["checklist"]
    cl[0]["done"] = True
    client.put(f"/api/trips/{older['id']}", json={"checklist": cl})  # the page keeps the reminder ids it has
    assert client.put(f"/api/reminders/{nb['id']}", json={"enabled": False}).status_code == 200
    after = client.get(f"/api/trips/{older['id']}").json()["reminders"]
    assert [(r["id"], r["enabled"]) for r in after if r["kind"] == "night_before"] == [(nb["id"], 0)]
    # A reminder that is not there is an error, so the switch on the page goes back.
    assert client.put("/api/reminders/99999", json={"enabled": False}).status_code == 404
    assert client.delete(f"/api/reminders/{nb['id']}").status_code == 404  # automatic ones can't be deleted
    assert client.delete("/api/reminders/99999").status_code == 404


def test_editing_a_trip_updates_what_was_worked_out_from_it(client, mock):
    # Another airline's flight number: FlightAware is asked for that airline, and the old airline's name goes.
    tid = _flight(client, future_day(9), "AZ201", "LCY", "LIN", "10:05", "12:55")
    db.save_trip({"airline_icao": "ITY", "operator": "ITA Airways"}, tid)  # as a looked-up flight has them
    t = client.put(f"/api/trips/{tid}", json={"number": "BA2490"}).json()
    assert refdata.flightaware_ident(t["code"], t["airline_icao"]) == "BAW2490" and t["operator"] is None
    # Moved to a later day after the night-before reminder went out: it is planned again.
    nb = next(r for r in t["reminders"] if r["kind"] == "night_before")
    db.execute("UPDATE reminders SET status='sent', sent=? WHERE id=?", (iso(now_utc()), nb["id"]))
    t = client.put(f"/api/trips/{tid}", json={"date": future_day(12)}).json()
    assert [(r["id"], r["status"], r["due"][:10]) for r in t["reminders"] if r["kind"] == "night_before"] == \
        [(nb["id"], "pending", future_day(11))]
    # An Italian train moved to another day: the stop times of the old day are not followed.
    _c, trip = _add_italian_trip(client, future_day(5))
    assert len(italy.route(trip)) == 3
    client.put(f"/api/trips/{trip['id']}", json={"date": future_day(6)})
    moved = db.get_trip(trip["id"])
    assert [iso(s["dep"] or s["arr"]) for s in italy.route(moved)] == [moved["sched_dep"], moved["sched_arr"]]


def test_leave_by_time_is_in_the_departure_time_zone():
    trip = {"id": 1, "kind": "flight", "code": "FR4701", "dep_name": "Bari", "dep_tz": "Europe/Rome",
            "sched_dep": "2026-12-03T17:30:00Z", "options": {"leave": {"at": "2026-12-03T14:10:00Z"}}}
    assert reminders.render({"kind": "leave"}, trip)["title"] == "Leave by 15:10 for Bari"


def test_afternoon_departure_gets_morning_reminder():
    trip = {"kind": "flight", "sched_dep": "2026-12-03T17:30:00Z", "dep_tz": "Europe/London", "options": {}}
    plan = reminders.plan_auto(trip, db.DEFAULT_SETTINGS)
    nb = next(p for p in plan if p["kind"] == "night_before")
    assert iso(nb["due"]) == "2026-12-03T08:30:00Z"


def test_leave_reminder_needs_a_worked_out_leave_time(client, mock):
    day = future_day(6)
    first = _flight(client, day, "FR4194", "STN", "BGY", "07:00", "10:00")
    second = _flight(client, day, "FR4701", "BGY", "BRI", "12:00", "13:30")

    def kinds(tid):
        return {r["kind"] for r in client.get(f"/api/trips/{tid}").json()["reminders"]}
    # No saved place to route from: nothing says when to leave, so no reminder pretends to.
    assert kinds(first) == {"night_before", "checkin"} and kinds(second) == {"night_before", "checkin"}
    _home(client)
    for tid in (first, second):
        client.get(f"/api/trips/{tid}/routes?refresh=1")
    assert "leave" in kinds(first)
    assert "leave" not in kinds(second)  # a connection: you are already at the airport


# ------------------------------------------------------------------ app shell & data

def test_static_and_export_wipe(client, mock):
    r = client.get("/")
    assert r.status_code == 200 and "NaspiFly" in r.text and "script-src 'self'" in r.headers["content-security-policy"]
    assert client.get("/manifest.webmanifest").headers["content-type"].startswith("application/manifest+json")
    assert client.get("/icons/icon-192.png").status_code == 200
    client.post("/api/trips", json={"kind": "uk_rail", "date": future_day(4), "dep": "LST", "arr": "SSD", "dep_time": "04:40"})
    assert len(client.get("/api/export").json()["trips"]) == 1
    assert client.post("/api/wipe", json={"confirm": "nope"}).status_code == 400
    assert client.post("/api/wipe", json={"confirm": "DELETE"}).json()["ok"]
    assert client.get("/api/trips").json()["trips"] == []


def test_bad_input_is_a_400(client, mock):
    r = client.post("/api/trips", json={"kind": "uk_rail", "date": future_day(4), "dep": "ZZZ", "arr": "SSD", "dep_time": "04:40"})
    assert r.status_code == 400 and "Unknown station" in r.json()["detail"]
    r = client.post("/api/trips", json={"kind": "flight", "date": future_day(4), "number": "FR8346", "dep": "XXX", "arr": "BRI", "dep_time": "06:25"})
    assert r.status_code == 400


def test_leave_estimate_keeps_route_shape(client, mock):
    _home(client)
    mock.tfl_offset_days = -5  # planner answers for the wrong day: fall back to an estimate
    day = future_day(12)
    t = client.post("/api/trips", json={"kind": "flight", "date": day, "number": "FR8346", "dep": "STN", "arr": "BRI",
                                        "dep_time": "06:25"}).json()
    leave = t["options"]["leave"]
    assert leave["estimated"] is True and leave["summary"] == "Central + Stansted Express"
    assert leave["at"] == london(day, "03:33") and leave["minutes"] == 52


def test_failed_route_search_is_not_kept_for_hours(client, mock, monkeypatch):
    journeys, plan = tfl.journeys, transitous.plan

    async def down(*a, **k):
        raise ProviderError("tfl", "HTTP 503: busy", 503)
    monkeypatch.setattr(tfl, "journeys", down)
    monkeypatch.setattr(transitous, "plan", down)
    src = {"name": "A", "lat": 51.51945, "lon": -0.12697}
    dst = {"name": "B", "lat": 51.5178, "lon": -0.0823}
    when = now_utc() + timedelta(days=3)
    first = asyncio.run(routing.route(src, dst, when))
    assert first["options"] == [] and "TfL: HTTP 503" in first["error"]
    monkeypatch.setattr(tfl, "journeys", journeys)
    monkeypatch.setattr(transitous, "plan", plan)
    again = asyncio.run(routing.route(src, dst, when))
    assert again["options"] and again["error"] is None
    n = len(mock.calls)
    assert asyncio.run(routing.route(src, dst, when)) == again and len(mock.calls) == n  # an answer is kept


def test_no_way_home_on_outbound_trip(client, mock):
    _home(client)
    t = client.post("/api/trips", json={"kind": "uk_rail", "date": future_day(3), "dep": "LST", "arr": "SSD",
                                        "dep_time": "04:40", "arr_time": "05:27"}).json()
    rt = client.get(f"/api/trips/{t['id']}/routes").json()
    assert rt["onward"]["routes"] == [] and "away from your saved places" in rt["onward"]["note"]
    assert rt["leave"]["from"] == "Home"
    back = client.post("/api/trips", json={"kind": "uk_rail", "date": future_day(4), "dep": "SSD", "arr": "LST",
                                           "dep_time": "21:30", "arr_time": "22:17"}).json()
    rt = client.get(f"/api/trips/{back['id']}/routes").json()
    assert [x["kind"] for x in rt["onward"]["routes"]] == ["home"]
    # heading home from the airport: no "leave Home by…" and no packing nag, just "train in 20 min"
    assert rt["leave"] is None
    assert [r["kind"] for r in back["reminders"]] == ["departing_soon"]
    out = next(x for x in client.get("/api/trips").json()["trips"] if x["id"] == t["id"])
    assert {r["kind"] for r in client.get(f"/api/trips/{out['id']}").json()["reminders"]} >= {"night_before", "leave"}


def test_export_download_and_app_click_links(client, mock, monkeypatch):
    r = client.get("/api/export?download=1")
    assert r.status_code == 200 and r.headers["content-disposition"].startswith('attachment; filename="naspifly-export-')
    assert "trips" in r.json()
    monkeypatch.setattr(config, "CLICK_URL", "naspifly://open")
    assert reminders.click_url(5) == "naspifly://open/#/trip/5"


def test_transitous_leg_line_prefers_route_name_over_trip_code():
    from app.providers.transitous import _leg_line
    uk = {"displayName": "LE244900", "tripShortName": "LE244900", "routeShortName": "", "routeLongName": "Stansted Express"}
    assert _leg_line(uk) == "Stansted Express"
    it = {"displayName": "FR 9545", "tripShortName": "9545", "routeShortName": "FR", "routeLongName": "Frecciarossa"}
    assert _leg_line(it) == "FR 9545"
    assert _leg_line({"routeShortName": "Elizabeth line"}) == "Elizabeth line"


def test_transitous_drops_itineraries_with_flights():
    from app.providers.transitous import summarize
    walk = {"mode": "WALK", "duration": 300, "from": {"name": "a"}, "to": {"name": "b"}}
    plane = {"mode": "AIRPLANE", "duration": 3600, "displayName": "CAG-BRI", "from": {"name": "BRI"}, "to": {"name": "CAG"}}
    bus = {"mode": "BUS", "duration": 2400, "displayName": "16", "from": {"name": "Aeroporto"}, "to": {"name": "Centrale"}}
    out = summarize({"itineraries": [{"duration": 99999, "legs": [walk, plane]}, {"duration": 3300, "legs": [walk, bus]}]})
    assert [[l["line"] for l in it["legs"] if l["mode"] != "walk"] for it in out] == [["16"]]


def test_flight_stats_without_flight_number_skip_lookups(client, mock):
    trip = {"kind": "flight", "code": "K7XQ2D", "dep_code": "LCY", "arr_code": "FLR",
            "sched_dep": "2027-02-11T13:50:00+00:00", "sched_arr": "2027-02-11T16:10:00+00:00"}
    out = asyncio.run(stats.trip_stats(trip))
    assert out["errors"] == [] and "K7XQ2D" in out["notes"][0]


BA_EMAIL = """Your booking is confirmed
Booking reference: K7XQ2D
Outbound  Thursday 11 February 2027
BA2558  London City (LCY) 13:50  ->  Florence (FLR) 17:10
Return  Sunday 21 February 2027
BA2559  Florence (FLR) 18:30 -> London City (LCY) 19:55
Total £100.00. Postcode SW1A 1AA."""


def test_parse_booking_email():
    from datetime import date
    from app.booking import parse_booking_text
    r = parse_booking_text(BA_EMAIL, today=date(2026, 12, 3))
    assert r["booking_ref"] == "K7XQ2D"
    assert [(f["number"], f["date"], f["dep"], f["arr"], f["dep_time"]) for f in r["flights"]] == [
        ("BA2558", "2027-02-11", "LCY", "FLR", "13:50"), ("BA2559", "2027-02-21", "FLR", "LCY", "18:30")]
    it = parse_booking_text("Codice di prenotazione: K7QX2P\nVolo FR 8346 - gio, 11 feb 2027\n"
                            "Partenza 06:25 Londra Stansted (STN) - Arrivo 10:05 Pisa (PSA)", today=date(2026, 12, 3))
    assert it["booking_ref"] == "K7QX2P" and it["flights"][0]["number"] == "FR8346"
    assert it["flights"][0]["date"] == "2027-02-11"
    assert parse_booking_text("Hello, see you soon", today=date(2026, 12, 3))["flights"] == []
    dotted = parse_booking_text("Flight FR8346 11.02.2027 STN - PSA 06.25 10.05", today=date(2026, 12, 3))["flights"][0]
    assert (dotted["date"], dotted["dep_time"], dotted["arr_time"]) == ("2027-02-11", "06:25", "10:05")


def test_boarding_pass_barcode_image(client):
    import io
    import numpy as np
    import zxingcpp
    from PIL import Image
    bcbp = ("M2SMITH/JOHN          EK7XQ2D LCYBRIBA 2558 351Y012A0042 100"
            "K7XQ2D BRILCYBA 2559 003Y014C0011 100")
    img = zxingcpp.write_barcode_to_image(zxingcpp.create_barcode(bcbp, zxingcpp.BarcodeFormat.PDF417), scale=4)
    buf = io.BytesIO()
    Image.fromarray(np.array(img)).save(buf, "PNG")
    r = client.post("/api/parse/boarding-pass", content=buf.getvalue(), headers={"Content-Type": "image/png"}).json()
    assert [(f["number"], f["seat"], f["booking_ref"], f["dep"]) for f in r["flights"]] == [
        ("BA2558", "12A", "K7XQ2D", "LCY"), ("BA2559", "14C", "K7XQ2D", "BRI")]
    bad = client.post("/api/parse/boarding-pass", content=b"not an image", headers={"Content-Type": "image/png"}).json()
    assert bad["flights"] == [] and bad["error"]


def test_one_run_splits_a_there_and_back_trip():
    from app.italy import one_run
    names = ["TARANTO", "MASSAFRA", "GIOIA DEL COLLE", "BARI CENTRALE", "GIOIA DEL COLLE", "MASSAFRA", "TARANTO"]
    stops = [{"name": n, "arr": f"a{i}", "dep": f"d{i}"} for i, n in enumerate(names)]
    # REG 19826 boarded at Taranto, headsign Bari: it ends at Bari.
    s, b = one_run(stops, 0, "BARI CENTRALE")
    assert [x["name"] for x in s] == names[:4] and b == 0 and s[-1]["dep"] is None and s[-1]["arr"] == "a3"
    # REG 19827 boarded at Bari: it starts there and runs to Taranto.
    s, b = one_run(stops, 3, "TARANTO")
    assert [x["name"] for x in s] == names[3:] and b == 0 and s[0]["arr"] is None and s[0]["dep"] == "d3"
    # Boarded after the turn: Gioia del Colle on the way back, the second time it appears.
    s, b = one_run(stops, 4, "TARANTO")
    assert [x["name"] for x in s] == names[3:] and s[b]["dep"] == "d4"
    # A train that really reverses on the way (headsign elsewhere) keeps all its stops.
    rev = ["BOLOGNA", "FIRENZE RIFREDI", "FIRENZE S.M.N.", "FIRENZE RIFREDI", "PISA CENTRALE"]
    stops2 = [{"name": n, "arr": None, "dep": None} for n in rev]
    assert [x["name"] for x in one_run(stops2, 0, "PISA CENTRALE")[0]] == rev
    # No headsign, no turn: unchanged.
    plain = stops2[:3]
    assert one_run(plain, 1, None) == (plain, 1)


# ------------------------------------------------------------------ time of day, stale leave times, tickets

def test_stale_leave_is_worked_out_again(client, mock, monkeypatch):
    """A leave-by time stored by older code (no version) is replaced the next time the trip is opened."""
    client.post("/api/places", json={"name": "Home", "lat": 51.508, "lon": -0.128, "is_home": True})
    day = future_day(14)
    tid = _flight(client, day, "AZ201", "LCY", "LIN", "10:05", "12:55")
    db.merge_options(tid, {"leave": {"at": f"{day}T07:11:00Z", "legs": [{"mode": "rail", "line": "Mildmay"}],
                                     "for_date": day, "computed_at": iso(now_utc())}})
    assert reminders.leave_stale(db.get_trip(tid))
    calls = []

    async def fake(trip, refresh=False):
        calls.append(trip["id"])
        trip["options"] = db.merge_options(trip["id"], {"leave": {"at": f"{day}T07:10:00Z", "v": reminders.LEAVE_VERSION,
                                                                  "for_date": day, "computed_at": iso(now_utc())}})
        return trip["options"]["leave"]
    monkeypatch.setattr(reminders, "compute_leave", fake)
    client.get(f"/api/trips/{tid}/routes")
    client.get(f"/api/trips/{tid}/routes")
    assert calls == [tid] and not reminders.leave_stale(db.get_trip(tid))


def test_rank_counts_the_wait_at_that_time_of_day():
    when = datetime(2027, 2, 11, 23, 30, tzinfo=UTC)
    train = {"start": "2027-02-12T05:30:00Z", "end": "2027-02-12T05:50:00Z", "minutes": 20,
             "legs": [{"mode": "rail", "line": "R2"}]}
    night_bus = {"start": "2027-02-11T23:45:00Z", "end": "2027-02-12T00:35:00Z", "minutes": 50,
                 "legs": [{"mode": "bus", "line": "N16"}]}
    gone = {"start": "2027-02-11T23:00:00Z", "end": "2027-02-11T23:20:00Z", "minutes": 20,
            "legs": [{"mode": "rail", "line": "R3"}]}
    ranked = routing.rank([train, night_bus, gone], when)
    assert [routing.signature(o) for o in ranked] == [("N16",), ("R2",)]
    assert ranked[1]["wait_min"] == 360 and ranked[0]["wait_min"] == 15
    assert routing.signature(routing.rank([train, night_bus])[0]) == ("R2",)  # without a time: quickest


def test_tickets_for_known_airport_and_fallbacks():
    from app import tickets
    bcn = tickets.for_trip({"kind": "flight", "arr_code": "BCN", "arr_city": "Barcelona"})
    assert bcn["source"] == "known" and bcn["title"] == "Tickets into Barcelona"
    assert any("aerobusbcn.com" in l["url"] for l in bcn["links"])
    routes = [{"options": [{"legs": [{"mode": "walk"}, {"mode": "bus", "agency": "Moovit Bus Co"}]}]}]
    other = tickets.for_trip({"kind": "flight", "arr_code": "XXX", "arr_city": "Nowhere"}, routes)
    assert other["source"] == "operators" and other["links"][0]["name"] == "Moovit Bus Co"
    assert tickets.for_trip({"kind": "flight", "arr_code": "XXX", "arr_city": "Nowhere"})["source"] == "search"
    assert tickets.for_trip({"kind": "uk_rail", "arr_code": "KGX"}) is None
    for code, links in tickets._known().items():
        assert len(code) == 3 and links and all(l["url"].startswith("https://") for l in links)


def test_landed_alert_has_ticket_buttons():
    trip = {"id": 1, "kind": "flight", "code": "VY7821", "arr_code": "BCN", "arr_city": "Barcelona", "dep_tz": "Europe/London"}
    alerts, _ = live.diff_alerts(trip, {"found": True, "dep_act": "x", "arr_act": "x", "arr_delay_now": 2}, {},
                                 {"delay_alert_min": 15})
    landed = alerts[-1]
    assert "arrived" in landed["title"] and landed["actions"][0]["url"] == "https://www.aerobusbcn.com"


def test_boarding_pass_upload_stops_reading_at_the_limit(client, monkeypatch):
    from fastapi import HTTPException
    from starlette.requests import Request
    from app import main
    monkeypatch.setattr(main, "MAX_PASS_BYTES", 1000)
    chunks = []

    async def receive():
        chunks.append(1)
        return {"type": "http.request", "body": b"x" * 400, "more_body": len(chunks) < 50}
    try:
        asyncio.run(main.parse_boarding_pass(Request({"type": "http", "method": "POST", "headers": []}, receive)))
        raise AssertionError("accepted")
    except HTTPException as exc:
        assert exc.status_code == 413 and len(chunks) == 3


# ---------------------------------------------------------------- your plane before take-off, and why it's late

def _today_flight(client):
    up = datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(hours=2)
    r = client.post("/api/trips", json={"kind": "flight", "date": up.astimezone(ZoneInfo("Europe/London")).date().isoformat(),
                                        "number": "FR8346", "dep": "STN", "arr": "BRI",
                                        "dep_time": up.astimezone(ZoneInfo("Europe/London")).strftime("%H:%M")})
    return r.json()["id"]


def test_inbound_plane_and_knock_on_delay(client, mock):
    from app.providers import flightaware
    tid = _today_flight(client)
    before = flightaware.spend_this_month()
    d = client.get(f"/api/trips/{tid}/live?refresh=1").json()
    lv = d["live"]
    assert lv["registration"] == "EI-DCL" and lv["aircraft_type"] == "B738"
    inb = lv["inbound"]
    assert inb["ident"] == "FR8345" and inb["from_code"] == "BRI" and inb["from_lat"] and inb["arr_delay_now"] == 50
    assert round(flightaware.spend_this_month() - before, 3) == 0.01  # the flight, and the one bringing its plane
    ex = d["explain"]
    kinds = [r["kind"] for r in ex["reasons"]]
    assert "inbound" in kinds
    text = next(r["text"] for r in ex["reasons"] if r["kind"] == "inbound")
    assert "comes from Bari as FR8345" in text and "50 min late" in text and "turn it round" in text.replace("Turning it round", "turn it round")
    assert ex["expected_delay"] >= 35  # in at +10 min, 30 min to turn round: leaves ~40 min late
    assert ex["headline"].startswith("Likely to leave about") and "plane is coming in late" in ex["headline"]


def test_map_before_take_off_shows_the_incoming_plane(client, mock):
    tid = _today_flight(client)
    client.get(f"/api/trips/{tid}/live?refresh=1")
    mock.adsb = {"ac": [{"hex": "4ca7b5", "r": "EI-DCL", "flight": "RYR5PL  ", "lat": 47.1, "lon": 5.2, "alt_baro": 36000,
                         "gs": 440.2, "track": 315.4, "seen_pos": 2.1}], "now": 1797523025500, "total": 1}
    m = client.get(f"/api/trips/{tid}/map").json()
    assert not m["airborne"] and m["position"] is None
    ip = m["inbound_position"]
    assert ip["source"] == "adsb.lol" and ip["lat"] == 47.1 and ip["alt_ft"] == 36000 and ip["heading"] == 315 and ip["speed_kt"] == 440
    assert m["inbound"]["ident"] == "FR8345" and m["inbound"]["from_code"] == "BRI"
    assert m["dep"]["code"] == "STN" and m["arr"]["code"] == "BRI" and m["aircraft"]["registration"] == "EI-DCL"
    assert mock.adsb_asked == ["/v2/reg/EI-DCL"]  # the registration only
    client.get(f"/api/trips/{tid}/map")
    assert len(mock.adsb_asked) == 1  # kept a minute
    assert not any(c.url.path.endswith("/position") for c in mock.calls)  # free feed found it: no paid position


def test_inbound_plane_estimated_when_no_feed_sees_it(client, mock, monkeypatch):
    tid = _today_flight(client)
    client.get(f"/api/trips/{tid}/live?refresh=1")
    monkeypatch.setattr(config, "FLIGHTAWARE_API_KEY", "")
    m = client.get(f"/api/trips/{tid}/map").json()
    ip = m["inbound_position"]
    assert ip["estimated"] and ip["source"] == "estimate"
    assert 41 < ip["lat"] < 52  # somewhere between Bari and Stansted


def test_weather_named_as_a_reason(client, mock):
    tid = _today_flight(client)
    mock.metar = [{"icaoId": "EGSS", "reportTime": "2026-12-17T16:00:00.000Z", "visib": 0.25, "wxString": "FG",
                   "wspd": 3, "clouds": [{"cover": "OVC", "base": 100}], "fltCat": "LIFR", "rawOb": "EGSS 171550Z 0400 FG OVC001"}]
    ex = client.get(f"/api/trips/{tid}/live?refresh=1").json()["explain"]
    w = [r["text"] for r in ex["reasons"] if r["kind"] == "weather"]
    assert w and "fog" in w[0] and "visibility 400 m" in w[0] and "departures" in w[0]
    assert any(c.url.host == "aviationweather.gov" and c.url.params["ids"] == "EGSS,LIBD" for c in mock.calls)


def test_pulse_is_small_and_answers_304_when_unchanged(client, mock):
    tid = _airborne_flight(client)
    r = client.get(f"/api/trips/{tid}/pulse")
    assert r.status_code == 200 and len(r.content) < 900
    body = r.json()
    assert body["p"] and len(body["p"]) == 8 and body["t"][2]  # position (and who saw it), and the take-off time
    again = client.get(f"/api/trips/{tid}/pulse", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304 and not again.content


def test_world_geometry_is_served_compressed(client):
    r = client.get("/geo/world.json", headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200 and r.headers.get("content-encoding") == "gzip"
    g = r.json()
    assert g["q"] == 100 and len(g["land"]) > 1000 and len(g["borders"]) > 300


def test_explain_turnaround_by_aircraft():
    from app import explain
    assert explain.turn_minutes("A319") == 30 and explain.turn_minutes("AT76") == 25
    assert explain.turn_minutes("B77W") == 60 and explain.turn_minutes(None) == explain.DEFAULT_TURN


def test_adsb_parse_ignores_stale_reports():
    from app.providers import adsb
    assert adsb.parse({"ac": [{"lat": 1, "lon": 2, "seen_pos": 900}]}) is None
    p = adsb.parse({"ac": [{"lat": 45.4, "lon": 9.3, "alt_baro": "ground", "seen_pos": 3}], "now": 1797523025500})
    assert p["on_ground"] and p["alt_ft"] == 0 and p["at"].endswith("Z")


def test_data_saved_under_the_old_name_is_kept(tmp_path, monkeypatch):
    """An install from when the app was called Puntuale: its data file and journal take the new name on start, with
    what was still only in the journal (the app stopped without closing the database)."""
    import sqlite3
    import subprocess
    import sys
    old, new = tmp_path / "puntuale.db", tmp_path / "naspifly.db"
    stop = (f"import os, sqlite3; c = sqlite3.connect({str(old)!r}); c.execute('PRAGMA journal_mode=WAL'); "
            "c.execute('CREATE TABLE t (x)'); c.execute('INSERT INTO t VALUES (42)'); c.commit(); os._exit(0)")
    subprocess.run([sys.executable, "-c", stop], check=True)
    assert (tmp_path / "puntuale.db-wal").exists()
    monkeypatch.setattr(config, "DB_PATH", str(new))
    monkeypatch.setattr(config, "OLD_DB_PATH", str(old))
    db._take_old_name()
    assert new.exists() and not old.exists() and not (tmp_path / "puntuale.db-wal").exists()
    assert sqlite3.connect(new).execute("SELECT x FROM t").fetchone() == (42,)
    db._take_old_name()  # nothing left to do: the new file stays as it is
    assert new.exists()


def test_old_data_file_still_open_stops_the_start(tmp_path, monkeypatch):
    """The app under its old name still running on the same data: nothing is moved from under it, and the start
    stops saying why."""
    import sqlite3
    import subprocess
    import sys
    import pytest
    old, new = tmp_path / "puntuale.db", tmp_path / "naspifly.db"
    hold = (f"import sqlite3, sys; c = sqlite3.connect({str(old)!r}, isolation_level=None); "
            "c.execute('PRAGMA journal_mode=WAL'); c.execute('CREATE TABLE t (x)'); c.execute('INSERT INTO t VALUES (7)'); "
            "print('open', flush=True); sys.stdin.read()")
    holder = subprocess.Popen([sys.executable, "-c", hold], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "open"
        monkeypatch.setattr(config, "DB_PATH", str(new))
        monkeypatch.setattr(config, "OLD_DB_PATH", str(old))
        with pytest.raises(RuntimeError, match="open in another program"):
            db._take_old_name()
        assert old.exists() and (tmp_path / "puntuale.db-wal").exists() and not new.exists()
    finally:
        holder.communicate("")  # it closes the database and ends
    db._take_old_name()  # closed now: it moves, as one file, with what was in the journal
    assert new.exists() and not old.exists() and not list(tmp_path.glob("puntuale.db*"))
    assert sqlite3.connect(new).execute("SELECT x FROM t").fetchone() == (7,)


def test_new_name_journal_left_behind_stops_the_move(tmp_path, monkeypatch):
    """Gone back to an old version with the file renamed back but its journal left: the old file isn't moved in
    beside a journal that isn't its own."""
    import sqlite3
    import pytest
    old, new = tmp_path / "puntuale.db", tmp_path / "naspifly.db"
    c = sqlite3.connect(old); c.execute("CREATE TABLE t (x)"); c.execute("INSERT INTO t VALUES (3)"); c.commit(); c.close()
    (tmp_path / "naspifly.db-wal").write_bytes(b"not this file's")
    monkeypatch.setattr(config, "DB_PATH", str(new))
    monkeypatch.setattr(config, "OLD_DB_PATH", str(old))
    with pytest.raises(RuntimeError, match="naspifly.db-wal is there without"):
        db._take_old_name()
    assert old.exists() and not new.exists()


def test_old_data_file_error_is_shown_as_it_is(tmp_path, monkeypatch):
    """Something else wrong with the old file (here: not a database at all): SQLite's own error, not a guess."""
    import sqlite3
    import pytest
    old, new = tmp_path / "puntuale.db", tmp_path / "naspifly.db"
    old.write_bytes(b"x" * 4096)
    monkeypatch.setattr(config, "DB_PATH", str(new))
    monkeypatch.setattr(config, "OLD_DB_PATH", str(old))
    with pytest.raises(sqlite3.DatabaseError, match="not a database"):
        db._take_old_name()
    assert old.exists() and not new.exists()


def test_old_data_file_beside_the_new_one_is_left_alone(tmp_path, monkeypatch, caplog):
    """Both there (after going back to a version from before the rename): the new one is used, the old one is
    kept as it is and named in the log."""
    import sqlite3
    old, new = tmp_path / "puntuale.db", tmp_path / "naspifly.db"
    for path, x in ((old, 1), (new, 2)):
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE t (x)"); c.execute("INSERT INTO t VALUES (?)", (x,)); c.commit(); c.close()
    monkeypatch.setattr(config, "DB_PATH", str(new))
    monkeypatch.setattr(config, "OLD_DB_PATH", str(old))
    with caplog.at_level("WARNING", logger="naspifly.db"):
        db._take_old_name()
    assert "puntuale.db is also there" in caplog.text
    assert sqlite3.connect(old).execute("SELECT x FROM t").fetchone() == (1,)
    assert sqlite3.connect(new).execute("SELECT x FROM t").fetchone() == (2,)
