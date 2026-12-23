"""Plane Wi-Fi mode's small answer (/pulse) says no more than the server knows: whether the flight is found, the
last error, who saw the plane, and before take-off the flight bringing it, so the map keeps showing that plane.
Also what the phone's map relies on in the land and borders it draws."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from app import live
from app.util import iso

UTC = timezone.utc
ROOT = Path(__file__).resolve().parent.parent


def _today_flight(client):
    """Today's FR8346 from Stansted, two hours from now: the FlightAware fixture's upcoming flight."""
    up = (datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(hours=2)).astimezone(ZoneInfo("Europe/London"))
    r = client.post("/api/trips", json={"kind": "flight", "date": up.date().isoformat(), "number": "FR8346",
                                        "dep": "STN", "arr": "BRI", "dep_time": up.strftime("%H:%M")})
    return r.json()["id"]


def _seen(lat=47.1, lon=5.2):
    return {"ac": [{"hex": "4ca7b5", "flight": "RYR5PL  ", "lat": lat, "lon": lon, "alt_baro": 36000, "gs": 440.2,
                    "track": 315.4, "seen_pos": 2.1}], "now": 1797523025500, "total": 1}


def _inbound(mock, **change):
    """The flight bringing the plane in, changed."""
    base = mock.fa_inbound
    mock.fa_inbound = lambda: {**base(), **change}


def test_pulse_before_take_off_brings_the_incoming_flight(client, mock):
    tid = _today_flight(client)
    client.get(f"/api/trips/{tid}/live?refresh=1")
    mock.adsb = _seen()
    b = client.get(f"/api/trips/{tid}/pulse").json()
    assert b["n"] == 1 and b["e"] is None and b["p"] is None
    assert b["i"][7] == "adsb.lol" and b["i"][0] == 47.1  # credited to the feed that saw it
    j = dict(zip(["ident", "from_code", "from_city", "from_lat", "from_lon", "from_tz", "dep_est", "dep_act", "dep_off",
                  "arr_est", "arr_on_est", "arr_act", "arr_delay_now", "registration"], b["j"]))
    m = client.get(f"/api/trips/{tid}/map").json()["inbound"]
    assert j["ident"] == "FR8345" and j["from_code"] == "BRI" and j["registration"] == "EI-DCL"
    assert all(j[k] == m[k] for k in j)  # the same as the full map says


def test_pulse_leaves_out_a_flight_that_is_not_coming(client, mock):
    _inbound(mock, cancelled=True)
    tid = _today_flight(client)
    client.get(f"/api/trips/{tid}/live?refresh=1")
    assert client.get(f"/api/trips/{tid}/pulse").json()["j"] is None


def test_pulse_in_the_air_names_the_source_and_has_no_incoming_flight(client, mock):
    tid = _today_flight(client)
    now = datetime.now(UTC)
    live.store(tid, {"source": "flightaware", "found": True, "status": "En Route", "fa_id": "RYR8346-upcoming",
                     "registration": "EI-DCL", "dep_act": iso(now - timedelta(minutes=50)),
                     "dep_off": iso(now - timedelta(minutes=40)), "arr_est": iso(now + timedelta(minutes=110)),
                     "inbound": {"ident": "FR8345", "from_code": "BRI", "from_lat": 41.1, "from_lon": 16.8}})
    mock.adsb = _seen()
    b = client.get(f"/api/trips/{tid}/pulse").json()
    assert b["p"][7] == "adsb.lol" and b["p"][6] == 0 and b["j"] is None


def test_pulse_says_when_the_flight_is_not_found_and_why(client, mock):
    tid = _today_flight(client)
    live.store(tid, {"found": False, "status": "Live data unavailable", "error": "FlightAware: HTTP 500"})
    b = client.get(f"/api/trips/{tid}/pulse").json()
    assert b["n"] == 0 and b["e"] == "FlightAware: HTTP 500" and b["s"] == "Live data unavailable"
    assert b["p"] is None and b["i"] is None and b["j"] is None


def test_land_rings_are_continuous_once_unwrapped():
    """map.js keeps each ring continuous across 180° (the source joins shapes there) and closes a ring that goes
    round the world through the pole. That holds only if every ring comes back to where it started, except
    Antarctica, which ends one whole turn round; and if no border line crosses 180°."""
    g = json.loads((ROOT / "static" / "geo" / "world.json").read_text())
    q = g["q"]

    def unwrap(a):
        lon = lat = 0
        shift, prev, first = 0, None, None
        for i in range(0, len(a), 2):
            lon += a[i]
            lat += a[i + 1]
            x = lon / q + shift
            if prev is not None and x - prev > 180:
                shift, x = shift - 360, x - 360
            elif prev is not None and x - prev < -180:
                shift, x = shift + 360, x + 360
            first = x if first is None else first
            prev = x
        return first, prev, lat / q

    round_world = []
    for a in g["land"]:
        first, last, lat = unwrap(a)
        if abs(last - first) > 180:
            round_world.append(lat)
        else:
            assert abs(last - first) < 1
    assert len(round_world) == 1 and round_world[0] < -60  # Antarctica
    for a in g["borders"]:
        assert all(abs(a[i]) / q <= 180 for i in range(2, len(a), 2))


def test_offline_copies_are_marked_and_read():
    """sw.js marks an answer it hands over from its copy when the network fails; app.js reads the mark, so an old
    position or status is shown as last seen, never as live."""
    sw = (ROOT / "static" / "sw.js").read_text()
    js = (ROOT / "static" / "app.js").read_text()
    assert sw.count("X-NaspiFly-Offline") >= 2 and "X-NaspiFly-Offline" in js
