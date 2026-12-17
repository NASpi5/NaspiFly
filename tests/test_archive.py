"""The archive of trips taken, the map of where you've been, and the year in travel."""
import asyncio
from datetime import timedelta
from zoneinfo import ZoneInfo

from app import archive, db, live, lookup, refdata, scheduler, stats, wrapped
from app.util import haversine_km, iso, now_utc, parse_dt


def _london_day(days_ago):
    return (now_utc() - timedelta(days=days_ago)).astimezone(ZoneInfo("Europe/London")).date().isoformat()


def _trip(day, number="AZ201", dep="LCY", arr="LIN", dep_time="10:05", arr_time="12:55", **more):
    t = lookup.manual_flight(number, day, dep, arr, dep_time, arr_time)
    t.update({"operator": "ITA Airways", "seat": "12A", "booking_ref": "K7XQ2D", **more})
    return db.save_trip(t)


def _landed(tid, dep_late=20, arr_late=12, **more):
    trip = db.get_trip(tid)
    sd, sa = parse_dt(trip["sched_dep"]), parse_dt(trip["sched_arr"])
    live.store(tid, {"source": "flightaware", "found": True, "status": "Arrived / Gate Arrival", "cancelled": False,
                     "diverted": False, "dep_sched": iso(sd), "dep_act": iso(sd + timedelta(minutes=dep_late)),
                     "arr_sched": iso(sa), "arr_act": iso(sa + timedelta(minutes=arr_late)),
                     "dep_delay_now": dep_late, "arr_delay_now": arr_late, "gate": "8", "terminal": None,
                     "baggage": "4", "registration": "EI-DRA", "aircraft_type": "A320",
                     "inbound": {"ident": "AZ200"}, **more})


def _rows():
    return db.rows("SELECT * FROM archive ORDER BY id")


# ------------------------------------------------------------------ rows from trips

def test_past_flight_is_archived_with_what_really_happened(client, mock):
    day = _london_day(1)
    tid = _trip(day)
    _landed(tid)
    soon = _trip(_london_day(-3))  # still to come
    r = client.get("/api/archive").json()
    assert len(r["trips"]) == 1 and r["years"] == [int(day[:4])]
    a = r["trips"][0]
    trip = db.get_trip(tid)
    assert (a["trip_id"], a["kind"], a["code"], a["source"], a["year"]) == (tid, "flight", "AZ201", "trip", int(day[:4]))
    assert (a["dep_country"], a["arr_country"], a["operator"]) == ("GB", "IT", "ITA Airways")
    assert a["act_dep"] == iso(parse_dt(trip["sched_dep"]) + timedelta(minutes=20))
    assert a["act_arr"] == iso(parse_dt(trip["sched_arr"]) + timedelta(minutes=12))
    assert (a["dep_delay"], a["arr_delay"], a["cancelled"], a["diverted"]) == (20, 12, False, False)
    # Gate to gate as it really went: 2 h 50 min on the clock less the hour between London and Milan, 8 min less late.
    assert a["minutes"] == 110 - 8
    lcy, lin = refdata.airport("LCY"), refdata.airport("LIN")
    assert a["distance_km"] == round(haversine_km(lcy["lat"], lcy["lon"], lin["lat"], lin["lon"]), 1)
    assert (a["gate"], a["aircraft_type"], a["registration"], a["seat"], a["booking_ref"]) == \
        ("8", "A320", "EI-DRA", "12A", "K7XQ2D")
    assert a["extra"] == {"baggage": "4", "inbound": "AZ200"}
    # Asking again adds nothing.
    assert archive.archive_finished() == 1  # the row is refreshed, not added
    assert len(_rows()) == 1 and not any(r["trip_id"] == soon for r in _rows())
    # Live data that comes in late still reaches the row for two days, then it is left alone.
    _landed(tid, baggage="5")
    archive.archive_finished()
    assert archive.list_rows()[0]["extra"]["baggage"] == "5"
    db.execute("UPDATE archive SET created_at=?", (iso(now_utc() - timedelta(days=3)),))
    _landed(tid, baggage="6")
    assert archive.archive_finished() == 0
    assert archive.list_rows()[0]["extra"]["baggage"] == "5"
    # Deleting the trip keeps what you did.
    assert client.delete(f"/api/trips/{tid}").json()["ok"]
    rows = client.get("/api/archive").json()["trips"]
    assert len(rows) == 1 and rows[0]["trip_id"] is None and rows[0]["code"] == "AZ201"


