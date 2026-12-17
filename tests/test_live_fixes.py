"""The live map and the 'why is it late' box: what the free feeds are told, planes that aren't coming, trains in
train words, no forecast already in the past, pushback isn't take-off, and feeds that fail or hang."""
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app import config, db, explain, live
from app.providers import adsb
from app.util import iso, now_utc, parse_dt

UTC = timezone.utc
FEEDS = ("api.adsb.lol", "opendata.adsb.fi")
NOW_MS = 1797523025500
EMPTY = {"ac": [], "msg": "No error", "now": NOW_MS, "total": 0}


def _seen(lat=47.1, lon=5.2):
    return {"ac": [{"hex": "4ca7b5", "flight": "RYR5PL  ", "lat": lat, "lon": lon, "alt_baro": 36000, "gs": 440.2,
                    "track": 315.4, "seen_pos": 2.1}], "now": NOW_MS, "total": 1}


def _today_flight(client):
    """Today's FR8346 from Stansted, two hours from now: the FlightAware fixture's upcoming flight."""
    up = datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(hours=2)
    lon = up.astimezone(ZoneInfo("Europe/London"))
    r = client.post("/api/trips", json={"kind": "flight", "date": lon.date().isoformat(), "number": "FR8346",
                                        "dep": "STN", "arr": "BRI", "dep_time": lon.strftime("%H:%M")})
    return r.json()["id"]


def _inbound(mock, **change):
    """The flight bringing the plane in, changed."""
    base = mock.fa_inbound
    mock.fa_inbound = lambda: {**base(), **change}


def _upcoming(mock, **change):
    """Your own flight today, changed."""
    base = mock.fa_flights

    def flights():
        d = base()
        d["flights"][-1].update(change)
        return d
    mock.fa_flights = flights


def _hosts(mock, *names):
    return [c.url.host for c in mock.calls if c.url.host in names]


def _paid_positions(mock):
    return [c for c in mock.calls if c.url.path.endswith("/position")]


def _flight(dep_in_min, now):
    return {"kind": "flight", "code": "FR8346", "dep_code": "STN", "arr_code": "BRI", "dep_tz": "Europe/London",
            "arr_tz": "Europe/Rome", "sched_dep": iso(now + timedelta(minutes=dep_in_min)),
            "sched_arr": iso(now + timedelta(minutes=dep_in_min + 160))}


def _train(kind, dep_in_min, now):
    zone = "Europe/London" if kind == "uk_rail" else "Europe/Rome"
    return {"kind": kind, "dep_tz": zone, "arr_tz": zone, "sched_dep": iso(now + timedelta(minutes=dep_in_min)),
            "sched_arr": iso(now + timedelta(minutes=dep_in_min + 70))}


def _texts(ex):
    return " ".join([ex["headline"]] + [r["text"] for r in ex["reasons"]])


# ---------------------------------------------------------------- what the free feeds are told

def test_plane_and_weather_feeds_get_no_contact(client, mock):
    tid = _today_flight(client)
    client.get(f"/api/trips/{tid}/live?refresh=1")
    mock.adsb_by_host = {"api.adsb.lol": EMPTY}
    mock.adsb = _seen()
    client.get(f"/api/trips/{tid}/map")
    asked = [c for c in mock.calls if c.url.host in FEEDS + ("aviationweather.gov",)]
    assert {c.url.host for c in asked} == {"api.adsb.lol", "opendata.adsb.fi", "aviationweather.gov"}
    contact = os.environ["TRANSITOUS_CONTACT"]
    for c in asked:  # the registration or airport codes, and nothing that says who is asking
        assert c.headers["User-Agent"] == f"Puntuale/{config.VERSION}"
    assert contact in config.user_agent()  # Transitous still gets the contact its policy asks for


# ---------------------------------------------------------------- a plane that isn't coming

