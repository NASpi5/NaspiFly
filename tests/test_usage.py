"""Usage and limits: what each data source has cost, the limits set in the app, the pause, quota headers, alerts."""
import asyncio
from datetime import datetime, timedelta, timezone

from app import config, db, usage
from app.providers import aerodatabox, flightaware
from app.providers.http import ProviderError

UTC = timezone.utc


def entry(rep, key):
    return next(p for p in rep["providers"] if p["key"] == key)


def test_usage_is_counted_by_day_and_month(client):
    db.add_usage("flightaware", 1, 0.005)
    db.add_usage("flightaware", 1, 0.01)
    db.add_usage("tfl", 3)
    rep = client.get("/api/usage").json()
    fa = entry(rep, "flightaware")
    assert fa["month"] == {"calls": 2, "cost": 0.015}
    assert fa["today"] == {"calls": 2, "cost": 0.015}
    assert len(fa["series"]) == usage.DAYS and fa["series"][-1] == 0.015 and fa["series_unit"] == "usd"
    assert entry(rep, "tfl")["series"][-1] == 3
    # every source in the catalogue is on the page, keys never are
    keys = {p["key"] for p in rep["providers"]}
    assert {"flightaware", "aerodatabox", "adsb", "metar", "hsp", "ldb", "rfi", "transitous", "tfl", "wikimedia",
            "postcodes", "ntfy"} <= keys
    assert "fa-test" not in str(rep) and "adb-test" not in str(rep)
    # resets on the 1st of next month (UTC)
    assert rep["resets_on"].endswith("-01") and rep["resets_on"] > datetime.now(UTC).date().isoformat()


def test_flightaware_limit_projection_and_status(client):
    db.add_usage("flightaware", 1, config.FLIGHTAWARE_BUDGET_USD * 0.85)
    fa = entry(client.get("/api/usage").json(), "flightaware")
    lim = fa["limit"]
    assert lim["unit"] == "usd" and lim["cap"] == config.FLIGHTAWARE_BUDGET_USD and lim["own"] is False
    assert lim["pct"] == 85 and fa["status"] == "warn"
    assert lim["projected"] >= lim["used"]
    warn = client.get("/api/config").json()["usage_warn"]
    assert warn == [{"key": "flightaware", "name": "FlightAware AeroAPI", "status": "warn", "pct": 85,
                     "why": {"reason": "limit"}, "via": None}]


def test_lower_limit_in_app_is_enforced(client, mock):
    r = client.put("/api/usage/limits", json={"flightaware_budget_usd": 0.004})
    assert r.status_code == 200
    fa = entry(r.json(), "flightaware")
    assert fa["limit"]["cap"] == 0.0 and fa["status"] == "paused" and fa["why"] == {"reason": "zero"}  # cents: $0
    assert usage.fa_budget() == 0.0
    try:
        asyncio.run(flightaware.flights("RYR8346"))
        raise AssertionError("should have been refused")
    except ProviderError as exc:
        assert "budget $0.00 reached" in exc.message
    assert not [c for c in mock.calls if c.url.host == "aeroapi.flightaware.com"]
    assert client.get("/api/config").json()["providers"]["flightaware"]["budget"] == 0.0
    # back to the .env ceiling
    r = client.put("/api/usage/limits", json={"reset": ["flightaware_budget_usd"]})
    assert entry(r.json(), "flightaware")["limit"]["cap"] == config.FLIGHTAWARE_BUDGET_USD


def test_limit_above_the_env_ceiling_is_refused(client):
    r = client.put("/api/usage/limits", json={"flightaware_budget_usd": config.FLIGHTAWARE_BUDGET_USD + 1})
    assert r.status_code == 400 and ".env" in r.json()["detail"]
    r = client.put("/api/usage/limits", json={"aerodatabox_max_units": int(config.AERODATABOX_MAX_UNITS) + 1})
    assert r.status_code == 400
    r = client.put("/api/usage/limits", json={"pause": {"tfl": True}})
    assert r.status_code in (400, 422)
    assert usage.fa_budget() == config.FLIGHTAWARE_BUDGET_USD


def test_aerodatabox_lower_cap(client, mock):
    client.put("/api/usage/limits", json={"aerodatabox_max_units": 3})
    asyncio.run(aerodatabox.flight_status("FR8346", "2026-12-20"))  # 2 units
    try:
        asyncio.run(aerodatabox.flight_status("FR8346", "2026-12-20"))  # would be 4
        raise AssertionError("should have been refused")
    except ProviderError as exc:
        assert "cap of 3 units" in exc.message
    a = entry(client.get("/api/usage").json(), "aerodatabox")
    assert a["limit"]["used"] == 2 and a["limit"]["cap"] == 3 and a["limit"]["own"] is True
    assert a["status"] == "stop" and a["limit"]["full"] is True  # 1 unit left, a status costs 2