def test_trip_is_archived_only_once_it_is_well_over(client, mock):
    now = now_utc()
    t = lookup.manual_flight("AZ201", _london_day(0), "LCY", "LIN", "10:05", None)
    t.update({"sched_dep": iso(now - timedelta(hours=4)), "sched_arr": iso(now - timedelta(hours=1))})
    tid = db.save_trip(t)
    assert archive.archive_finished() == 0  # in an hour ago: the last live poll may still be to come
    assert archive.archive_finished(now + timedelta(hours=1, minutes=5)) == 1
    # Running late: it waits for the late arrival.
    late = db.save_trip({**t, "code": "AZ203"})
    live.store(late, {"found": True, "dep_act": iso(now - timedelta(hours=4)), "arr_est": iso(now + timedelta(hours=1))})
    archive.archive_finished(now + timedelta(hours=1, minutes=5))
    assert [r["trip_id"] for r in _rows()] == [tid]
    archive.archive_finished(now + timedelta(hours=3, minutes=5))
    assert [r["trip_id"] for r in _rows()] == [tid, late]


def test_delays_from_history_when_live_status_missed_the_run(client, mock):
    day = _london_day(2)
    tid = _trip(day)
    trip = db.get_trip(tid)
    sd, sa = parse_dt(trip["sched_dep"]), parse_dt(trip["sched_arr"])
    live.store(tid, {"source": "flightaware", "found": True, "status": "Scheduled", "dep_delay_now": 30})
    obs = {"kind": "flight", "key": "AZ201", "service_date": day, "dep_code": "LCY", "arr_code": "LIN",
           "sched_dep": iso(sd), "sched_arr": iso(sa), "act_dep": iso(sd + timedelta(minutes=7)),
           "act_arr": iso(sa - timedelta(minutes=3)), "dep_delay": 7, "arr_delay": -3, "source": "flightaware"}
    db.upsert_observation({**obs, "dep_delay": 99, "source_id": "older"})
    db.execute("UPDATE observations SET fetched_at='2020-01-01T00:00:00Z'")
    db.upsert_observation({**obs, "source_id": "newer"})
    plain = _trip(day, number="BA2490", dep="LGW", arr="BRI", dep_time="14:00", arr_time="17:30")
    assert archive.archive_finished() == 2
    by_trip = {r["trip_id"]: r for r in archive.list_rows()}
    a, b = by_trip[tid], by_trip[plain]
    # The estimate of 30 min was never a departure; the history says what happened.
    assert (a["dep_delay"], a["arr_delay"]) == (7, -3)
    assert a["act_dep"] == obs["act_dep"] and a["minutes"] == 110 - 10
    # Nothing known at all: no delays, scheduled times only.
    assert (b["dep_delay"], b["arr_delay"], b["act_dep"]) == (None, None, None)
    assert b["minutes"] == 150 and b["arr_country"] == "IT"


def test_cancelled_train_and_deleted_entry(client, mock):
    day = _london_day(3)
    lst, ssd = refdata.station("LST"), refdata.station("SSD")
    tid = db.save_trip(lookup.uk_train("LST", "SSD", day, "08:30", "09:17"))
    live.store(tid, {"source": "ldb", "found": True, "status": "Cancelled", "cancelled": True, "platform": "9"})
    archive.archive_finished()
    a = archive.list_rows()[0]
    assert (a["kind"], a["cancelled"], a["dep_country"], a["arr_country"], a["minutes"]) == ("uk_rail", True, "GB", "GB", 47)
    assert a["extra"] == {"platform": "9"} and a["gate"] is None
    assert a["distance_km"] == round(haversine_km(lst["lat"], lst["lon"], ssd["lat"], ssd["lon"]), 1)
    # Deleted from the archive: it stays out, though the trip is still there.
    assert client.delete(f"/api/archive/{a['id']}").json()["ok"]
    assert client.delete(f"/api/archive/{a['id']}").status_code == 404
    assert archive.archive_finished() == 0 and client.get("/api/archive").json() == {"trips": [], "years": []}
    assert db.get_trip(tid)["options"]["archive_hidden"] is True


