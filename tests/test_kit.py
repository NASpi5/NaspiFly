"""Kit link: the bags from the Kit packing app on the trip page and in the packing pushes."""
import asyncio
import re
from datetime import timedelta

import httpx

from app import config, db, reminders, scheduler
from app.providers import kit
from app.util import iso, now_utc


def _kit_calls(mock, method=None):
    return [r for r in mock.calls if r.url.host == "kit.test" and (method is None or r.method == method)]


def _trip(checklist=None, hours=30):
    dep = now_utc().replace(microsecond=0) + timedelta(hours=hours)
    return db.save_trip({"kind": "flight", "code": "FR8346", "dep_code": "STN", "arr_code": "BRI", "dep_name": "London Stansted",
                         "dep_tz": "Europe/London", "arr_tz": "Europe/Rome", "sched_dep": iso(dep),
                         "sched_arr": iso(dep + timedelta(hours=2, minutes=40)), "local_date": dep.date().isoformat(),
                         "checklist": checklist if checklist is not None else [], "options": {}})


def _due_now(tid, kind):
    rid = db.execute("INSERT INTO reminders(trip_id, kind, title, due, auto, enabled) VALUES(?,?,?,?,1,1)",
                     (tid, kind, kind, iso(now_utc() - timedelta(minutes=1))))
    return rid


# ------------------------------------------------------------------ what NaspiFly reads from Kit

def test_pieces_are_the_luggage_only_and_never_a_pin(client, mock):
    r = client.get("/api/kit")
    assert r.status_code == 200
    d = r.json()
    assert d["configured"] is True and d["error"] is None
    assert [p["id"] for p in d["pieces"]] == ["backpack", "case1"]  # Kit's order, luggage only
    back, case = d["pieces"]
    assert back == {"id": "backpack", "name": "Backpack", "icon": "backpack", "packed": 1, "total": 2, "items": [
        {"id": "0a0b0c0d", "name": "Passport", "icon": "package", "qty": 0, "packed": False},
        {"id": "1a1b1c1d", "name": "Phone charger", "icon": "package", "qty": 1, "packed": True}]}
    assert [(i["name"], i["qty"], i["packed"]) for i in case["items"]] == [("Swimsuit", 0, False), ("Socks", 3, True)]
    text = r.text
    for secret in ("4821", "7305", "pin", "Gym", "Towel", "Locker 12", "the blue one", "lockers"):
        assert secret not in text
    # a second look within 20 s is answered from memory
    client.get("/api/kit")
    assert len(_kit_calls(mock)) == 1
    assert client.get("/api/config").json()["providers"]["kit"] == {"configured": True}


def test_tick_round_trip_sends_the_count_and_a_change_id(client, mock):
    r = client.put("/api/kit/items/0a0b0c0d", json={"packed": True})
    assert r.status_code == 200
    assert r.json()["item"] == {"id": "0a0b0c0d", "name": "Passport", "icon": "package", "qty": 1, "packed": True}
    p = mock.kit_patches[-1]
    assert p["id"] == "0a0b0c0d" and p["body"] == {"qty": 1} and re.fullmatch(r"[a-f0-9]{8,32}", p["op"])
    patch = _kit_calls(mock, "PATCH")[-1]
    assert patch.headers["content-type"].startswith("application/json")
    # the change shows at once: the cache was dropped
    back = client.get("/api/kit").json()["pieces"][0]
    assert back["packed"] == 2 and back["items"][0]["packed"] is True
    # packing what's already packed keeps its count; unpacking sets it to none
    client.put("/api/kit/items/3a3b3c3d", json={"packed": True})
    assert mock.kit_patches[-1]["body"] == {"qty": 3}
    r = client.put("/api/kit/items/3a3b3c3d", json={"packed": False})
    assert r.json()["item"]["qty"] == 0 and r.json()["item"]["packed"] is False and mock.kit_patches[-1]["body"] == {"qty": 0}
    ops = [x["op"] for x in mock.kit_patches]
    assert len(set(ops)) == len(ops) == 3  # every change has its own id
    # only luggage can be changed from here, and only Kit's item ids are sent on
    n = len(mock.kit_patches)
    r = client.put("/api/kit/items/a1b2c3d4", json={"packed": False})  # the towel in the gym bag
    assert r.status_code == 400 and "bags" in r.json()["detail"]
    assert client.put("/api/kit/items/ABCDEF12", json={"packed": True}).status_code == 400
    assert len(mock.kit_patches) == n
    # an item deleted in Kit meanwhile is said so
    mock.kit["items"] = [i for i in mock.kit["items"] if i["id"] != "2a2b2c2d"]
    kit.forget()
    assert client.put("/api/kit/items/2a2b2c2d", json={"packed": True}).status_code == 400


