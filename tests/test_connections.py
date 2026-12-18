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


def leave(client, tid):
    return (client.get(f"/api/trips/{tid}").json().get("options") or {}).get("leave")


def test_separate_bookings_connect_only_on_a_short_change(client, mock):
    home(client)
    day = future_day(9)
    # From Stansted on its own: a time to leave home for it.
    b = flight(client, day, "FR812", "STN", "EDI", "14:00", "15:20", ref="BBB222")
    assert leave(client, b) is not None
    # Then the flight that gets you to Stansted 4 hours before, on another booking: you're there already.
    a = flight(client, day, "FR1234", "BRI", "STN", "08:00", "10:00", ref="AAA111")
    on = onward(client, a)
    assert on["routes"] == [] and on["connection"]["code"] == "FR812" and on["connection"]["self_transfer"] is True
    assert client.get(f"/api/trips/{b}").json()["connection"]["before"]["self_transfer"] is True
    assert leave(client, b) is None
    # Without it, you leave home for FR812 again.
    assert client.delete(f"/api/trips/{a}").status_code == 200
    assert leave(client, b) is not None
    # The next day, on another booking: a separate trip, and Stansted somewhere you go.
    c = flight(client, future_day(20), "FR1234", "BRI", "STN", "08:00", "10:00", ref="CCC333")
    flight(client, future_day(21), "FR812", "STN", "EDI", "07:00", "08:20", ref="DDD444")
    assert client.get(f"/api/trips/{c}").json()["connection"]["after"] is None


def test_without_booking_references_it_may_or_may_not_be_one_booking(client, mock):
    day = future_day(9)
    a = flight(client, day, "FR4194", "STN", "BGY", "07:00", "10:00", ref=None)
    flight(client, day, "FR4701", "BGY", "BRI", "12:00", "13:30", ref=None)
    c = onward(client, a)["connection"]
    assert c["code"] == "FR4701" and c["self_transfer"] is None  # not said to be a separate booking
    alerts, _ = live.diff_alerts(TRIP, LANDED, {}, db.DEFAULT_SETTINGS, connection={**NEXT, "self_transfer": None})
    assert "bags" not in alerts[-1]["message"] and "separate" not in alerts[-1]["message"]


def test_a_round_trip_on_one_booking_is_left_alone(client, mock):
    there = flight(client, future_day(10), "AZ201", "LCY", "LIN", "07:00", "09:50")
    back = flight(client, future_day(13), "AZ202", "LIN", "LCY", "18:00", "19:00")
    for tid in (there, back):
        t = client.get(f"/api/trips/{tid}").json()
        assert t["booking_issues"] == [] and t["connection"] == {"before": None, "after": None}, tid


def test_back_to_another_airport_of_the_same_city_is_not_a_connection(client, mock):
    day = future_day(11)
    out = flight(client, day, "U2 3511", "LGW", "MXP", "07:00", "10:00")
    flight(client, day, "U2 2276", "MXP", "LTN", "18:00", "19:00")
    t = client.get(f"/api/trips/{out}").json()
    assert t["connection"]["after"] is None and t["booking_issues"] == []
    assert onward(client, out).get("connection") is None  # a day in Milan


def issues_of(client, ids):
    return {tid: client.get(f"/api/trips/{tid}").json()["booking_issues"] for tid in ids}


def test_round_trips_that_dont_mirror_each_other_are_left_alone(client, mock):
    """Never "move" a flight out to the day after you're home, however the way back goes."""
    out, back = future_day(10), future_day(24)
    # Through Milan on the way out, through Rome on the way back.
    ids = [flight(client, out, "AZ227", "LCY", "LIN", "13:45", "16:35", ref="AAA111"),
           flight(client, out, "AZ1639", "LIN", "BRI", "19:25", "20:55", ref="AAA111"),
           flight(client, back, "AZ1606", "BRI", "FCO", "10:00", "11:05", ref="AAA111"),
           flight(client, back, "AZ208", "FCO", "LCY", "13:00", "14:40", ref="AAA111")]
    # Straight there, back through Milan.
    ids += [flight(client, out, "FR1234", "STN", "BRI", "06:30", "10:15", ref="BBB222"),
            flight(client, back, "AZ1648", "BRI", "LIN", "11:50", "13:20", ref="BBB222"),
            flight(client, back, "AZ238", "LIN", "STN", "15:50", "16:40", ref="BBB222")]
    # Open jaw: into Milan, home from Rome.
    ids += [flight(client, out, "U2 3511", "LGW", "MXP", "07:00", "10:00", ref="CCC333"),
            flight(client, back, "U2 2228", "FCO", "LGW", "18:00", "20:00", ref="CCC333")]
    assert all(v == [] for v in issues_of(client, ids).values()), issues_of(client, ids)