def test_hourly_job_archives_finished_trips(client, mock):
    tid = _trip(_london_day(4))
    asyncio.run(scheduler.maintenance())
    assert [r["trip_id"] for r in _rows()] == [tid]


# ------------------------------------------------------------------ flights typed in by hand

def test_add_past_flight_by_hand(client, mock):
    def add(**kw):
        return client.post("/api/archive", json={"date": "2025-06-14", "dep": "LCY", "arr": "LIN", **kw})
    r = add(dep="XXX")
    assert r.status_code == 400 and "Unknown airport XXX" in r.json()["detail"]
    r = add(date=(now_utc() + timedelta(days=3)).date().isoformat())
    assert r.status_code == 400 and "still to come" in r.json()["detail"]
    for bad, says in ((dict(date="14/06/2025"), "date like"), (dict(arr="EGLC"), "same airport"),
                      (dict(number="K7XQ2D"), "flight number"), (dict(dep_time="25:99"), "times like"),
                      (dict(dep_time="ten"), "times like")):
        r = add(**bad)
        assert r.status_code == 400 and says in r.json()["detail"], (bad, r.text)
    assert db.rows("SELECT * FROM archive") == []
    r = add(dep="eglc", number="az 201", dep_time="10:05", arr_time="12:55", seat="3C", notes="Window, Alps clear")
    assert r.status_code == 200, r.text
    a = r.json()
    assert (a["source"], a["trip_id"], a["kind"], a["code"], a["dep_code"], a["arr_code"]) == \
        ("manual", None, "flight", "AZ201", "LCY", "LIN")
    assert (a["sched_dep"], a["sched_arr"], a["minutes"]) == ("2025-06-14T09:05:00Z", "2025-06-14T10:55:00Z", 110)
    assert (a["dep_country"], a["arr_country"], a["arr_tz"], a["year"], a["airline_icao"]) == ("GB", "IT", "Europe/Rome", 2025, "ITY")
    assert a["seat"] == "3C" and a["extra"] == {"notes": "Window, Alps clear"} and a["distance_km"] > 900
    assert (a["dep_delay"], a["act_dep"], a["cancelled"]) == (None, None, False)
    # Just the date and the airports is enough.
    b = add(date="2024-02-29", dep="LIN", arr="LCY").json()
    assert (b["code"], b["sched_dep"], b["minutes"], b["year"]) == (None, None, None, 2024)
    assert add(date="20250301").json()["local_date"] == "2025-03-01"
    assert client.get("/api/archive").json()["years"] == [2025, 2024]
    assert [t["id"] for t in client.get("/api/archive?year=2024").json()["trips"]] == [b["id"]]


# ------------------------------------------------------------------ the map

def _row(day, dep, arr, kind="flight", **more):
    """An archive row straight in, ends from the reference data (Italian stations: no coordinates)."""
    r = {"kind": kind, "local_date": day, "source": "manual"}
    for side, code in (("dep", dep), ("arr", arr)):
        if kind == "flight":
            p = refdata.airport(code)
            r.update({f"{side}_code": p["iata"], f"{side}_name": p["name"], f"{side}_city": p["city"],
                      f"{side}_country": p["country"], f"{side}_lat": p["lat"], f"{side}_lon": p["lon"],
                      f"{side}_tz": p["tz"]})
        elif kind == "uk_rail":
            p = refdata.station(code)
            r.update({f"{side}_code": p["crs"], f"{side}_name": p["name"], f"{side}_country": "GB",
                      f"{side}_lat": p["lat"], f"{side}_lon": p["lon"], f"{side}_tz": "Europe/London"})
        else:
            r.update({f"{side}_code": None, f"{side}_name": code, f"{side}_country": "IT", f"{side}_tz": "Europe/Rome"})
    r["distance_km"] = archive._distance(r)
    r.update(more)
    return archive.insert(r)


