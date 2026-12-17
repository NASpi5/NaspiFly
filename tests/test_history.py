"""Why a flight or train is usually late, from the runs Puntuale has seen."""
from datetime import date, datetime, timedelta, timezone

from app import db, stats

UTC = timezone.utc
MONDAY = date(2026, 11, 2)


def _runs(delays, kind="flight", key="AZ201", start=MONDAY):
    """One run a day from `start`: (dep_delay, arr_delay) pairs, None for a cancelled run."""
    for i, d in enumerate(delays):
        day = (start + timedelta(days=i)).isoformat()
        db.upsert_observation({"kind": kind, "key": key, "service_date": day, "dep_code": "LCY", "arr_code": "LIN",
                               "dep_delay": None if d is None else d[0], "arr_delay": None if d is None else d[1],
                               "cancelled": d is None, "source": "test", "source_id": f"{key}-{day}"})
    return db.observations(kind, key)


def _why(delays, kind="flight", limit=stats.FLIGHT_LIMIT):
    return stats.panel_from_observations(_runs(delays, kind), limit, "Recorded", "test")["why"]


def test_delays_that_start_at_the_gate(client):
    why = _why([(20, 18), (25, 24), (15, 14), (30, 28), (22, 20), (18, 17)])
    assert why == ["Delays start at the gate: it usually leaves 21 min late and arrives 19 min late."]


def test_time_made_up_on_the_way(client):
    why = _why([(20, 6), (18, 4), (25, 9), (21, 5), (19, 3)])
    assert why == ["It usually makes up time on the way: leaves 20 min late, arrives 5 min late."]
    db.execute("DELETE FROM observations")
    why = _why([(14, -2), (12, -3), (15, 0), (13, -4), (16, -1)])
    assert why == ["It usually makes up time on the way: leaves 14 min late, arrives 2 min early."]


def test_delays_that_build_up_on_the_way(client):
    why = _why([(0, 12), (2, 14), (-1, 9), (1, 12), (3, 15)], kind="uk_rail", limit=stats.TRAIN_LIMIT)
    assert why == ["Delays build up on the way: it leaves on time but arrives 12 min late."]


def test_trains_start_late_at_the_station(client):
    why = _why([(7, 8), (6, 6), (9, 10), (7, 7), (8, 9)], kind="uk_rail", limit=stats.TRAIN_LIMIT)
    assert why == ["Delays start at the station: it usually leaves 7 min late and arrives 8 min late."]


def test_small_delays_and_too_few_runs_say_nothing(client):
    assert _why([(2, 1), (0, 3), (4, 4), (1, -2), (3, 2), (0, 0)]) == []
    db.execute("DELETE FROM observations")
    # four runs with both delays are too few, even with late ones and cancellations among them
    assert _why([(30, 40), (35, 45), (40, 50), (30, 41), None, None, None, (None, 20)]) == []


def test_runs_without_a_departure_delay_say_nothing(client):
    # Italian trains: only the arrival is recorded, so where the delay comes from isn't known
    obs = _runs([(None, 25), (None, 30), (None, 20), (None, 35), (None, 28), None, None], kind="it_rail", key="IT9580")
    assert stats.panel_from_observations(obs, stats.TRAIN_LIMIT, "Recorded", "rfi")["why"] == []


def test_worst_weekday(client):
    # twelve days from a Monday: two Fridays, both late; every other day on time
    delays = [(2, 2)] * 12
    delays[4], delays[11] = (25, 25), (31, 31)
    assert MONDAY.weekday() == 0 and (MONDAY + timedelta(days=11)).weekday() == 4
    assert _why(delays) == ["Worst on Fridays: a median of 28 min late (2 runs)."]
    # with fewer than ten runs no day is singled out
    db.execute("DELETE FROM observations")
    assert _why(delays[:9]) == []
    # nor a day only a little worse than usual
    db.execute("DELETE FROM observations")
    delays = [(6, 6)] * 12
    delays[4], delays[11] = (14, 14), (15, 15)
    assert not any(s.startswith("Worst") for s in _why(delays))


def test_one_late_friday_is_not_a_pattern(client):
    delays = [(2, 2)] * 19
    delays[4] = (60, 60)  # the other two Fridays (days 11 and 18) were on time
    assert _why(delays) == []


def test_cancellations(client):
    why = _why([(2, 1), (0, 3), None, (4, 4), (1, -2), None, (3, 2)])
    assert why == ["2 of the last 7 runs were cancelled."]
    db.execute("DELETE FROM observations")
    assert _why([(2, 1), (0, 3), None, (4, 4), (1, -2), (3, 2)]) == []  # one is bad luck


def test_sentences_come_together(client):
    delays = [(20, 22)] * 12 + [None, None]
    delays[4], delays[11] = (40, 45), (38, 41)
    why = _why(delays)
    assert why == ["Delays start at the gate: it usually leaves 20 min late and arrives 22 min late.",
                   "Worst on Fridays: a median of 43 min late (2 runs).",
                   "2 of the last 14 runs were cancelled."]


def test_punctuality_panel_carries_the_why(client, mock):
    day = (datetime.now(UTC) + timedelta(days=2)).date().isoformat()
    tid = client.post("/api/trips", json={"kind": "flight", "date": day, "number": "FR8346", "dep": "STN", "arr": "BRI",
                                          "dep_time": "06:25", "arr_time": "10:05"}).json()["id"]
    st = client.get(f"/api/trips/{tid}/stats").json()
    p = st["primary"]
    assert p["source"] == "flightaware" and p["n"] == 10
    # FlightAware's last runs: it leaves a median 8 min late and gets in 2 min less late
    assert p["why"] == ["Delays start at the gate: it usually leaves 8 min late and arrives 6 min late."]
    assert all(x.get("why") in (None, []) for x in st["panels"] if x["source"] != "flightaware")