def test_out_through_a_hub_and_straight_back_is_a_stay_not_a_connection(client, mock):
    home(client)
    a = flight(client, future_day(10), "LH901", "LHR", "FRA", "07:00", "09:45")
    b = flight(client, future_day(10), "LH284", "FRA", "BLQ", "11:00", "12:20")
    c = flight(client, future_day(11), "BA543", "BLQ", "LHR", "09:00", "10:30")
    conn = client.get(f"/api/trips/{b}").json()["connection"]
    assert conn["before"]["id"] == a and conn["after"] is None  # BLQ to LHR is the way home, not onward
    assert client.get(f"/api/trips/{c}").json()["connection"]["before"] is None
    assert onward(client, b).get("connection") is None  # a night in Bologna: its ways into town
    # What the itinerary is told: Frankfurt is a connection, Bologna isn't.
    joined = {t["id"]: t["connects_from"] for t in client.get("/api/trips").json()["trips"]}
    assert joined == {a: None, b: a, c: None}
    legs = {l["id"]: l["connects_from"] for l in client.get(f"/api/trips/{a}").json()["booking_legs"]}
    assert legs == {b: a, c: None}
    assert all(v == [] for v in issues_of(client, (a, b, c)).values())  # and nothing to move


def test_one_night_there_and_a_change_on_the_way_home(client, mock):
    """Through Milan to Bari, a night there, home through Rome: Bari is where you went, Milan and Rome are changes."""
    home(client)
    a = flight(client, future_day(10), "AZ227", "LCY", "LIN", "13:45", "16:35")
    b = flight(client, future_day(10), "AZ1639", "LIN", "BRI", "19:25", "20:55")
    c = flight(client, future_day(11), "AZ1606", "BRI", "FCO", "10:00", "11:05")
    d = flight(client, future_day(11), "AZ208", "FCO", "LCY", "13:00", "14:40")
    on = onward(client, b)
    assert "connection" not in on and "centre" in [r["kind"] for r in on["routes"]]  # the way into Bari
    assert onward(client, c)["connection"]["code"] == "AZ208" and onward(client, a)["connection"]["code"] == "AZ1639"
    joined = {t["id"]: t["connects_from"] for t in client.get("/api/trips").json()["trips"]}
    assert joined == {a: None, b: a, c: None, d: c}
    assert all(v == [] for v in issues_of(client, (a, b, c, d)).values())


def test_a_change_on_the_way_back_after_a_short_stay_is_kept(client, mock):
    a = flight(client, future_day(10), "BA542", "LHR", "BLQ", "07:00", "10:20")
    b = flight(client, future_day(11), "LH287", "BLQ", "FRA", "06:00", "07:30")
    c = flight(client, future_day(11), "LH900", "FRA", "LHR", "08:30", "09:10")
    conn = client.get(f"/api/trips/{b}").json()["connection"]
    assert conn["before"] is None and conn["after"]["id"] == c  # Bologna is the stay, Frankfurt the change
    assert onward(client, a).get("connection") is None


def test_a_day_trip_straight_after_landing_home_is_still_a_day_trip(client, mock):
    """Home from Rome, then out to Edinburgh and back the same day on another booking: Edinburgh is a stay."""
    day = future_day(12)
    flight(client, day, "AZ208", "FCO", "LCY", "07:00", "08:40", ref="AAA111")
    out = flight(client, day, "BA8700", "LCY", "EDI", "11:00", "12:25", ref="BBB222")
    back = flight(client, day, "BA8707", "EDI", "LCY", "17:00", "18:25", ref="BBB222")
    assert client.get(f"/api/trips/{out}").json()["connection"]["after"] is None
    assert client.get(f"/api/trips/{back}").json()["connection"]["before"] is None
    assert onward(client, out).get("connection") is None  # ways into Edinburgh