def test_map_groups_routes_and_counts_totals(client, mock):
    a = _row("2025-03-07", "LCY", "LIN")
    b = _row("2025-06-14", "LCY", "LIN")
    c = _row("2025-06-18", "LIN", "LCY")
    _row("2025-12-01", "LCY", "LIN", cancelled=1)
    t = _row("2025-06-20", "LST", "SSD", kind="uk_rail")
    _row("2025-07-02", "Milano Centrale", "Bari Centrale", kind="it_rail")
    _row("2024-11-02", "LCY", "AMS")
    m = client.get("/api/archive/map?year=2025").json()
    routes = {(r["dep"]["code"], r["arr"]["code"]): r for r in m["routes"]}
    assert set(routes) == {("LCY", "LIN"), ("LIN", "LCY"), ("LST", "SSD")}
    first = m["routes"][0]
    assert (first["dep"]["code"], first["arr"]["code"], first["count"], first["ids"]) == ("LCY", "LIN", 2, [a, b])
    assert first["kinds"] == ["flight"] and first["last_date"] == "2025-06-14"
    assert first["dep"]["city"] == "London" and first["dep"]["lat"] == refdata.airport("LCY")["lat"]
    assert routes[("LST", "SSD")]["kinds"] == ["uk_rail"] and routes[("LIN", "LCY")]["ids"] == [c]
    places = {(p["kind"], p["code"]): p["visits"] for p in m["airports"]}
    assert places == {("airport", "LCY"): 3, ("airport", "LIN"): 3, ("station", "LST"): 1, ("station", "SSD"): 1}
    lcy = next(p for p in m["airports"] if p["code"] == "LCY")
    assert (lcy["name"], lcy["country"]) == (refdata.airport("LCY")["name"], "GB")
    rows = {r["id"]: r for r in archive.list_rows(2025)}
    km = round(sum(rows[i]["distance_km"] for i in (a, b, c, t)))
    # The Italian train can't be drawn but was taken; the cancelled flight wasn't.
    assert m["totals"] == {"trips": 5, "flights": 3, "trains": 2, "cancelled": 1, "km": km, "airports": 2, "countries": 2}
    f = client.get("/api/archive/map?year=2025&kind=flight").json()
    assert [r["count"] for r in f["routes"]] == [2, 1] and {p["kind"] for p in f["airports"]} == {"airport"}
    assert f["totals"]["trips"] == 3 and f["totals"]["cancelled"] == 1
    every = client.get("/api/archive/map").json()
    assert every["totals"]["airports"] == 3 and every["totals"]["countries"] == 3
    assert client.get("/api/archive/map?kind=boat").status_code == 422


# ------------------------------------------------------------------ the year in travel

def _w(i, kind, dep, arr, day, sched_dep, tz, km, minutes, countries, **more):
    return {"id": i, "trip_id": None, "kind": kind, "code": more.pop("code", None),
            "dep_code": dep, "arr_code": arr, "dep_name": f"{dep} airport", "arr_name": f"{arr} airport",
            "dep_city": None, "arr_city": None, "dep_country": countries[0], "arr_country": countries[1],
            "dep_tz": tz, "local_date": day, "sched_dep": sched_dep, "act_dep": None, "distance_km": km,
            "minutes": minutes, "cancelled": False, "operator": None, "airline_icao": None, "aircraft_type": None,
            "dep_delay": None, "arr_delay": None, **more}