def test_cancelled_inbound_means_another_aircraft_and_is_not_bought_again(client, mock):
    _inbound(mock, cancelled=True, status="Cancelled", actual_out=None, actual_off=None, estimated_on=None,
             departure_delay=None, arrival_delay=None)
    tid = _today_flight(client)
    mock.adsb = _seen()
    ex = client.get(f"/api/trips/{tid}/live?refresh=1").json()["explain"]
    assert not any(r["kind"] == "inbound" for r in ex["reasons"])
    said = next(r for r in ex["reasons"] if r["kind"] == "aircraft")
    assert said["tone"] == "warn" and "(FR8345 from Bari) was cancelled" in said["text"] and "another aircraft" in said["text"]
    assert "enough time" not in _texts(ex) and "reaches the gate" not in _texts(ex)
    assert ex["headline"].startswith("Likely to leave about") and "needs another plane" in ex["headline"]
    m = client.get(f"/api/trips/{tid}/map").json()
    assert m["inbound"] is None and m["inbound_position"] is None
    assert mock.adsb_asked == [] and not _paid_positions(mock)  # its aircraft isn't yours: nothing drawn, nothing bought
    looks = lambda: len([c for c in mock.calls if c.url.path.endswith("/flights/RYR8345-inbound")])  # noqa: E731
    assert looks() == 1
    client.get(f"/api/trips/{tid}/live?refresh=1")
    assert looks() == 1  # a cancelled inbound isn't bought again on every poll


@pytest.mark.parametrize("change, said", [
    ({"diverted": True, "status": "Diverted"}, "diverted to another airport"),
    ({"destination": {"code": "EGKK", "code_icao": "EGKK", "code_iata": "LGW", "timezone": "Europe/London",
                      "city": "London"}}, None),  # bound for another airport: a swap, or a wrong link
])
def test_inbound_not_coming_here_is_left_off_the_map(client, mock, change, said):
    _inbound(mock, **change)
    tid = _today_flight(client)
    ex = client.get(f"/api/trips/{tid}/live?refresh=1").json()["explain"]
    assert not any(r["kind"] == "inbound" for r in ex["reasons"])
    aircraft = [r["text"] for r in ex["reasons"] if r["kind"] == "aircraft"]
    assert (said in aircraft[0]) if said else not aircraft
    m = client.get(f"/api/trips/{tid}/map").json()
    assert m["inbound"] is None and m["inbound_position"] is None
    assert not _paid_positions(mock)  # no FlightAware position for a plane that isn't coming


def test_cancelled_flight_draws_no_plane_coming_for_you(client, mock):
    _upcoming(mock, cancelled=True, status="Cancelled")
    tid = _today_flight(client)
    mock.adsb = _seen()
    client.get(f"/api/trips/{tid}/live?refresh=1")
    m = client.get(f"/api/trips/{tid}/map").json()
    assert m["position"] is None and m["inbound_position"] is None and m["inbound"] is None
    assert mock.adsb_asked == []


# ---------------------------------------------------------------- trains in train words

def test_trains_get_operator_words_not_airline_ones():
    now = now_utc()
    t = _train("uk_rail", 30, now)
    lv = {"source": "ldb", "found": True, "dep_sched": t["sched_dep"], "dep_est": iso(now + timedelta(minutes=42)),
          "dep_delay_now": 12}
    ex = explain.explain(t, lv, now=now)
    status = next(r["text"] for r in ex["reasons"] if r["kind"] == "status")
    assert status == "The departure board expects it to leave 12 min late. No reason given by the operator yet."
    assert "airline" not in _texts(ex) and "air traffic" not in _texts(ex)
    assert ex["headline"].startswith("Likely to leave about") and ex["headline"].endswith("no reason given")

    # The board's time has gone by: it can't say whether the train has left, so no time already past is forecast.
    gone = _train("uk_rail", -15, now)
    ex = explain.explain(gone, {**lv, "dep_sched": gone["sched_dep"], "dep_est": iso(now - timedelta(minutes=3))}, now=now)
    assert ex["headline"] == "Should have left by now"

    # "Delayed" on the board, no time: neither on time nor a forecast
    unknown = {"source": "ldb", "found": True, "dep_sched": t["sched_dep"], "dep_est": None, "dep_delay_now": None,
               "unknown_delay": True, "reason": "a signalling problem"}
    assert explain.explain(t, unknown, now=now)["headline"] == "Delayed, no new time yet"
    late = _train("uk_rail", -7, now)
    assert explain.explain(late, {**unknown, "dep_sched": late["sched_dep"]}, now=now)["headline"] == \
        "No new time yet, 7 min late so far"

    # Italian trains: RFI says when it left and when it arrived
    it = _train("it_rail", -30, now)
    lv = {"source": "rfi", "found": True, "dep_sched": it["sched_dep"], "dep_act": iso(now - timedelta(minutes=28)),
          "dep_delay_now": 2, "reason": "Rallentamenti per un guasto alla linea"}
    on = explain.explain(it, lv, now=now)
    there = explain.explain(it, {**lv, "arr_act": iso(now)}, now=now)
    assert on["headline"] == "On its way" and there["headline"] == "Arrived"
    for ex in (on, there):
        assert not any(w in _texts(ex) for w in ("In the air", "Landed", "airline", "air traffic"))