def test_pause_stops_paid_calls(client, mock):
    client.put("/api/usage/limits", json={"pause": {"flightaware": True}})
    r = client.put("/api/usage/limits", json={"pause": {"aerodatabox": True}})  # a change: FlightAware stays paused
    rep = r.json()
    assert entry(rep, "flightaware")["status"] == "paused" and entry(rep, "aerodatabox")["paused"] is True
    for call in (flightaware.flights("RYR8346"), flightaware.position("x"), aerodatabox.delay_stats("FR8346")):
        try:
            asyncio.run(call)
            raise AssertionError("should have been refused")
        except ProviderError as exc:
            assert "paused" in exc.message
    assert not [c for c in mock.calls if c.url.host in ("aeroapi.flightaware.com", "aerodatabox.p.rapidapi.com")]
    client.put("/api/usage/limits", json={"pause": {"flightaware": False}})
    assert not usage.is_paused("flightaware") and usage.is_paused("aerodatabox")


def test_provider_quota_headers_are_shown(client, mock):
    mock.adb_headers = {"X-RateLimit-Requests-Limit": "400", "X-RateLimit-Requests-Remaining": "312",
                        "X-RateLimit-Requests-Reset": "86400", "X-RapidAPI-Region": "eu", "X-RateLimit-Units-Limit": "600",
                        "X-RateLimit-Limit": "5", "X-RateLimit-Remaining": "0"}  # a per-second limit, kept apart
    asyncio.run(aerodatabox.flight_status("FR8346", "2026-12-20"))
    rep = entry(client.get("/api/usage").json(), "aerodatabox")["reported"]
    req = next(q for q in rep if q["what"] == "requests")
    assert req["limit"] == 400 and req["remaining"] == 312
    reset = datetime.fromisoformat(req["reset_at"].replace("Z", "+00:00"))
    assert timedelta(hours=23) < reset - datetime.now(UTC) < timedelta(hours=25)
    assert any(q["what"] == "units" and q["limit"] == 600 for q in rep)
    window = next(q for q in rep if q["what"] == usage.WINDOW)
    assert window["limit"] == 5 and window["remaining"] == 0 and req["remaining"] == 312  # not mixed together
    assert entry(client.get("/api/usage").json(), "aerodatabox")["status"] == "ok"  # a short-term window isn't the plan


def test_low_reported_quota_warns(client, mock):
    mock.adb_headers = {"X-RateLimit-Requests-Limit": "400", "X-RateLimit-Requests-Remaining": "20",
                        "X-RateLimit-Requests-Reset": "3600"}
    asyncio.run(aerodatabox.flight_status("FR8346", "2026-12-20"))
    a = entry(client.get("/api/usage").json(), "aerodatabox")
    assert a["status"] == "warn" and a["why"]["reason"] == "provider" and a["why"]["remaining"] == 20
    warn = client.get("/api/config").json()["usage_warn"]
    assert warn[0]["why"]["reason"] == "provider" and warn[0]["via"] == "rapidapi"


def test_used_up_plan_stops_calls_until_it_renews(client, mock):
    mock.adb_headers = {"X-RateLimit-Requests-Limit": "400", "X-RateLimit-Requests-Remaining": "0",
                        "X-RateLimit-Requests-Reset": "7200"}
    asyncio.run(aerodatabox.flight_status("FR8346", "2026-12-20"))
    n = len(mock.calls)
    try:
        asyncio.run(aerodatabox.flight_status("FR8346", "2026-12-20"))
        raise AssertionError("should have been refused")
    except ProviderError as exc:
        assert "used up" in exc.message
    assert len(mock.calls) == n
    assert entry(client.get("/api/usage").json(), "aerodatabox")["status"] == "stop"


def test_quota_from_an_ended_period_is_left_out(client):
    old = (datetime.now(UTC) - timedelta(days=3)).isoformat().replace("+00:00", "Z")
    db.cache_put("ratelimit:aerodatabox", {"at": old, "headers": {
        "x-ratelimit-requests-limit": "400", "x-ratelimit-requests-remaining": "0", "x-ratelimit-requests-reset": "86400"}})
    a = entry(client.get("/api/usage").json(), "aerodatabox")
    assert a["reported"] == [] and a["status"] == "ok"
    assert usage.quota_refusal("aerodatabox", 2) is None