YEAR = [
    _w(1, "flight", "LCY", "LIN", "2025-03-07", "2025-03-07T06:50:00Z", "Europe/London", 960, 130, ("GB", "IT"),
       operator="ITA Airways", aircraft_type="A320", dep_delay=20, arr_delay=12, code="AZ201"),
    _w(2, "flight", "LIN", "LCY", "2025-03-10", "2025-03-10T18:30:00Z", "Europe/Rome", 960, 135, ("IT", "GB"),
       operator="ITA Airways", aircraft_type="A320", dep_delay=5, arr_delay=2),
    _w(3, "flight", "LCY", "LIN", "2025-06-14", "2025-06-14T06:15:00Z", "Europe/London", 960, 125, ("GB", "IT"),
       operator="ITA Airways", aircraft_type="A20N", dep_delay=50, arr_delay=45, code="AZ203"),
    _w(4, "flight", "LCY", "AMS", "2025-09-05", "2025-09-05T20:10:00Z", "Europe/London", 320, 70, ("GB", "NL"),
       airline_icao="KLM", aircraft_type="E190", arr_delay=-4),
    _w(5, "uk_rail", "LST", "SSD", "2025-06-20", "2025-06-20T07:30:00Z", "Europe/London", 60, 47, ("GB", "GB"),
       dep_delay=2, arr_delay=3),
    _w(6, "flight", "LCY", "LIN", "2025-12-01", "2025-12-01T07:00:00Z", "Europe/London", 960, 130, ("GB", "IT"),
       operator="ITA Airways", cancelled=True),
]
BEFORE = [_w(0, "flight", "LCY", "LIN", "2024-11-02", "2024-11-02T07:00:00Z", "Europe/London", 960, 130, ("GB", "IT"))]


def test_wrapped_numbers():
    w = wrapped.build(2025, YEAR, BEFORE)
    assert (w["year"], w["ready"], w["trips"], w["flights"], w["trains"], w["cancelled"]) == (2025, True, 5, 4, 1, 1)
    assert (w["km_flown"], w["km_rail"], w["earth_laps"], w["moon_pct"], w["hours_air"]) == (3200, 60, 0.08, 0.8, 7.7)
    assert [(a["code"], a["visits"]) for a in w["airports"]] == [("LCY", 4), ("LIN", 3), ("AMS", 1)]
    assert w["top_airport"]["code"] == "LCY" and w["top_airport"]["name"] == "LCY airport"
    assert w["countries"] == ["GB", "IT", "NL"] and w["new_countries"] == ["NL"]
    assert w["top_route"] == {"route": "LCY → LIN", "count": 2, "kind": "flight"}  # the cancelled one wasn't flown
    assert w["top_airline"] == {"name": "ITA Airways", "count": 3}
    assert (w["longest"]["km"], w["longest"]["route"]) == (960, "LCY → LIN")
    assert (w["shortest"]["km"], w["shortest"]["route"], w["shortest"]["date"]) == (320, "LCY → AMS", "2025-09-05")
    # 12, 2, -4 within 15 min; the train 3 within 5; 45 late. Only arrivals add to the minutes lost.
    p = w["punctuality"]
    assert (p["n_with_data"], p["on_time_pct"], p["total_delay_min"]) == (5, 80.0, 62)
    assert (p["most_delayed"]["id"], p["most_delayed"]["delay_min"], p["most_delayed"]["code"]) == (3, 45, "AZ203")
    assert (w["earliest"]["time"], w["earliest"]["id"]) == ("06:50", 1)
    assert (w["latest"]["time"], w["latest"]["id"]) == ("21:10", 4)
    assert w["busiest_month"] == {"month": 3, "name": "March", "count": 2}  # June ties, March came first
    assert w["aircraft"] == [{"type": "A320", "count": 2}, {"type": "A20N", "count": 1}, {"type": "E190", "count": 1}]
    assert (w["first"]["id"], w["first"]["route"], w["last"]["id"]) == (1, "LCY → LIN", 4)
    assert w["persona"] == {"name": "Early bird", "why": "2 of your 5 trips left before 8 in the morning."}
    # Nothing from before: no telling what's new.
    assert wrapped.build(2025, YEAR, [])["new_countries"] is None