def test_kit_error_answers_are_put_plainly(client, mock, monkeypatch):
    real = mock.kit_api

    def deleted_meanwhile(request):  # in Kit between our look and our change
        if request.method == "PATCH":
            return httpx.Response(404, json={"error": "that item is gone"})
        return real(request)
    monkeypatch.setattr(mock, "kit_api", deleted_meanwhile)
    r = client.put("/api/kit/items/0a0b0c0d", json={"packed": True})
    assert r.status_code == 502 and r.json()["detail"] == "kit: Kit said: that item is gone"
    monkeypatch.setattr(mock, "kit_api", lambda request: httpx.Response(403, json={"error": "loopback only"}))
    kit.forget()
    assert "127.0.0.1" in client.get("/api/kit").json()["error"]


def test_kit_bags_default_and_validation(client, mock):
    mock.kit["locations"].append({"id": "case2", "name": "Suitcase 2", "icon": "suitcase", "tone": 6, "group": "luggage"})
    tid = _trip()
    pieces = asyncio.run(kit.pieces())
    assert [p["id"] for p in pieces] == ["backpack", "case1", "case2"]
    # nothing chosen yet: every bag with something in it
    assert [p["id"] for p in kit.bags_for(db.get_trip(tid), pieces)] == ["backpack", "case1"]
    assert kit.unpacked_for(db.get_trip(tid), pieces) == ["Passport", "Swimsuit"]
    t = client.put(f"/api/trips/{tid}", json={"kit_bags": ["case1", "case2", "case1"]}).json()
    assert t["options"]["kit_bags"] == ["case1", "case2"]
    assert kit.unpacked_for(db.get_trip(tid), pieces) == ["Swimsuit"]
    t = client.put(f"/api/trips/{tid}", json={"kit_bags": []}).json()
    assert t["options"]["kit_bags"] == [] and kit.unpacked_for(db.get_trip(tid), pieces) == []
    # other edits leave the choice alone
    t = client.put(f"/api/trips/{tid}", json={"seat": "12A"}).json()
    assert t["options"]["kit_bags"] == [] and t["seat"] == "12A"
    for bad in (["Case 1"], ["a" * 17], [""], [f"b{i}" for i in range(9)], ["case1", 3]):
        r = client.put(f"/api/trips/{tid}", json={"kit_bags": bad})
        assert r.status_code in (400, 422), bad
    assert db.get_trip(tid)["options"]["kit_bags"] == []


# ------------------------------------------------------------------ the packing pushes

def test_reminder_text_includes_unpacked_kit_items(client, mock):
    tid = _trip([{"text": "Boarding pass", "done": False}, {"text": "swimsuit", "done": False},
                 {"text": "Plug adapter", "done": True}])
    _due_now(tid, "night_before")
    assert asyncio.run(scheduler.send_due_reminders()) == 1
    msg = mock.ntfy[-1]["message"]
    # the trip's list first, then Kit's, each thing once whatever its case; packed things left out
    assert "Pack: Boarding pass · swimsuit · Passport" in msg
    assert "Swimsuit" not in msg and "Phone charger" not in msg and "Socks" not in msg and "Plug adapter" not in msg
    assert "Don't forget your passport" in msg  # Passport is only on Kit's list, still unpacked
    # time to leave lists them too; the check-in push doesn't ask Kit
    _due_now(tid, "leave")
    asyncio.run(scheduler.send_due_reminders())
    assert "Got everything? Boarding pass · swimsuit · Passport" in mock.ntfy[-1]["message"]
    asked = len(_kit_calls(mock))
    _due_now(tid, "checkin")
    asyncio.run(scheduler.send_due_reminders())
    assert len(_kit_calls(mock)) == asked and len(mock.ntfy) == 3
    # bags left at home aren't in it
    client.put(f"/api/trips/{tid}", json={"kit_bags": ["case1"]})
    _due_now(tid, "night_before")
    kit.forget()
    asyncio.run(scheduler.send_due_reminders())
    assert "Passport" not in mock.ntfy[-1]["message"] and "passport" not in mock.ntfy[-1]["message"].lower()