def test_odd_quota_headers_never_break_the_app(client):
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    for headers in ({"x-ratelimit-requests-limit": "400", "x-ratelimit-requests-reset": "1781740800000"},  # ms epoch
                    {"x-ratelimit-requests-limit": "inf", "x-ratelimit-requests-remaining": "1e400"},
                    {"x-ratelimit-requests-limit": "400", "x-ratelimit-requests-reset": "-99999999999999"},
                    {"ratelimit-limit": "nan", "ratelimit-reset": "abc"}):
        db.cache_put("ratelimit:tfl", {"at": now, "headers": headers})
        assert client.get("/api/usage").status_code == 200
        assert client.get("/api/config").status_code == 200
    db.cache_put("ratelimit:tfl", {"at": now, "headers": {"x-ratelimit-requests-limit": "400",
                                                           "x-ratelimit-requests-reset": "1813276800000"}})
    q = entry(client.get("/api/usage").json(), "tfl")["reported"][0]
    assert q["reset_at"].startswith("2027-06-18")  # read as milliseconds


def test_config_survives_a_broken_usage_report(client, monkeypatch):
    monkeypatch.setattr(usage, "report", lambda *a, **k: 1 / 0)
    r = client.get("/api/config")
    assert r.status_code == 200 and r.json()["usage_warn"] == []


def test_aerodatabox_limit_of_zero_stops_every_call(client, mock):
    r = client.put("/api/usage/limits", json={"aerodatabox_max_units": 0})
    a = entry(r.json(), "aerodatabox")
    assert a["limit"]["cap"] == 0 and a["status"] == "paused" and a["why"] == {"reason": "zero"}
    assert client.get("/api/config").json()["usage_warn"] == []  # a choice, not a warning
    db.add_usage("aerodatabox", 2)
    assert asyncio.run(usage.check_alerts()) == 0  # and no "used up" push every month
    try:
        asyncio.run(aerodatabox.flight_status("FR8346", "2026-12-20"))
        raise AssertionError("should have been refused")
    except ProviderError as exc:
        assert "cap of 0 units" in exc.message
    assert not [c for c in mock.calls if c.url.host == "aerodatabox.p.rapidapi.com"]


def test_no_cap_in_env_means_none(client, mock, monkeypatch):
    monkeypatch.setattr(config, "AERODATABOX_MAX_UNITS", 0)
    a = entry(client.get("/api/usage").json(), "aerodatabox")
    assert a["limit"]["cap"] is None and a["limit"]["pct"] is None and a["status"] == "ok"
    assert client.get("/api/config").json()["providers"]["aerodatabox"]["cap"] is None
    asyncio.run(aerodatabox.flight_status("FR8346", "2026-12-20"))  # not refused
    r = client.put("/api/usage/limits", json={"aerodatabox_max_units": 5000})  # no ceiling: any limit
    assert entry(r.json(), "aerodatabox")["limit"]["cap"] == 5000


def test_just_under_the_budget_is_not_called_stopped(client):
    budget = config.FLIGHTAWARE_BUDGET_USD
    db.add_usage("flightaware", 1, budget - 0.02)  # 99.6%: four more flight pages fit
    fa = entry(client.get("/api/usage").json(), "flightaware")
    assert fa["status"] == "warn" and fa["limit"]["pct"] == 99 and fa["limit"]["full"] is False


def test_wipe_keeps_what_the_apis_cost_and_the_limits(client, mock):
    db.add_usage("flightaware", 1, 4.40)
    db.add_usage("rfi", 3)
    db.add_usage("tfl", 2)
    client.put("/api/usage/limits", json={"pause": {"aerodatabox": True}, "flightaware_budget_usd": 4.45})
    assert client.post("/api/wipe", json={"confirm": "DELETE"}).json()["ok"]
    assert db.get_usage("flightaware")["cost"] == 4.40
    assert usage.is_paused("aerodatabox") and usage.fa_budget() == 4.45
    assert db.rows("SELECT * FROM usage_day WHERE provider='flightaware'")
    # the free sources' counts go: by day they'd say when you used Italian or London journeys
    assert not db.rows("SELECT * FROM usage WHERE provider IN ('rfi', 'tfl')")
    assert not db.rows("SELECT * FROM usage_day WHERE provider IN ('rfi', 'tfl')")


def test_alerts_once_at_80_and_once_at_100(client, mock):
    budget = config.FLIGHTAWARE_BUDGET_USD
    db.add_usage("flightaware", 1, budget * 0.81)
    assert asyncio.run(usage.check_alerts()) == 1
    assert asyncio.run(usage.check_alerts()) == 0  # once a month
    assert "81% of this month's limit" in mock.ntfy[-1]["title"]
    assert mock.ntfy[-1]["click"].endswith("/#/usage")
    db.add_usage("flightaware", 1, budget * 0.2)
    assert asyncio.run(usage.check_alerts()) == 1
    assert "used up" in mock.ntfy[-1]["title"] and mock.ntfy[-1]["priority"] == 4
    assert asyncio.run(usage.check_alerts()) == 0
    assert len(mock.ntfy) == 2