# ---------------------------------------------------------------- no forecast already in the past

def test_no_departure_time_already_past_is_forecast():
    now = now_utc().replace(second=0, microsecond=0)
    t = _flight(-25, now)
    inb = {"ident": "FR8345", "from_code": "BRI", "to_code": "STN", "dep_act": iso(now - timedelta(hours=2, minutes=40)),
           "arr_sched": iso(now - timedelta(minutes=40)), "arr_act": iso(now - timedelta(minutes=35)), "arr_delay_now": -5}
    lv = {"source": "flightaware", "found": True, "dep_sched": t["sched_dep"], "dep_est": iso(now - timedelta(minutes=20)),
          "dep_delay_now": 5, "aircraft_type": "B738", "inbound": inb}
    eff = explain.inbound_effect(t, lv, now)
    # landed 35 min ago, turned round in 30: no longer the problem, so it doesn't push the time past FlightAware's
    assert eff["knock_on_min"] == 0 and parse_dt(eff["expected_dep"]) == parse_dt(t["sched_dep"])
    ex = explain.explain(t, lv, now=now)
    assert next(r["tone"] for r in ex["reasons"] if r["kind"] == "inbound") == "ok"
    assert ex["headline"] == "No new time yet, 25 min late so far"
    # FlightAware has stopped answering (the server still stamps each try): what it last said is all there is
    failing = {**lv, "error": "FlightAware: monthly budget $5.00 reached"}
    assert explain.explain(t, failing, now=now)["headline"] == "Should have left by now"

    # while the time is still ahead it is forecast as before
    soon = {**lv, "inbound": None, "dep_est": iso(now + timedelta(minutes=10))}
    assert explain.explain(t, soon, now=now)["headline"].startswith("Likely to leave about")


# ---------------------------------------------------------------- pushback isn't take-off

def test_pushback_is_not_take_off():
    now = now_utc().replace(second=0, microsecond=0)
    t = _flight(-15, now)
    fog = {"EGSS": {"vis_m": 400, "ceiling_ft": 100, "wx": "FG", "wind_kt": 3}}
    lv = {"source": "flightaware", "found": True, "dep_sched": t["sched_dep"], "dep_act": iso(now - timedelta(minutes=5)),
          "arr_est": iso(now + timedelta(minutes=150)), "dep_delay_now": None}
    progress = lambda ex: next(r["text"] for r in ex["reasons"] if r["kind"] == "progress")  # noqa: E731

    ex = explain.explain(t, lv, fog, now)
    assert ex["headline"] == "Left the gate"
    assert progress(ex).startswith("Left the gate at") and "taxiing" in progress(ex) and "on time" not in progress(ex)
    assert any(r["kind"] == "weather" for r in ex["reasons"])  # fog at Stansted matters until it is off the ground

    up = {**lv, "dep_off": iso(now - timedelta(minutes=1)), "dep_delay_now": 2}
    ex = explain.explain(t, up, fog, now)
    assert ex["headline"] == "In the air" and progress(ex).startswith("Left on time")
    assert not any(r["kind"] == "weather" for r in ex["reasons"])

    ex = explain.explain(t, {**up, "dep_delay_now": None}, now=now)  # delay not known: never "on time"
    assert progress(ex).startswith("Took off at") and "on time" not in progress(ex)
    # AeroDataBox's departure time is the runway's
    assert explain.explain(t, {**lv, "source": "aerodatabox"}, now=now)["headline"] == "In the air"


def test_no_take_off_time_half_an_hour_after_the_gate_is_in_the_air():
    """FlightAware may never get a take-off time (no radar at that airport): the plane doesn't stay at the gate,
    taxiing, for the whole flight."""
    now = now_utc().replace(second=0, microsecond=0)
    t = _flight(-40, now)
    fog = {"EGSS": {"vis_m": 400, "ceiling_ft": 100, "wx": "FG", "wind_kt": 3}}
    lv = {"source": "flightaware", "found": True, "dep_sched": t["sched_dep"], "dep_act": iso(now - timedelta(minutes=35)),
          "arr_est": iso(now + timedelta(minutes=120)), "dep_delay_now": 5}
    progress = lambda ex: next(r["text"] for r in ex["reasons"] if r["kind"] == "progress")  # noqa: E731
    assert not explain.took_off(lv, now - timedelta(minutes=10))  # 25 minutes after the gate: may still be queueing
    ex = explain.explain(t, lv, fog, now)
    assert ex["headline"] == "In the air"
    assert progress(ex).startswith("Left 5 min late") and "taxiing" not in progress(ex)
    assert not any(r["kind"] == "weather" for r in ex["reasons"])
    # no delay known: the gate time is not given as the take-off
    ex = explain.explain(t, {**lv, "dep_delay_now": None}, now=now)
    assert progress(ex).startswith("Left the gate at") and "taxiing" not in progress(ex)


