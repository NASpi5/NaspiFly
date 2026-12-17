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
    assert warn == [{"key": "flightaware", "name": "FlightAware AeroAPI", "status": "warn", "pct": 85}]


def test_lower_limit_in_app_is_enforced(client, mock):
    r = client.put("/api/usage/limits", json={"flightaware_budget_usd": 0.004})
    assert r.status_code == 200
    fa = entry(r.json(), "flightaware")
    assert fa["limit"]["cap"] == 0.0 and fa["status"] == "stop"  # rounded to cents: nothing can be spent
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
    r = client.put("/api/usage/limits", json={"paused": ["tfl"]})
    assert r.status_code == 400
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
    r = client.put("/api/usage/limits", json={"paused": ["flightaware", "aerodatabox"]})
    rep = r.json()
    assert entry(rep, "flightaware")["status"] == "paused" and entry(rep, "aerodatabox")["paused"] is True
    for call in (flightaware.flights("RYR8346"), flightaware.position("x"), aerodatabox.delay_stats("FR8346")):
        try:
            asyncio.run(call)
            raise AssertionError("should have been refused")
        except ProviderError as exc:
            assert "paused" in exc.message
    assert not [c for c in mock.calls if c.url.host in ("aeroapi.flightaware.com", "aerodatabox.p.rapidapi.com")]
    client.put("/api/usage/limits", json={"paused": []})
    assert not usage.is_paused("flightaware")


def test_provider_quota_headers_are_shown(client, mock):
    mock.adb_headers = {"X-RateLimit-Requests-Limit": "400", "X-RateLimit-Requests-Remaining": "312",
                        "X-RateLimit-Requests-Reset": "86400", "X-RapidAPI-Region": "eu", "X-RateLimit-Units-Limit": "600"}
    asyncio.run(aerodatabox.flight_status("FR8346", "2026-12-20"))
    rep = entry(client.get("/api/usage").json(), "aerodatabox")["reported"]
    req = next(q for q in rep if q["what"] == "requests")
    assert req["limit"] == 400 and req["remaining"] == 312
    reset = datetime.fromisoformat(req["reset_at"].replace("Z", "+00:00"))
    assert timedelta(hours=23) < reset - datetime.now(UTC) < timedelta(hours=25)
    assert any(q["what"] == "units" and q["limit"] == 600 for q in rep)


def test_low_reported_quota_warns(client, mock):
    mock.adb_headers = {"X-RateLimit-Requests-Limit": "400", "X-RateLimit-Requests-Remaining": "20"}
    asyncio.run(aerodatabox.flight_status("FR8346", "2026-12-20"))
    assert entry(client.get("/api/usage").json(), "aerodatabox")["status"] == "warn"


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
    client.put("/api/usage/limits", json={"paused": ["flightaware"]})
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
