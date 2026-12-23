"""Destination photos for the trip cards, from Wikimedia Commons.

The Pi finds the destination's Wikipedia article (by city name, or the nearest town to the arrival
point), takes the place's Wikidata image (or the article's lead image), saves one 1280 px copy in
DATA_DIR/photos and serves it from there, so the phone never contacts a third party. Only the place
name or the station/airport coordinates leave the Pi. Each photo keeps its author and licence, which
the trip page shows. Set DESTINATION_PHOTOS=0 to switch this off.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import unicodedata
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from . import config, db
from .providers.http import ProviderError, json_body, request
from .util import haversine_km

log = logging.getLogger("naspifly.photos")
PROVIDER = "wikimedia"
WIDTH = 1280  # one of Wikimedia's standard thumbnail widths
LANG = {"IT": "it", "FR": "fr", "ES": "es", "DE": "de", "PT": "pt", "NL": "nl"}
SETTLEMENT = re.compile(r"\b(city|town|village|capital|comune|municipality|borough|suburb|district|hamlet|"
                        r"neighbou?rhood|quarter|area of|città|cittadina|frazione|quartiere|paese)\b", re.I)
# Italian station names put the station after the town: "Bari Centrale", "Firenze S. M. N.".
IT_STATION_WORDS = {"centrale", "c.le", "termini", "tiburtina", "ostiense", "porta", "garibaldi", "rogoredo", "lambrate",
                    "smistamento", "marittima", "aeroporto", "mestre", "afragola", "santa", "nord", "sud", "est", "ovest",
                    "centro", "stazione"}
AIRPORT = re.compile(r"\b(airport|aeroporto)\b", re.I)
_locks: dict[str, asyncio.Lock] = {}
CACHE = "photo2"  # bumped when the choice of photo changes, so old picks are looked up again


def enabled() -> bool:
    return config.DESTINATION_PHOTOS


def photo_dir() -> Path:
    return Path(config.DATA_DIR) / "photos"


def _slug(text: str) -> str:
    ascii_ = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    base = re.sub(r"[^a-z0-9]+", "-", ascii_).strip("-")[:60] or "place"
    return f"{base}-{hashlib.sha1(text.encode()).hexdigest()[:6]}"


def it_town(station: str) -> str:
    out = []
    for tok in station.split():
        low = tok.lower()
        if out and (low in IT_STATION_WORDS or low.startswith(("p.", "s.", "c."))):
            break
        out.append(tok)
    return " ".join(out)


def destination(trip: dict) -> dict | None:
    """What the photo should show: a city name to look up, plus the arrival point to check it against."""
    country = (trip.get("arr_country") or "").upper()
    lat, lon = trip.get("arr_lat"), trip.get("arr_lon")
    name, lang = None, None
    if trip.get("kind") == "flight":
        name, lang = trip.get("arr_city") or None, "en"  # airport lists name cities in English: "Milan", not "Milano"
    elif country == "IT" and trip.get("arr_name"):
        name, lang = it_town(trip["arr_name"].title()) or None, "it"
    elif country == "GB" and (trip.get("arr_name") or "").lower().startswith("london "):
        name, lang = "London", "en"
    if not name and lat is None:
        return None
    key = f"{country}:{name}" if name else f"{country}:{round(lat, 2)},{round(lon, 2)}"
    airport = trip.get("kind") != "flight" and bool(AIRPORT.search(trip.get("arr_name") or ""))
    return {"key": key, "name": name, "lang": lang, "country": country, "lat": lat, "lon": lon, "airport": airport}


def _public(meta: dict | None) -> dict | None:
    if not meta or meta.get("none"):
        return None
    if not (photo_dir() / meta["file"]).is_file():
        return None
    return {"url": f"/api/photos/{meta['file']}", "place": meta.get("place"), "credit": meta.get("credit"),
            "license": meta.get("license"), "license_url": meta.get("license_url"), "source": meta.get("source")}


def cached_for_trip(trip: dict) -> dict | None:
    """The photo if it's already on the Pi (no network)."""
    if not enabled():
        return None
    dest = destination(trip)
    return _public(db.cache_get(f"{CACHE}:{dest['key']}")) if dest else None


async def for_trip(trip: dict) -> dict | None:
    if not enabled():
        return None
    dest = destination(trip)
    if not dest:
        return None
    ckey = f"{CACHE}:{dest['key']}"
    lock = _locks.setdefault(ckey, asyncio.Lock())
    async with lock:
        meta = db.cache_get(ckey)
        if meta and not meta.get("none"):
            if (photo_dir() / meta["file"]).is_file():
                return _public(meta)
        elif meta and db.cache_get(ckey, max_age_s=7 * 86400) is not None:
            return None  # looked recently and found nothing usable
        try:
            meta = await _resolve(dest)
        except ProviderError as exc:
            log.info("destination photo for %s failed: %s", dest["key"], exc.message)
            return None
        db.cache_put(ckey, meta or {"none": True})
        return _public(meta)


async def _get_json(url: str, params: dict | None = None) -> dict:
    resp = await request(PROVIDER, "GET", url, params=params, retries=1)
    db.add_usage(PROVIDER, 1)
    return json_body(PROVIDER, resp)


def _near(dest: dict, coords: dict | None, km: float = 80) -> bool:
    if dest["lat"] is None or not coords or coords.get("lat") is None:
        return True
    return haversine_km(dest["lat"], dest["lon"], coords["lat"], coords["lon"]) <= km


