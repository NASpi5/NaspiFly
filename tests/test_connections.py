"""Connections: ways into town only where the journey ends, never at the airport where you change planes."""
from datetime import datetime, timedelta, timezone

from app import db, itinerary, live

UTC = timezone.utc


def future_day(days):
    return (datetime.now(UTC) + timedelta(days=days)).date().isoformat()


def flight(client, day, number, dep, arr, dep_time, arr_time, ref="K7XQ2D"):
    r = client.post("/api/trips", json={"kind": "flight", "date": day, "number": number, "dep": dep, "arr": arr,
                                        "dep_time": dep_time, "arr_time": arr_time, "booking_ref": ref})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def home(client):
    client.post("/api/places", json={"name": "Home", "lat": 51.51945, "lon": -0.12697, "is_home": True})


def onward(client, tid):
    return client.get(f"/api/trips/{tid}/routes").json()["onward"]


def test_out_and_back_through_milan(client, mock):
    """London to Bari through Milan and back, one booking: Milan is a change of planes both ways."""
    home(client)
    out, back = future_day(10), future_day(29)
    a = flight(client, out, "AZ227", "LCY", "LIN", "13:45", "16:35")
    b = flight(client, out, "AZ1639", "LIN", "BRI", "19:25", "20:55")
    c = flight(client, back, "AZ1648", "BRI", "LIN", "11:50", "13:20")
    d = flight(client, back, "AZ238", "LIN", "LCY", "15:50", "16:40")
    # The return legs aren't taken for connections of the outbound ones: no advice to move a flight.
    for tid in (a, b, c, d):
        assert client.get(f"/api/trips/{tid}").json()["booking_issues"] == [], tid
    # Milan, both ways: no ways into town, the connection instead, and nothing asked of a router for it.
    n = len(mock.calls)
    for tid, nxt in ((a, "AZ1639"), (c, "AZ238")):
        on = onward(client, tid)
        assert on["routes"] == [] and on["connection"]["code"] == nxt and on["connection"]["self_transfer"] is False
    assert not [x for x in mock.calls[n:] if x.url.host == "api.tfl.gov.uk" or x.url.path.endswith("/plan")]
    # Bari is where the outbound journey ends: its centre is offered; London on the way back: home and the centre.
    on = onward(client, b)
    assert "connection" not in on and "centre" in [r["kind"] for r in on["routes"]]
    assert [r["kind"] for r in onward(client, d)["routes"]] == ["home", "centre"]


def test_there_and_back_the_same_day_is_not_a_connection(client, mock):
    day = future_day(12)
    there = flight(client, day, "AZ201", "LCY", "LIN", "07:00", "09:50")
    flight(client, day, "AZ202", "LIN", "LCY", "18:00", "19:00")
    assert client.get(f"/api/trips/{there}").json()["connection"] == {"before": None, "after": None}
    assert onward(client, there).get("connection") is None  # a day in Milan: the way into town is shown


def test_separate_bookings_connect_only_on_a_short_change(client, mock):
    day = future_day(9)
    a = flight(client, day, "FR4194", "STN", "BGY", "07:00", "10:00", ref="AAA111")
    b = flight(client, day, "FR4701", "BGY", "BRI", "12:00", "13:30", ref="BBB222")
    on = onward(client, a)
    assert on["routes"] == [] and on["connection"]["code"] == "FR4701" and on["connection"]["self_transfer"] is True
    assert client.get(f"/api/trips/{b}").json()["connection"]["before"]["self_transfer"] is True
    assert client.get(f"/api/trips/{b}").json()["options"].get("leave") is None  # you're at the airport already
    # The next day, on another booking: a separate trip, and Bergamo somewhere you go.
    c = flight(client, future_day(20), "FR4194", "STN", "BGY", "07:00", "10:00", ref="CCC333")
    flight(client, future_day(21), "FR4701", "BGY", "BRI", "08:00", "09:30", ref="DDD444")
    assert client.get(f"/api/trips/{c}").json()["connection"]["after"] is None


def test_a_night_between_flights_gets_the_way_to_where_you_stay(client, mock):
    home(client)
    a = flight(client, future_day(15), "AZ227", "LCY", "LIN", "13:45", "16:35")
    flight(client, future_day(16), "AZ1639", "LIN", "BRI", "08:25", "09:55")
    r = client.put(f"/api/trips/{a}", json={"stay": {"name": "Hotel by Linate", "lat": 45.4560, "lon": 9.2760}})
    assert r.status_code == 200, r.text
    on = onward(client, a)
    assert on["connection"]["code"] == "AZ1639" and [r["kind"] for r in on["routes"]] == ["stay"]  # no centre, no home


def test_a_mis_dated_connection_is_still_flagged():
    legs = [
        {"id": 1, "kind": "flight", "code": "AZ201", "dep_code": "LCY", "arr_code": "LIN", "booking_ref": "K7XQ2D",
         "sched_dep": "2026-12-20T10:05:00Z", "sched_arr": "2026-12-20T11:55:00Z", "dep_tz": "Europe/London"},
        {"id": 2, "kind": "flight", "code": "AZ1651", "dep_code": "LIN", "arr_code": "BRI", "booking_ref": "K7XQ2D",
         "sched_dep": "2026-12-19T14:30:00Z", "sched_arr": "2026-12-19T16:15:00Z", "dep_tz": "Europe/Rome"},
    ]
    found = itinerary.issues(legs)
    assert [i["kind"] for i in found] == ["connection_day"] and found[0]["trip_id"] == 2 and found[0]["date"] == "2026-12-20"


LANDED = {"found": True, "dep_act": "x", "arr_act": "2026-12-17T15:40:00Z", "arr_delay_now": 5, "baggage": "7"}
TRIP = {"id": 1, "kind": "flight", "code": "AZ227", "arr_code": "LIN", "arr_city": "Milan", "dep_tz": "Europe/London"}
NEXT = {"id": 2, "code": "AZ1639", "arr_city": "Bari", "sched_dep": "2026-12-17T18:25:00Z", "dep_tz": "Europe/Rome",
        "self_transfer": False}


def test_landing_at_a_connection_names_the_next_flight():
    alerts, _ = live.diff_alerts(TRIP, LANDED, {}, db.DEFAULT_SETTINGS, connection=NEXT)
    landed = alerts[-1]
    assert "arrived" in landed["title"] and landed["message"] == "Next: AZ1639 to Bari, leaving 19:25."
    assert "actions" not in landed  # no tickets into Milan
    alerts, _ = live.diff_alerts(TRIP, LANDED, {}, db.DEFAULT_SETTINGS, connection={**NEXT, "self_transfer": True})
    assert "collect your bags" in alerts[-1]["message"] and "Baggage belt 7" in alerts[-1]["message"]
    # Where the journey ends, the way into town as before.
    alerts, _ = live.diff_alerts(TRIP, LANDED, {}, db.DEFAULT_SETTINGS)
    assert "ways home / to the centre" in alerts[-1]["message"]