def test_no_move_offered_for_the_way_out_of_a_trip(client, mock):
    """The flight out of a round trip or an open jaw is never moved to the day you get home, however short the gap
    between landing home and its clock time."""
    out, back = future_day(10), future_day(24)
    ids = [flight(client, out, "U2 3511", "LGW", "MXP", "17:00", "20:00", ref="AAA111"),  # into Milan, home from Rome
           flight(client, back, "U2 2228", "FCO", "LGW", "12:00", "14:00", ref="AAA111"),
           flight(client, out, "FR1234", "STN", "BRI", "17:30", "21:15", ref="BBB222"),  # straight there, back via Milan
           flight(client, back, "AZ1648", "BRI", "LIN", "11:50", "13:20", ref="BBB222"),
           flight(client, back, "AZ238", "LIN", "STN", "15:50", "16:40", ref="BBB222")]
    assert all(v == [] for v in issues_of(client, ids).values()), issues_of(client, ids)


def test_a_quick_change_between_two_islands_is_a_connection(client, mock):
    a = flight(client, future_day(10), "NT101", "ACE", "LPA", "07:00", "07:45")
    b = flight(client, future_day(10), "NT202", "LPA", "FUE", "09:30", "10:05")
    assert onward(client, a)["connection"]["id"] == b


def test_a_day_visit_and_a_night_on_the_way_home_are_both_stays(client, mock):
    """A day in Bologna, then a night in Munich on the way home: ways into town at both."""
    a = flight(client, future_day(10), "BA542", "LHR", "BLQ", "07:00", "10:20")
    b = flight(client, future_day(10), "LH1735", "BLQ", "MUC", "17:00", "18:05")
    flight(client, future_day(11), "LH2470", "MUC", "LHR", "07:00", "08:00")
    assert onward(client, a).get("connection") is None and onward(client, b).get("connection") is None


def test_a_long_layover_on_the_way_out_is_still_a_change(client, mock):
    """4h30 in Rome on the way to a night in Turin, home to another London airport: Rome is a change."""
    a = flight(client, future_day(10), "BA548", "LHR", "FCO", "07:00", "10:30")
    b = flight(client, future_day(10), "AZ1415", "FCO", "TRN", "15:00", "16:10")
    flight(client, future_day(11), "U2 8516", "TRN", "LGW", "12:00", "13:00")
    assert onward(client, a)["connection"]["id"] == b and onward(client, b).get("connection") is None


def test_the_last_leg_home_saved_a_day_early_is_flagged(client, mock):
    """Bologna for the day, Munich, then home: the flight home typed for the day before gets the fix (Munich is no
    home of yours), while the same shape through your home airport would be the way out of a trip."""
    home(client)
    a = flight(client, future_day(10), "BA542", "LHR", "BLQ", "07:00", "10:20")
    b = flight(client, future_day(10), "LH1735", "BLQ", "MUC", "17:00", "18:05")
    c = flight(client, future_day(9), "LH2474", "MUC", "LHR", "20:00", "21:00")
    found = client.get(f"/api/trips/{a}").json()["booking_issues"]
    assert [(i["kind"], i["trip_id"], i["date"]) for i in found] == [("connection_day", c, future_day(10))], found
    assert b


def test_island_hopping_saved_a_day_early_is_flagged(client, mock):
    """A dog-leg through Athens is still a connection: the second leg saved the day before gets the fix."""
    x = flight(client, future_day(10), "A3 7101", "HER", "ATH", "07:00", "07:50")
    y = flight(client, future_day(9), "A3 7356", "ATH", "JTR", "10:00", "10:45")
    found = client.get(f"/api/trips/{x}").json()["booking_issues"]
    assert [(i["kind"], i["trip_id"], i["date"]) for i in found] == [("connection_day", y, future_day(10))]


def test_a_night_between_flights_gets_the_way_to_where_you_stay(client, mock):
    home(client)
    a = flight(client, future_day(15), "AZ227", "LCY", "LIN", "13:45", "16:35")
    flight(client, future_day(16), "AZ1639", "LIN", "BRI", "08:25", "09:55")
    r = client.put(f"/api/trips/{a}", json={"stay": {"name": "Hotel by Linate", "lat": 45.4560, "lon": 9.2760}})
    assert r.status_code == 200, r.text
    on = onward(client, a)
    assert on["connection"]["code"] == "AZ1639" and [r["kind"] for r in on["routes"]] == ["stay"]  # no centre, no home