def test_wrapped_personas_and_empty_year():
    def year(*trips):
        return wrapped.build(2025, [_w(i, *t) for i, t in enumerate(trips)], [])["persona"]
    tue = [("flight", "LCY", "LIN", "2025-03-04", "2025-03-04T10:00:00Z", "Europe/London", 960, 130, ("GB", "IT"))] * 3
    back = ("flight", "LIN", "LCY", "2025-03-05", "2025-03-05T11:00:00Z", "Europe/Rome", 960, 130, ("IT", "GB"))
    assert year(*tue, back) == {"name": "Commuter", "why": "LCY → LIN was 3 of your 4 trips."}
    night = ("flight", "LCY", "AMS", "2025-04-08", "2025-04-08T20:30:00Z", "Europe/London", 320, 70, ("GB", "NL"))
    assert year(night, back)["name"] == "Night owl"
    assert year(night)["why"] == "Your only trip left at 8 in the evening or later."
    fri = ("flight", "LCY", "LIN", "2025-03-07", "2025-03-07T12:00:00Z", "Europe/London", 960, 130, ("GB", "IT"))
    assert year(fri, fri[:3] + ("2025-03-08", "2025-03-08T12:00:00Z") + fri[5:], back) == \
        {"name": "Weekender", "why": "2 of your 3 trips started on a Friday, Saturday or Sunday."}
    places = [("GB", "FR"), ("FR", "DE"), ("DE", "AT"), ("AT", "CH"), ("CH", "GB")]
    tour = [("flight", f"A{i}", f"B{i}", f"2025-05-0{i + 5}", f"2025-05-0{i + 5}T11:00:00Z", "Europe/London", 500, 60, c)
            for i, c in enumerate(places[:4])]  # Monday to Thursday, midday, never the same route
    assert year(*tour[:3]) == {"name": "Traveller", "why": "3 trips, and no one habit stood out."}
    assert year(*tour) == {"name": "Explorer", "why": "Your trips took in 5 countries."}
    w = wrapped.build(2025, [YEAR[-1]], BEFORE)
    assert (w["ready"], w["trips"], w["cancelled"], w["persona"], w["km_flown"], w["punctuality"]) == \
        (False, 0, 1, None, None, None)
    assert (w["airports"], w["countries"], w["top_route"], w["first"], w["busiest_month"]) == ([], [], None, None, None)


def test_wrapped_endpoint(client, mock):
    for r in YEAR + BEFORE:
        p = refdata.airport(r["dep_code"]) if r["kind"] == "flight" else None
        q = refdata.airport(r["arr_code"]) if r["kind"] == "flight" else None
        row = {**{k: v for k, v in r.items() if k != "id"}, "source": "manual"}
        if p and q:
            row.update({"dep_lat": p["lat"], "dep_lon": p["lon"], "arr_lat": q["lat"], "arr_lon": q["lon"]})
        archive.insert(row)
    w = client.get("/api/wrapped/2025").json()
    assert (w["year"], w["ready"], w["trips"], w["new_countries"], w["persona"]["name"]) == (2025, True, 5, ["NL"], "Early bird")
    assert w["map"]["totals"]["flights"] == 4 and w["map"]["totals"]["cancelled"] == 1
    assert {(r["dep"]["code"], r["arr"]["code"]) for r in w["map"]["routes"]} == {("LCY", "LIN"), ("LIN", "LCY"), ("LCY", "AMS")}
    empty = client.get("/api/wrapped/2019").json()
    assert empty["ready"] is False and empty["map"]["routes"] == [] and empty["persona"] is None
    assert client.get("/api/wrapped/12").status_code == 404


# ------------------------------------------------------------------ your data

def test_export_and_wipe_include_the_archive(client, mock):
    client.post("/api/archive", json={"date": "2025-06-14", "dep": "LCY", "arr": "LIN", "notes": "Alps"})
    tid = _trip(_london_day(5))
    exported = client.get("/api/export").json()["archive"]
    assert len(exported) == 2 and {r["source"] for r in exported} == {"manual", "trip"}
    assert next(r for r in exported if r["source"] == "manual")["extra"] == {"notes": "Alps"}
    assert next(r for r in exported if r["source"] == "trip")["trip_id"] == tid
    assert client.post("/api/wipe", json={"confirm": "DELETE"}).json()["ok"]
    assert db.rows("SELECT * FROM archive") == [] and client.get("/api/archive").json()["trips"] == []


