"""RFI live station boards (iechub.rfi.it): the departure and arrival screens of every Italian station, for
every operator (Trenitalia, Italo, Trenord...). Public pages, no key. Puntuale reads a board only while one of
your trains is due there, and keeps each copy for a minute.
"""
from __future__ import annotations

import difflib
import re
from html import unescape
from html.parser import HTMLParser

from .. import config, db
from .http import NotConfigured, ProviderError, request

PROVIDER = "rfi"
STATIONS_KEY = "rfi-stations-v2"  # bumped when norm() changes: the names are stored normalised
STATIONS_MAX_AGE_S = 30 * 86400
BOARD_MAX_AGE_S = 60
_ABBR = (("C.LE", "CENTRALE"), ("P.TA", "PORTA"), ("P.ZZA", "PIAZZA"), ("STAZ.", "STAZIONE"))
_SAINTS = {"SAN", "SANTA", "SANTO", "SANT", "S"}
_SELECT = re.compile(r'<select[^>]*name="PlaceId"[^>]*>(.*?)</select>', re.S | re.I)
_OPTION = re.compile(r'<option[^>]*value="(\d+)"[^>]*>([^<]+)</option>', re.I)


def configured() -> bool:
    return config.ITALIAN_TRAINS_ENABLED


def norm(name: str | None) -> str:
    """'FIRENZE S.MARIA NOVELLA' and 'Firenze Santa Maria Novella' -> 'FIRENZE S MARIA NOVELLA'."""
    s = re.sub(r"\bSANT[`'’]", "S ", (name or "").upper())  # Sant'Agata is S.AGATA on the boards
    s = re.sub(r"[`'’]", "", s)
    for short, full in _ABBR:
        s = s.replace(short, full + " ")
    return " ".join("S" if w in _SAINTS else w for w in re.sub(r"[^A-Z0-9]+", " ", s).split())


def match(name: str | None, index: dict) -> tuple[str, str] | None:
    """Find a station in RFI's list by the name a timetable uses: (place id, name as RFI writes it)."""
    n = norm(name)
    if not n or not index:
        return None
    if n in index:
        return tuple(index[n])
    first = n.split(" ", 1)[0]
    same = [k for k in index if k.split(" ", 1)[0] == first]
    longer = [k for k in same if k.startswith(n + " ")]  # CIVITANOVA MARCHE -> ...-MONTEGRANARO
    if len(longer) == 1:
        return tuple(index[longer[0]])
    shorter = [k for k in same if n.startswith(k + " ")]  # RHO FIERA MILANO -> RHO FIERA
    if shorter:
        return tuple(index[max(shorter, key=len)])
    close = difflib.get_close_matches(n, same, n=1, cutoff=0.85)  # TRIESTE AEROPORTO -> TRIESTE AIRPORT
    return tuple(index[close[0]]) if close else None


async def stations() -> dict:
    """{normalised name: [place id, name]}, from the station picker on RFI's page; refreshed monthly."""
    cached = db.cache_get(STATIONS_KEY, max_age_s=STATIONS_MAX_AGE_S)
    if cached:
        return cached
    if not configured():
        raise NotConfigured(PROVIDER, "ITALIAN_TRAINS_ENABLED=0")
    resp = await request(PROVIDER, "GET", f"{config.RFI_URL}/Home", retries=1, headers={"Accept": "text/html"})
    db.add_usage(PROVIDER, 1, 0)
    block = _SELECT.search(resp.text)
    out: dict = {}
    for pid, name in _OPTION.findall(block.group(1) if block else ""):
        name = unescape(name).strip()
        out.setdefault(norm(name), [pid, name])
    if len(out) < 50:
        stale = db.cache_get(STATIONS_KEY)
        if stale:
            return stale
        raise ProviderError(PROVIDER, "station list not found on the page (has it changed?)")
    db.cache_put(STATIONS_KEY, out)
    return out


async def place(name: str | None) -> tuple[str, str] | None:
    return match(name, await stations())


def place_cached(name: str | None) -> tuple[str, str] | None:
    """Same as place(), without going online (for links)."""
    return match(name, db.cache_get(STATIONS_KEY) or {})


def monitor_url(place_id: str, arrivals: bool = False) -> str:
    return f"{config.RFI_URL}/Monitor?placeId={place_id}&arrivals={'True' if arrivals else 'False'}"