def test_the_stay_where_the_journey_ends_isnt_offered_at_the_connection(client, mock):
    home(client)
    day = future_day(15)
    a = flight(client, day, "AZ227", "LCY", "LIN", "13:45", "16:35")
    flight(client, day, "AZ1639", "LIN", "BRI", "19:25", "20:55")
    r = client.put(f"/api/trips/{a}", json={"stay": {"name": "Hotel in Bari", "lat": 41.1258, "lon": 16.8666}})
    assert r.status_code == 200, r.text
    on = onward(client, a)
    assert on["connection"]["code"] == "AZ1639" and on["routes"] == []


def test_a_mis_dated_connection_is_still_flagged():
    legs = [
        {"id": 1, "kind": "flight", "code": "AZ201", "dep_code": "LCY", "arr_code": "LIN", "booking_ref": "K7XQ2D",
         "sched_dep": "2026-12-20T10:05:00Z", "sched_arr": "2026-12-20T11:55:00Z", "dep_tz": "Europe/London"},
        {"id": 2, "kind": "flight", "code": "AZ1651", "dep_code": "LIN", "arr_code": "BRI", "booking_ref": "K7XQ2D",
         "sched_dep": "2026-12-19T14:30:00Z", "sched_arr": "2026-12-19T16:15:00Z", "dep_tz": "Europe/Rome"},
    ]
    found = itinerary.issues(legs)
    assert [i["kind"] for i in found] == ["connection_day"] and found[0]["trip_id"] == 2 and found[0]["date"] == "2026-12-20"


def test_a_long_way_round_saved_on_the_wrong_day_is_flagged_leg_by_leg():
    """New York to Bari through Rome and Milan, the two Italian legs saved on the day you leave New York."""
    def leg(i, code, dep, arr, leaves, lands, zone):
        return {"id": i, "kind": "flight", "code": code, "dep_code": dep, "arr_code": arr, "booking_ref": "K7XQ2D",
                "sched_dep": leaves, "sched_arr": lands, "dep_tz": zone}
    legs = [leg(1, "AZ609", "JFK", "FCO", "2026-12-19T22:00:00Z", "2026-12-20T07:00:00Z", "America/New_York"),
            leg(2, "AZ2010", "FCO", "LIN", "2026-12-19T09:00:00Z", "2026-12-19T10:10:00Z", "Europe/Rome"),
            leg(3, "AZ1639", "LIN", "BRI", "2026-12-19T12:00:00Z", "2026-12-19T13:30:00Z", "Europe/Rome")]
    found = itinerary.issues(legs)
    assert [(i["kind"], i["trip_id"], i["date"]) for i in found] == [("connection_day", 2, "2026-12-20")]


def test_an_open_jaw_by_train_without_coordinates_is_left_alone():
    def train(i, dep, arr, leaves, lands):
        return {"id": i, "kind": "it_rail", "code": str(9500 + i), "dep_name": dep, "arr_name": arr, "booking_ref": "PNR1",
                "sched_dep": leaves, "sched_arr": lands, "dep_tz": "Europe/Rome", "arr_tz": "Europe/Rome"}
    legs = [train(1, "Milano Centrale", "Firenze S.M.N.", "2026-12-20T07:00:00Z", "2026-12-20T09:00:00Z"),
            train(2, "Roma Termini", "Milano C.le", "2026-12-24T08:00:00Z", "2026-12-24T11:00:00Z")]
    assert itinerary.issues(legs) == []