def test_no_80_push_after_jumping_to_100(client, mock):
    db.add_usage("flightaware", 1, config.FLIGHTAWARE_BUDGET_USD)
    assert asyncio.run(usage.check_alerts()) == 1
    assert asyncio.run(usage.check_alerts()) == 0
    assert len(mock.ntfy) == 1 and "used up" in mock.ntfy[0]["title"]


def test_paused_source_sends_no_alert(client, mock):
    client.put("/api/usage/limits", json={"pause": {"flightaware": True}})
    db.add_usage("flightaware", 1, config.FLIGHTAWARE_BUDGET_USD)
    assert asyncio.run(usage.check_alerts()) == 0


def test_transitous_daily_cap_shown(client):
    db.cache_put(f"transitous-plans-{datetime.now(UTC).date().isoformat()}", 12)
    t = entry(client.get("/api/usage").json(), "transitous")
    assert t["limit"]["per"] == "day" and t["limit"]["used"] == 12
    assert t["limit"]["cap"] == config.TRANSITOUS_MAX_PLANS_PER_DAY


def test_old_daily_rows_are_tidied(client):
    db.execute("INSERT INTO usage_day(provider, day, calls, cost) VALUES('tfl', '2020-01-01', 5, 0)")
    from app import scheduler
    now = datetime(2026, 12, 18, 4, 5, tzinfo=UTC)  # 04:05 in London, the tidy-up hour
    asyncio.run(scheduler.maintenance(now))
    assert not db.rows("SELECT * FROM usage_day WHERE day='2020-01-01'")


def test_quota_from_another_key_or_marketplace_is_ignored(client, mock, monkeypatch):
    mock.adb_headers = {"X-RateLimit-Requests-Limit": "400", "X-RateLimit-Requests-Remaining": "0",
                        "X-RateLimit-Requests-Reset": "2500000"}
    asyncio.run(aerodatabox.flight_status("FR8346", "2026-12-20"))
    assert usage.quota_refusal("aerodatabox", 2)
    monkeypatch.setattr(config, "AERODATABOX_API_KEY", "adb-new")  # a new key: the old plan's quota says nothing
    assert usage.quota_refusal("aerodatabox", 2) is None
    assert entry(client.get("/api/usage").json(), "aerodatabox")["reported"] == []
    monkeypatch.setattr(config, "AERODATABOX_API_KEY", "adb-test")
    monkeypatch.setattr(config, "AERODATABOX_VIA", "apimarket")  # nor does a move to the other marketplace
    assert usage.quota_refusal("aerodatabox", 2) is None


def test_ask_again_after_a_plan_upgrade(client, mock):
    mock.adb_headers = {"X-RateLimit-Requests-Limit": "400", "X-RateLimit-Requests-Remaining": "0",
                        "X-RateLimit-Requests-Reset": "2500000"}
    asyncio.run(aerodatabox.flight_status("FR8346", "2026-12-20"))
    assert entry(client.get("/api/usage").json(), "aerodatabox")["status"] == "stop"
    r = client.put("/api/usage/limits", json={"recheck": ["aerodatabox"]})
    assert r.status_code == 200 and entry(r.json(), "aerodatabox")["status"] == "ok"
    mock.adb_headers = {"X-RateLimit-Requests-Limit": "1000", "X-RateLimit-Requests-Remaining": "999",
                        "X-RateLimit-Requests-Reset": "2500000"}
    asyncio.run(aerodatabox.flight_status("FR8346", "2026-12-20"))  # asked again, and it answers
    assert entry(client.get("/api/usage").json(), "aerodatabox")["reported"][0]["remaining"] == 999
    assert client.put("/api/usage/limits", json={"recheck": ["tfl"]}).status_code in (400, 422)


def test_resuming_from_pause_asks_the_quota_afresh(client, mock):
    mock.adb_headers = {"X-RateLimit-Requests-Limit": "400", "X-RateLimit-Requests-Remaining": "0",
                        "X-RateLimit-Requests-Reset": "2500000"}
    asyncio.run(aerodatabox.flight_status("FR8346", "2026-12-20"))
    client.put("/api/usage/limits", json={"pause": {"aerodatabox": True}})
    client.put("/api/usage/limits", json={"pause": {"aerodatabox": False}})
    assert usage.quota_refusal("aerodatabox", 2) is None


def test_quota_with_no_limit_header_still_shows_as_stopped(client, mock):
    mock.adb_headers = {"X-RateLimit-Units-Remaining": "0", "X-RateLimit-Units-Reset": "86400"}
    asyncio.run(aerodatabox.flight_status("FR8346", "2026-12-20"))
    a = entry(client.get("/api/usage").json(), "aerodatabox")
    assert usage.quota_refusal("aerodatabox", 2)
    assert a["status"] == "stop" and a["why"]["reason"] == "provider" and a["why"]["limit"] is None