def _is_place(summary: dict) -> bool:
    """A town or city, not a football club that shares its name (Italian Wikipedia's "Milan" is AC Milan)."""
    desc = summary.get("description") or ""
    return bool(SETTLEMENT.search(desc)) if desc else bool(summary.get("coordinates"))


async def _resolve(dest: dict) -> dict | None:
    local = LANG.get(dest["country"], "en")
    langs = list(dict.fromkeys([dest.get("lang") or local, local, "en"]))
    article = None
    if dest["name"]:
        for lang in langs:
            try:
                s = await _get_json(f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/"
                                   f"{quote(dest['name'].replace(' ', '_'), safe='')}")
            except ProviderError as exc:
                if exc.status == 404:
                    continue
                raise
            if s.get("type") == "standard" and _near(dest, s.get("coordinates")) and _is_place(s):
                article = {"lang": lang, **s}
                break
    if article is None and dest["lat"] is not None:
        article = await _nearest_town(langs[0], dest)
    if article is None:
        return None
    files = []
    if article.get("wikibase_item"):
        claims = await _get_json("https://www.wikidata.org/w/api.php", {
            "action": "wbgetclaims", "entity": article["wikibase_item"], "property": "P18", "format": "json"})
        for c in (claims.get("claims") or {}).get("P18") or []:
            value = ((c.get("mainsnak") or {}).get("datavalue") or {}).get("value")
            if isinstance(value, str):
                files.append(value)
    lead = (article.get("originalimage") or {}).get("source")
    if lead:
        files.append(_file_from_url(lead))
    for name in [f for f in dict.fromkeys(files) if f]:
        meta = await _commons_photo(name, article)
        if meta:
            return meta
    return None


async def _nearest_town(lang: str, dest: dict) -> dict | None:
    """The nearest settlement article to the arrival point (for trains to stations outside known cities)."""
    geo = await _get_json(f"https://{lang}.wikipedia.org/w/api.php", {
        "action": "query", "format": "json", "formatversion": "2", "list": "geosearch",
        "gscoord": f"{dest['lat']}|{dest['lon']}", "gsradius": "10000", "gslimit": "25"})
    hits = (geo.get("query") or {}).get("geosearch") or []
    if not hits:
        return None
    info = await _get_json(f"https://{lang}.wikipedia.org/w/api.php", {
        "action": "query", "format": "json", "formatversion": "2", "prop": "description|pageprops",
        "ppprop": "wikibase_item", "pageids": "|".join(str(h["pageid"]) for h in hits)})
    pages = {p.get("pageid"): p for p in (info.get("query") or {}).get("pages") or []}
    # A train to an airport station gets the airport; anything else the nearest town.
    for pattern in ([AIRPORT] if dest.get("airport") else []) + [SETTLEMENT]:
        for h in sorted(hits, key=lambda x: x.get("dist") or 0):
            p = pages.get(h["pageid"]) or {}
            if pattern.search(p.get("description") or "") and (p.get("pageprops") or {}).get("wikibase_item"):
                return {"lang": lang, "title": p.get("title") or h.get("title"),
                        "wikibase_item": p["pageprops"]["wikibase_item"]}
    return None


def _file_from_url(url: str) -> str | None:
    """upload.wikimedia.org/.../commons/a/ab/Name.jpg or .../thumb/a/ab/Name.jpg/1280px-Name.jpg -> Name.jpg"""
    parts = [p for p in urlparse(url).path.split("/") if p]
    if "thumb" in parts and len(parts) >= 2:
        return unquote(parts[-2])
    return unquote(parts[-1]) if parts else None


def _text(value: str | None) -> str:
    """extmetadata fields are HTML; keep the words."""
    plain = html.unescape(re.sub(r"<[^>]+>", " ", value or ""))
    return re.sub(r"\s+", " ", plain).strip()[:120]


async def _commons_photo(name: str, article: dict) -> dict | None:
    data = await _get_json("https://commons.wikimedia.org/w/api.php", {
        "action": "query", "format": "json", "formatversion": "2", "prop": "imageinfo",
        "iiprop": "url|mime|extmetadata", "iiurlwidth": str(WIDTH), "titles": f"File:{name}"})
    pages = (data.get("query") or {}).get("pages") or []
    if not pages or pages[0].get("missing") or not pages[0].get("imageinfo"):
        return None  # not on Commons (e.g. a non-free local file): skip it
    ii = pages[0]["imageinfo"][0]
    if ii.get("mime") != "image/jpeg":
        return None  # photos only, no maps, flags or coats of arms
    meta = ii.get("extmetadata") or {}
    src = ii.get("thumburl") or ii.get("url")
    if not src:
        return None
    resp = await request(PROVIDER, "GET", src, headers={"Accept": "image/jpeg,image/*"}, retries=1)
    db.add_usage(PROVIDER, 1)
    body = resp.content
    if not body.startswith(b"\xff\xd8\xff") or len(body) > 4_000_000:
        return None
    photo_dir().mkdir(parents=True, exist_ok=True)
    file = f"{_slug(article['lang'] + '-' + (article.get('title') or name))}.jpg"
    tmp = photo_dir() / (file + ".part")
    tmp.write_bytes(body)
    tmp.replace(photo_dir() / file)
    return {"file": file, "place": article.get("title"),
            "credit": _text((meta.get("Artist") or {}).get("value")) or "Unknown author",
            "license": _text((meta.get("LicenseShortName") or {}).get("value")) or None,
            "license_url": (meta.get("LicenseUrl") or {}).get("value") or None,
            "source": ii.get("descriptionurl")}


def wipe() -> None:
    d = photo_dir()
    if d.is_dir():
        for f in d.iterdir():
            if f.is_file():
                f.unlink()