def test_map_puts_a_plane_with_no_take_off_time_in_the_air(client, mock):
    tid = _today_flight(client)
    now = datetime.now(UTC)
    live.store(tid, {"source": "flightaware", "found": True, "status": "En Route", "fa_id": "RYR8346-upcoming",
                     "registration": "EI-DCL", "dep_act": iso(now - timedelta(minutes=40)),
                     "arr_est": iso(now + timedelta(minutes=120))})
    m = client.get(f"/api/trips/{tid}/map").json()
    assert m["airborne"] and not m["position"].get("on_ground") and m["progress"] > 0
    assert len(_paid_positions(mock)) == 1  # free feeds first, as for any plane in the air
    assert client.get(f"/api/trips/{tid}/pulse").json()["h"] == "In the air"


def test_map_keeps_a_taxiing_plane_at_the_gate(client, mock):
    tid = _today_flight(client)
    now = datetime.now(UTC)
    live.store(tid, {"source": "flightaware", "found": True, "status": "Taxiing", "fa_id": "RYR8346-upcoming",
                     "registration": "EI-DCL", "dep_act": iso(now - timedelta(minutes=6)),
                     "arr_est": iso(now + timedelta(minutes=160))})
    m = client.get(f"/api/trips/{tid}/map").json()
    assert not m["airborne"] and m["estimated"] and m["position"]["on_ground"]
    assert (m["position"]["lat"], m["position"]["lon"]) == (m["dep"]["lat"], m["dep"]["lon"])
    assert m["progress"] == 0
    assert not _paid_positions(mock)  # no paid position for a plane on the ground
    assert _hosts(mock, *FEEDS) == list(FEEDS)  # though a free feed may see it taxi
    assert client.get(f"/api/trips/{tid}/pulse").json()["h"] == "Left the gate"


# ---------------------------------------------------------------- free feeds first, every one of them

@pytest.mark.parametrize("yours", [None, "EI-DCL"])
def test_before_take_off_the_inbound_aircraft_is_looked_up(client, mock, yours):
    """FlightAware may not have put a plane on your flight yet, or swapped it: the map shows the flight bringing
    your plane, so it looks for the aircraft that flight names."""
    _upcoming(mock, registration=yours)
    _inbound(mock, registration="EI-ABC")
    tid = _today_flight(client)
    d = client.get(f"/api/trips/{tid}/live?refresh=1").json()
    mock.adsb_by_host = {"api.adsb.lol": EMPTY}  # out of range of adsb.lol's receivers, not adsb.fi's
    mock.adsb = _seen()
    m = client.get(f"/api/trips/{tid}/map").json()
    ip = m["inbound_position"]
    assert ip["source"] == "adsb.fi" and ip["lat"] == 47.1 and ip["alt_ft"] == 36000
    assert mock.adsb_asked == ["/v2/reg/EI-ABC", "/api/v2/registration/EI-ABC"]
    assert not _paid_positions(mock)
    # the plane is named as the one looked up, on the map and in why it's late
    assert m["inbound"]["registration"] == "EI-ABC"
    assert next(r["text"] for r in d["explain"]["reasons"] if r["kind"] == "inbound").startswith("Your plane (EI-ABC) comes")


def test_flightaware_is_paid_only_after_every_free_feed(client, mock):
    tid = _today_flight(client)
    client.get(f"/api/trips/{tid}/live?refresh=1")
    m = client.get(f"/api/trips/{tid}/map").json()
    order = [c.url.host for c in mock.calls if c.url.host in FEEDS or c.url.path.endswith("/position")]
    assert order == ["api.adsb.lol", "opendata.adsb.fi", "aeroapi.flightaware.com"]
    assert m["inbound_position"]["source"] == "flightaware"