def test_render_merges_kit_items_without_repeats():
    trip = {"id": 1, "kind": "flight", "code": "AZ201", "dep_code": "LCY", "arr_code": "LIN", "dep_tz": "Europe/London",
            "sched_dep": "2026-12-20T09:05:00Z", "checklist": [{"text": "Phone  charger", "done": False}], "options": {}}
    rem = {"kind": "night_before", "due": "2026-12-19T21:00:00Z"}
    out = reminders.render(rem, trip, extra_unpacked=["phone charger", "PASSPORT", ""])
    assert "Pack: Phone  charger · PASSPORT" in out["message"] and "Don't forget your passport" in out["message"]
    assert "passport" not in reminders.render(rem, trip)["message"].lower()  # without Kit: as before


def test_kit_down_answers_with_an_error_and_pushes_still_go(client, mock):
    mock.kit_down = True
    r = client.get("/api/kit")
    assert r.status_code == 200
    d = r.json()
    assert d["configured"] is True and d["pieces"] == [] and "isn't answering" in d["error"]
    r = client.put("/api/kit/items/0a0b0c0d", json={"packed": True})
    assert r.status_code == 502 and "isn't answering" in r.json()["detail"]
    tid = _trip([{"text": "Boarding pass", "done": False}])
    rid = _due_now(tid, "night_before")
    assert asyncio.run(scheduler.send_due_reminders()) == 1
    assert "Pack: Boarding pass" in mock.ntfy[-1]["message"]
    assert db.row("SELECT status FROM reminders WHERE id=?", (rid,))["status"] == "sent"
    # Kit answering something that isn't its state is a failure too, not a crash
    mock.kit_down = False
    mock.kit = {"oops": True}
    kit.forget()
    assert client.get("/api/kit").json()["error"]


def test_kit_not_set_up(client, mock, monkeypatch):
    monkeypatch.setattr(config, "KIT_URL", "")
    assert client.get("/api/kit").json() == {"configured": False, "pieces": [], "error": None}
    assert client.put("/api/kit/items/0a0b0c0d", json={"packed": True}).status_code == 404
    assert client.get("/api/config").json()["providers"]["kit"]["configured"] is False
    tid = _trip([{"text": "Boarding pass", "done": False}])
    _due_now(tid, "night_before")
    assert asyncio.run(scheduler.send_due_reminders()) == 1
    assert _kit_calls(mock) == [] and "Passport" not in mock.ntfy[-1]["message"]


def test_a_train_takes_no_kit_bags_until_some_are_chosen(client, mock):
    dep = now_utc().replace(microsecond=0) + timedelta(hours=30)
    tid = db.save_trip({"kind": "uk_rail", "dep_code": "LST", "arr_code": "SSD", "dep_name": "London Liverpool Street",
                        "arr_name": "Southend Central", "dep_tz": "Europe/London", "arr_tz": "Europe/London",
                        "sched_dep": iso(dep), "sched_arr": iso(dep + timedelta(minutes=47)),
                        "local_date": dep.date().isoformat(),
                        "checklist": [{"text": "Ticket / railcard", "done": False}], "options": {}})
    pieces = asyncio.run(kit.pieces())
    assert kit.bags_for(db.get_trip(tid), pieces) == [] and kit.unpacked_for(db.get_trip(tid), pieces) == []
    _due_now(tid, "night_before")
    assert asyncio.run(scheduler.send_due_reminders()) == 1
    msg = mock.ntfy[-1]["message"]
    assert "Pack: Ticket / railcard" in msg
    assert "Passport" not in msg and "passport" not in msg.lower() and "Swimsuit" not in msg
    # a bag chosen for it on its page: that bag is in the push
    client.put(f"/api/trips/{tid}", json={"kit_bags": ["case1"]})
    assert [p["id"] for p in kit.bags_for(db.get_trip(tid), pieces)] == ["case1"]
    _due_now(tid, "night_before")
    asyncio.run(scheduler.send_due_reminders())
    assert "Pack: Ticket / railcard · Swimsuit" in mock.ntfy[-1]["message"]


def test_ticked_on_the_trip_list_is_packed_whatever_kit_says(client, mock):
    tid = _trip([{"text": "passport", "done": True}, {"text": "Boarding pass", "done": False}])
    _due_now(tid, "night_before")
    assert asyncio.run(scheduler.send_due_reminders()) == 1
    msg = mock.ntfy[-1]["message"]
    # Kit's backpack still has its Passport at none: the tick on the trip's list says it's packed
    assert "Pack: Boarding pass · Swimsuit" in msg
    assert "Passport" not in msg and "passport" not in msg.lower()