def test_italian_station_names_written_two_ways_still_connect():
    def train(i, dep, arr, leaves, lands, ref):
        return {"id": i, "kind": "it_rail", "code": str(9500 + i), "dep_name": dep, "arr_name": arr, "booking_ref": ref,
                "sched_dep": leaves, "sched_arr": lands, "dep_tz": "Europe/Rome", "arr_tz": "Europe/Rome"}
    a = train(1, "Roma Termini", "Milano C.le", "2026-12-20T08:00:00Z", "2026-12-20T11:00:00Z", "PNR1")
    b = train(2, "Milano Centrale", "Torino P.ta Nuova", "2026-12-20T12:00:00Z", "2026-12-20T13:00:00Z", "PNR2")
    c = itinerary.connections(a, [a, b])["after"]
    assert c["id"] == 2 and c["self_transfer"] is True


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
    # The next morning: said so.
    alerts, _ = live.diff_alerts(TRIP, LANDED, {}, db.DEFAULT_SETTINGS,
                                 connection={**NEXT, "sched_dep": "2026-12-18T07:25:00Z"})
    assert alerts[-1]["message"] == "Next: AZ1639 to Bari, leaving tomorrow at 08:25."
    # Where the journey ends, the way into town as before.
    alerts, _ = live.diff_alerts(TRIP, LANDED, {}, db.DEFAULT_SETTINGS)
    assert "ways home / to the centre" in alerts[-1]["message"]


def test_a_separate_train_ticket_says_so_without_bags():
    trip = {"id": 1, "kind": "it_rail", "code": "9580", "dep_name": "Roma Termini", "arr_name": "Milano Centrale",
            "dep_tz": "Europe/Rome"}
    nxt = {"id": 2, "kind": "it_rail", "code": "9711", "arr_city": "Turin", "sched_dep": "2026-12-17T16:00:00Z",
           "dep_tz": "Europe/Rome", "self_transfer": True}
    alerts, _ = live.diff_alerts(trip, {**LANDED, "baggage": None}, {}, db.DEFAULT_SETTINGS, connection=nxt)
    msg = alerts[-1]["message"]
    assert msg == "Next: 9711 to Turin, leaving 17:00. It's a separate ticket." and alerts[-1]["tags"] == ["train"]


def test_a_leg_left_without_a_time_to_leave_by_older_code_is_worked_out_again():
    from app import reminders
    later = (datetime.now(UTC) + timedelta(days=5)).isoformat()
    trip = {"id": 1, "sched_dep": later, "local_date": later[:10], "options": {}}
    assert reminders.leave_stale(trip)  # none stored, and never tried by this version
    assert not reminders.leave_stale({**trip, "options": {"leave_v": reminders.LEAVE_VERSION}})


def test_a_train_day_trip_back_to_another_station_of_the_city():
    """Paddington to Oxford for a 3-hour meeting, back to Marylebone: Oxford is where you went."""
    def train(i, dep, arr, leaves, lands, d, a):
        return {"id": i, "kind": "uk_rail", "dep_name": dep, "arr_name": arr, "sched_dep": leaves, "sched_arr": lands,
                "dep_lat": d[0], "dep_lon": d[1], "arr_lat": a[0], "arr_lon": a[1]}
    pad, oxf, myb = (51.5165, -0.1767), (51.7535, -1.2700), (51.5225, -0.1631)
    a = train(1, "London Paddington", "Oxford", "2026-12-20T09:00:00Z", "2026-12-20T10:00:00Z", pad, oxf)
    b = train(2, "Oxford", "London Marylebone", "2026-12-20T13:00:00Z", "2026-12-20T14:05:00Z", oxf, myb)
    assert itinerary.connections(a, [a, b])["after"] is None


def test_another_city_of_the_same_name_is_not_home():
    """London to London, Ontario, through Toronto: Toronto is a change."""
    def leg(i, dep, arr, leaves, lands, d, a, dc, ac):
        return {"id": i, "kind": "flight", "dep_code": dep, "arr_code": arr, "booking_ref": "K7XQ2D", "sched_dep": leaves,
                "sched_arr": lands, "dep_lat": d[0], "dep_lon": d[1], "arr_lat": a[0], "arr_lon": a[1],
                "dep_city": dc[0], "dep_country": dc[1], "arr_city": ac[0], "arr_country": ac[1]}
    lhr, yyz, yxu = (51.4700, -0.4543), (43.6777, -79.6248), (43.0356, -81.1539)
    a = leg(1, "LHR", "YYZ", "2026-12-20T10:00:00Z", "2026-12-20T18:00:00Z", lhr, yyz, ("London", "GB"), ("Toronto", "CA"))
    b = leg(2, "YYZ", "YXU", "2026-12-20T21:00:00Z", "2026-12-20T21:50:00Z", yyz, yxu, ("Toronto", "CA"), ("London", "CA"))
    assert itinerary.connections(a, [a, b])["after"]["id"] == 2