class _BoardParser(HTMLParser):
    """Rows are <tr name="treno">; each cell says what it holds in its headers attribute (HTreno, HRitardo...)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[dict] = []
        self._row: dict | None = None
        self._cell: str | None = None
        self._depth = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "tr" and a.get("name") == "treno" and self._cell is None:
            self._row = {"id": (a.get("id") or "").strip(), "cells": {}, "alts": {}, "btn": None}
            return
        if self._row is None:
            return
        if tag == "td":
            if self._cell is None:
                self._cell = a.get("headers") or a.get("id") or f"c{len(self._row['cells'])}"
                self._row["cells"][self._cell] = ""
                self._row["alts"][self._cell] = []
                self._depth = 0
            else:
                self._depth += 1
        elif self._cell is not None and tag == "img" and a.get("alt"):
            self._row["alts"][self._cell].append(a["alt"])
        elif tag == "button" and (a.get("id") or "").startswith("btn_"):
            self._row["btn"] = a["id"][4:]

    def handle_endtag(self, tag):
        if self._row is None:
            return
        if tag == "td" and self._cell is not None:
            if self._depth:
                self._depth -= 1
            else:
                self._cell = None
        elif tag == "tr" and self._cell is None:
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._row is not None and self._cell is not None:
            self._row["cells"][self._cell] += data


def _clean(s: str | None) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _row(r: dict) -> dict:
    cells, alts = r["cells"], r["alts"]
    delay_txt = _clean(cells.get("HRitardo")).upper()
    info = _clean(cells.get("HDettagli"))
    note = _clean(info.rsplit("Informazioni", 1)[1]) if "Informazioni" in info else ""
    flag = next((k for k in cells if k.startswith("HIn")), None)
    text = f"{delay_txt} {note.upper()}"
    day = (r.get("btn") or "")[:8]
    return {
        "number": _clean(cells.get("HTreno")) or r["id"],
        "operator": _clean((alts.get("HVettore") or [""])[0]),
        "category": _clean((alts.get("HCategoria") or [""])[0].replace("Categoria", "")),
        "station": _clean(cells.get("HStazione")),  # where it goes (departures) or comes from (arrivals)
        "time": _clean(cells.get("HOrario")),
        "delay": int(delay_txt) if re.fullmatch(r"-?\d+", delay_txt) else None,
        "delay_unknown": delay_txt == "RITARDO",  # delayed, no estimate yet
        "cancelled": any(w in text for w in ("CANCELLAT", "SOPPRESS")),
        "platform": _clean(cells.get("HBinario")) or None,
        "now": bool(flag and any(_clean(x).lower() in ("si", "sì", "yes") for x in alts.get(flag, []))),
        "note": note or None,
        "day": day if day.isdigit() else None,
    }


def parse_board(html: str) -> list[dict]:
    p = _BoardParser()
    p.feed(html)
    p.close()
    return [row for row in (_row(r) for r in p.rows) if row["number"]]  # the page pads with empty rows


async def board(place_id: str, arrivals: bool = False) -> list[dict]:
    key = f"rfi-board-{place_id}-{'a' if arrivals else 'd'}"
    cached = db.cache_get(key, max_age_s=BOARD_MAX_AGE_S)
    if cached is not None:
        return cached
    if not configured():
        raise NotConfigured(PROVIDER, "ITALIAN_TRAINS_ENABLED=0")
    resp = await request(PROVIDER, "GET", f"{config.RFI_URL}/Monitor", retries=1, headers={"Accept": "text/html"},
                         params={"placeId": place_id, "arrivals": "True" if arrivals else "False"})
    db.add_usage(PROVIDER, 1, 0)
    if 'id="monitor"' not in resp.text and 'name="treno"' not in resp.text:
        raise ProviderError(PROVIDER, "no board on the page (has it changed?)")
    rows = parse_board(resp.text)
    db.cache_put(key, rows)
    return rows


def find(rows: list[dict], number: str) -> dict | None:
    digits = re.sub(r"\D", "", number or "")
    if not digits:
        return None
    exact = [r for r in rows if r["number"] == digits]
    if exact:
        return exact[0]
    return next((r for r in rows if re.sub(r"\D", "", r["number"]) == digits), None)  # 1247A: bus for 1247