# ------------------------------------------------------------------ deleted or moved trips

def test_trip_deleted_soon_after_landing_is_archived(client, mock):
    now = now_utc().replace(microsecond=0)
    t = lookup.manual_flight("AZ201", _london_day(0), "LCY", "LIN", "10:05", None)
    t.update({"sched_dep": iso(now - timedelta(hours=3)), "sched_arr": iso(now - timedelta(minutes=30))})
    tid = db.save_trip(t)
    hidden = db.save_trip({**t, "code": "AZ203"})
    db.merge_options(hidden, {"archive_hidden": True})
    db.execute("UPDATE trips SET created_at=?", (iso(now - timedelta(days=5)),))  # added when it was booked
    assert archive.archive_finished() == 0  # in half an hour ago: the hourly job would still wait
    assert client.delete(f"/api/trips/{tid}").json()["ok"]
    rows = _rows()
    assert len(rows) == 1 and rows[0]["trip_id"] is None and rows[0]["code"] == "AZ201"
    # Still to come, its entry deleted from the archive before, or added when it was already over (the wrong day,
    # put right by deleting it and adding it again): deleting the trip adds nothing.
    soon = _trip(_london_day(-3))
    slip = db.save_trip({**t, "code": "AZ205"})
    for other in (soon, hidden, slip):
        assert client.delete(f"/api/trips/{other}").json()["ok"]
    assert len(_rows()) == 1
    assert client.delete("/api/trips/99999").json()["ok"]  # nothing there: as before


def test_moved_trip_is_archived_again_for_its_new_day(client, mock):
    tid = _trip(_london_day(1))  # typed with the wrong day: archived at once
    _landed(tid)
    archive.archive_finished()
    assert [r["local_date"] for r in _rows()] == [_london_day(1)]
    # A new arrival time only: the same run, the entry stays.
    client.put(f"/api/trips/{tid}", json={"arr_time": "13:05"})
    assert len(_rows()) == 1
    later = _london_day(-3)
    assert client.put(f"/api/trips/{tid}", json={"date": later}).status_code == 200
    assert _rows() == []  # the old day's entry no longer stands for the trip
    assert archive.archive_finished() == 0  # and the new day is still to come
    trip = db.get_trip(tid)
    _landed(tid, dep_late=5, arr_late=0)
    assert archive.archive_finished(parse_dt(trip["sched_arr"]) + timedelta(hours=2, minutes=5)) == 1
    rows = _rows()
    assert len(rows) == 1 and (rows[0]["trip_id"], rows[0]["local_date"], rows[0]["dep_delay"]) == (tid, later, 5)


def test_moved_after_a_cancellation_keeps_the_cancellation(client, mock):
    tid = _trip(_london_day(2))
    live.store(tid, {"source": "flightaware", "found": True, "status": "Cancelled", "cancelled": True})
    archive.archive_finished()
    assert [(r["trip_id"], r["cancelled"]) for r in _rows()] == [(tid, 1)]
    later = _london_day(-3)  # rebooked onto a flight three days on
    client.put(f"/api/trips/{tid}", json={"date": later})
    assert [(r["trip_id"], r["cancelled"]) for r in _rows()] == [(None, 1)]
    _landed(tid)
    trip = db.get_trip(tid)
    archive.archive_finished(parse_dt(trip["sched_arr"]) + timedelta(hours=3))
    assert [(r["trip_id"], r["cancelled"], r["local_date"]) for r in _rows()] == \
        [(None, 1, _london_day(2)), (tid, 0, later)]


