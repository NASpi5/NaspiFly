"""Kit, your own packing and locker app on this Pi: the bags you travel with and what's packed in them.

Only Kit's luggage places (its packing lists) are taken from its answer: each bag's name and its items' names
and counts. Lockers, PINs and every other place are dropped the moment the answer arrives, so nothing of them
is kept, logged or passed on. Kit answers its API on loopback only, and refuses cross-site requests.
"""
from __future__ import annotations

import json
import re
import secrets
import time

from .. import config
from .http import NotConfigured, ProviderError, json_body, request

PROVIDER = "kit"
ITEM_ID = re.compile(r"^[a-f0-9]{8}$")
PLACE_ID = re.compile(r"^[a-z0-9]{1,16}$")
ICON = re.compile(r"^[a-z0-9-]{1,32}$")
CACHE_S = 20  # a trip page and its ticks within this see one answer
_cache: dict = {}


def configured() -> bool:
    return bool(config.KIT_URL)


def forget() -> None:
    _cache.clear()


def _qty(v) -> int:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def _item(it: dict) -> dict:
    qty = max(0, _qty(it.get("qty")))
    icon = it.get("icon") if isinstance(it.get("icon"), str) and ICON.match(it["icon"]) else "package"
    return {"id": it["id"], "name": str(it.get("name") or "")[:48], "icon": icon, "qty": qty, "packed": qty >= 1}


def slim(state) -> list[dict]:
    """The luggage places of Kit's state, in Kit's order, each with its items; nothing else."""
    if not isinstance(state, dict) or not isinstance(state.get("locations"), list):
        raise ProviderError(PROVIDER, "the answer wasn't Kit's state")
    items = [it for it in state.get("items") or [] if isinstance(it, dict)
             and isinstance(it.get("id"), str) and ITEM_ID.match(it["id"])]
    out = []
    for loc in state["locations"]:
        if not isinstance(loc, dict) or loc.get("group") != "luggage":
            continue
        pid = loc.get("id")
        if not isinstance(pid, str) or not PLACE_ID.match(pid):
            continue
        mine = [_item(it) for it in items if it.get("loc") == pid]
        icon = loc.get("icon") if isinstance(loc.get("icon"), str) and ICON.match(loc["icon"]) else "suitcase"
        out.append({"id": pid, "name": str(loc.get("name") or loc.get("short") or pid)[:40], "icon": icon,
                    "items": mine, "packed": sum(1 for it in mine if it["packed"]), "total": len(mine)})
    return out


async def _call(method: str, path: str, **kw):
    try:
        return await request(PROVIDER, method, config.KIT_URL + path, timeout=8.0, **kw)
    except ProviderError as exc:
        if exc.status == 403:  # Kit only lets this machine read and change it
            raise ProviderError(PROVIDER, "Kit refused: it only answers on this machine, so KIT_URL should be "
                                          "http://127.0.0.1:8330", 403) from None
        if exc.status is None:
            raise ProviderError(PROVIDER, f"Kit isn't answering ({exc.message})") from None
        said = None
        try:  # Kit says what was wrong as {"error": "..."}
            said = json.loads(exc.message.split(": ", 1)[1]).get("error")
        except (IndexError, ValueError, AttributeError):
            pass
        raise ProviderError(PROVIDER, f"Kit said: {said}" if isinstance(said, str) and said else exc.message,
                            exc.status) from None


async def pieces(fresh: bool = False) -> list[dict]:
    """[{id, name, icon, items: [{id, name, icon, qty, packed}], packed, total}] for Kit's luggage."""
    if not configured():
        return []
    hit = _cache.get("pieces")
    if hit is not None and not fresh and time.monotonic() - _cache["at"] < CACHE_S:
        return hit
    got = slim(json_body(PROVIDER, await _call("GET", "/api/state")))
    _cache.update(pieces=got, at=time.monotonic())
    return got


async def set_packed(item_id: str, packed: bool) -> dict:
    """Tick or untick a luggage item in Kit. Packing keeps a count above 1 (three pairs of socks stay three);
    unpacking sets it to 0. Only items in a luggage place can be changed from here."""
    if not configured():
        raise NotConfigured(PROVIDER, "Kit isn't set up (KIT_URL)")
    if not isinstance(item_id, str) or not ITEM_ID.match(item_id):
        raise ValueError("That isn't a Kit item.")
    now = next((it for p in await pieces(fresh=True) for it in p["items"] if it["id"] == item_id), None)
    if now is None:
        raise ValueError("That item isn't in one of your Kit bags any more.")
    qty = max(1, now["qty"]) if packed else 0
    # A change id of our own: should Kit get the change but its answer be lost, sending it again changes nothing.
    resp = await _call("PATCH", f"/api/items/{item_id}", json={"qty": qty}, headers={"X-Kit-Op": secrets.token_hex(8)})
    forget()
    body = json_body(PROVIDER, resp)
    it = body.get("item") if isinstance(body, dict) else None
    if not isinstance(it, dict) or it.get("id") != item_id:
        raise ProviderError(PROVIDER, "that item is gone from Kit")
    return _item(it)


def bags_for(trip: dict, all_pieces: list[dict]) -> list[dict]:
    """The bags this trip uses: the ones chosen on its page. Until then a flight takes every bag with something in
    it, and a train none: a day on the train to the coast doesn't want the suitcase (and its passport) in its pushes."""
    chosen = (trip.get("options") or {}).get("kit_bags")
    if not isinstance(chosen, list):
        return [p for p in all_pieces if p["total"]] if trip.get("kind") == "flight" else []
    return [p for p in all_pieces if p["id"] in chosen]


def unpacked_for(trip: dict, all_pieces: list[dict]) -> list[str]:
    return [it["name"] for p in bags_for(trip, all_pieces) for it in p["items"] if not it["packed"] and it["name"]]