def test_feed_names_and_stale_last_positions():
    assert adsb.feed_name("https://api.adsb.lol/v2") == "adsb.lol"
    assert adsb.feed_name("https://opendata.adsb.fi/api/v2") == "adsb.fi"
    # No current position: the last one comes with its own age. A message a second ago doesn't make it fresh.
    old = {"ac": [{"lastPosition": {"lat": 47.1, "lon": 5.2, "seen_pos": 1500}, "seen": 0.8, "alt_baro": 36000}], "now": NOW_MS}
    assert adsb.parse(old) is None
    assert adsb.parse({"ac": [{"lastPosition": {"lat": 47.1, "lon": 5.2}, "seen": 0.8}], "now": NOW_MS}) is None
    p = adsb.parse({"ac": [{"lastPosition": {"lat": 47.1, "lon": 5.2, "seen_pos": 90}, "seen": 0.8}], "now": NOW_MS})
    assert p["lat"] == 47.1 and p["at"] == datetime.fromtimestamp(NOW_MS / 1000 - 90, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- feeds that fail or hang

def test_a_hanging_feed_is_left_alone_for_a_few_minutes(client, mock):
    tid = _today_flight(client)
    client.get(f"/api/trips/{tid}/live?refresh=1")
    mock.down = {"api.adsb.lol"}
    mock.adsb = _seen()
    m = client.get(f"/api/trips/{tid}/map").json()
    assert m["inbound_position"]["source"] == "adsb.fi"
    db.execute("DELETE FROM cache WHERE key LIKE 'adsb-EI-%'")  # a minute on: the plane is looked up again
    client.get(f"/api/trips/{tid}/map")
    assert _hosts(mock, *FEEDS) == ["api.adsb.lol", "opendata.adsb.fi", "opendata.adsb.fi"]

    # every feed down: said on the map, and not waited on again for every map and pulse
    mock.down = set(FEEDS)
    db.execute("DELETE FROM cache WHERE key LIKE 'adsb-%'")
    m = client.get(f"/api/trips/{tid}/map").json()
    assert "network error" in m["error"]
    n = len(_hosts(mock, *FEEDS))
    m = client.get(f"/api/trips/{tid}/map").json()
    client.get(f"/api/trips/{tid}/pulse")
    assert len(_hosts(mock, *FEEDS)) == n and "network error" in m["error"]


def test_weather_service_down_is_not_waited_on_for_every_update(client, mock):
    tid = _today_flight(client)
    mock.down = {"aviationweather.gov"}
    d = client.get(f"/api/trips/{tid}/live?refresh=1").json()
    assert d["explain"]["headline"]  # the rest is still explained
    client.get(f"/api/trips/{tid}/live")
    client.get(f"/api/trips/{tid}/pulse")
    assert len(_hosts(mock, "aviationweather.gov")) == 1
    db.execute("DELETE FROM cache WHERE key='metar-down'")  # five minutes on
    mock.down = set()
    client.get(f"/api/trips/{tid}/live")
    assert len(_hosts(mock, "aviationweather.gov")) == 2


def test_failed_flightaware_position_is_kept_for_three_minutes(client, mock):
    tid = _today_flight(client)
    now = datetime.now(UTC)
    live.store(tid, {"source": "flightaware", "found": True, "status": "En Route", "fa_id": "RYR8346-upcoming",
                     "dep_act": iso(now - timedelta(minutes=50)), "dep_off": iso(now - timedelta(minutes=40)),
                     "arr_est": iso(now + timedelta(minutes=110))})
    mock.fa_position_status = 500
    m = client.get(f"/api/trips/{tid}/map").json()
    assert m["airborne"] and m["estimated"] and "HTTP 500" in m["error"]
    m = client.get(f"/api/trips/{tid}/map").json()
    client.get(f"/api/trips/{tid}/pulse")
    assert len(_paid_positions(mock)) == 1 and "HTTP 500" in m["error"]


# ---------------------------------------------------------------- AeroDataBox: gone is gone

def test_aerodatabox_flight_that_has_left_is_not_likely_to_leave(client, mock, monkeypatch):
    monkeypatch.setattr(config, "FLIGHTAWARE_API_KEY", "")
    base = mock.adb_status

    def gone(date):  # departed, with the revised (actual) time but no runway time
        out = base(date)
        out[0]["status"] = "Departed"
        out[0]["departure"]["revisedTime"] = {"utc": f"{date} 06:50Z", "local": f"{date} 06:50+00:00"}
        return out
    mock.adb_status = gone
    tid = _today_flight(client)
    d = client.get(f"/api/trips/{tid}/live?refresh=1").json()
    lv, ex = d["live"], d["explain"]
    assert lv["dep_act"].startswith(lv["dep_sched"][:10]) and lv["dep_off"] is None
    assert ex["headline"] == "In the air"
    assert not any(r["kind"] == "status" for r in ex["reasons"]) and "expects it to leave" not in _texts(ex)