def test_british_train_keeps_the_delay_the_board_last_showed(client, mock):
    day = _london_day(1)
    on_board = db.save_trip(lookup.uk_train("LST", "SSD", day, "08:30", "09:17"))
    live.store(on_board, {"source": "ldb", "found": True, "status": "Expected 08:38", "cancelled": False,
                          "dep_delay_now": 8, "arr_delay_now": 6, "platform": "9"})
    # The board read long before it left was a guess: nothing taken from it.
    early = db.save_trip(lookup.uk_train("LST", "SSD", day, "10:30", "11:17"))
    live.store(early, {"source": "ldb", "found": True, "status": "Expected 10:52", "cancelled": False,
                       "dep_delay_now": 22, "arr_delay_now": 20})
    db.execute("UPDATE live SET fetched_at=? WHERE trip_id=?",
               (iso(parse_dt(db.get_trip(early)["sched_dep"]) - timedelta(hours=1)), early))
    # The history, when it has the run, is what happened.
    seen = db.save_trip(lookup.uk_train("LST", "SSD", day, "12:30", "13:17"))
    trip = db.get_trip(seen)
    live.store(seen, {"source": "ldb", "found": True, "status": "On time", "cancelled": False,
                      "dep_delay_now": 0, "arr_delay_now": 0})
    db.upsert_observation({"kind": "uk_rail", "key": stats.trip_key(trip), "service_date": day, "dep_code": "LST",
                           "arr_code": "SSD", "sched_dep": trip["sched_dep"], "sched_arr": trip["sched_arr"],
                           "act_dep": iso(parse_dt(trip["sched_dep"]) + timedelta(minutes=2)),
                           "act_arr": iso(parse_dt(trip["sched_arr"]) + timedelta(minutes=4)),
                           "dep_delay": 2, "arr_delay": 4, "source": "hsp", "source_id": "202612150001"})
    archive.archive_finished()
    by_trip = {r["trip_id"]: r for r in archive.list_rows()}
    a, b, c = by_trip[on_board], by_trip[early], by_trip[seen]
    assert (a["dep_delay"], a["arr_delay"], a["act_dep"], a["act_arr"]) == (8, 6, None, None)
    assert a["extra"] == {"platform": "9", "delay_from": "board"}
    assert (b["dep_delay"], b["arr_delay"], b["extra"]) == (None, None, {})
    assert (c["dep_delay"], c["arr_delay"], c["act_dep"]) == (2, 4, iso(parse_dt(trip["sched_dep"]) + timedelta(minutes=2)))
    assert "delay_from" not in c["extra"]


def test_add_past_flight_from_long_ago_is_refused_plainly(client, mock):
    for body in ({"date": "1025-06-14", "dep": "LCY", "arr": "LIN"},
                 {"date": "0001-01-01", "dep": "LIN", "arr": "LCY", "dep_time": "00:30"}):
        r = client.post("/api/archive", json=body)
        assert r.status_code == 400 and "1900" in r.json()["detail"], r.text
    assert client.get("/api/archive").json()["years"] == []
    assert client.post("/api/archive", json={"date": "1990-06-14", "dep": "LCY", "arr": "LIN"}).status_code == 200


def test_wrapped_persona_counts_only_the_trips_with_a_time():
    untimed = [_w(i, "flight", "LCY", "LIN", f"2025-03-{i + 3:02d}", None, "Europe/London", 960, None, ("GB", "IT"))
               for i in range(9)]  # Monday to Wednesday and on: typed in with the date only
    early = _w(20, "flight", "LCY", "AMS", "2025-04-08", "2025-04-08T05:10:00Z", "Europe/London", 320, 70, ("GB", "NL"))
    w = wrapped.build(2025, untimed + [early], [])
    assert w["persona"]["name"] not in ("Early bird", "Night owl")
    # With most trips timed, it says how many had a time.
    timed = [_w(30 + i, "flight", "LCY", "AMS", f"2025-04-{8 + i:02d}", f"2025-04-{8 + i:02d}T{h}:10:00Z", "Europe/London",
                320, 70, ("GB", "NL")) for i, h in enumerate(("05", "05", "05", "11"))]
    w = wrapped.build(2025, untimed[:2] + timed, [])
    assert w["persona"] == {"name": "Early bird", "why": "Of the 4 trips with a departure time, 3 left before 8 in the morning."}
