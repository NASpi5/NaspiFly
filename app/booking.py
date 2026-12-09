"""Read flights out of what you already have: a pasted booking email, or a boarding pass (photo, screenshot or PDF).

Nothing here calls the network: it only finds flight numbers, dates, the booking reference and seat. The usual
flight-number lookup then fills in airports and times.
"""
from __future__ import annotations

import io
import re
from datetime import date, timedelta

from . import refdata
from .util import now_utc

# ---------------------------------------------------------------- boarding pass barcodes (IATA BCBP, Resolution 792)


def _year_for(day_of_year: int, today: date) -> date | None:
    """A boarding pass carries only the day of the year: pick the year that puts it closest to today."""
    best = None
    for y in (today.year - 1, today.year, today.year + 1):
        try:
            d = date(y, 1, 1) + timedelta(days=day_of_year - 1)
        except (ValueError, OverflowError):
            continue
        if d.year != y:
            continue
        if best is None or abs((d - today).days) < abs((best - today).days):
            best = d
    return best


def parse_bcbp(s: str, today: date | None = None) -> list[dict]:
    """'M1SMITH/JOHN         EK7XQ2D LCYBRIBA 2558 351Y012A0042 100' -> one dict per flight on the pass."""
    s = (s or "").replace("\r", "").replace("\n", "")
    if len(s) < 60 or s[0] not in "MS" or not s[1].isdigit():
        return []
    today = today or now_utc().date()
    legs_n = int(s[1])
    pos = 23  # format code, leg count, 20-char name, e-ticket flag
    out = []
    for _ in range(max(legs_n, 1)):
        block = s[pos:pos + 37]  # PNR, from, to, carrier, flight, day, class, seat, sequence, status, size
        if len(block) < 37:
            break
        pnr, dep, arr, carrier, num, jday, _cls, seat = (block[0:7], block[7:10], block[10:13], block[13:16],
                                                          block[16:21], block[21:24], block[24], block[25:29])
        try:
            var_len = int(block[35:37], 16)
        except ValueError:
            var_len = 0
        pos += 37 + var_len
        carrier, num = carrier.strip(), num.strip().lstrip("0")
        if not carrier or not num:
            continue
        flight_day = _year_for(int(jday), today) if jday.strip().isdigit() else None
        seat = seat.strip().lstrip("0")
        out.append({
            "number": f"{carrier}{num}", "date": flight_day.isoformat() if flight_day else None,
            "dep": dep.strip() or None, "arr": arr.strip() or None, "dep_time": None, "arr_time": None,
            "booking_ref": pnr.strip() or None, "seat": seat if seat and seat[0].isdigit() else None,
        })
    return out


def _images(data: bytes, content_type: str | None):
    from PIL import Image, ImageOps

    if data[:5] == b"%PDF-" or (content_type or "").endswith("pdf"):
        import pypdfium2 as pdfium
        pdf = pdfium.PdfDocument(data)
        try:
            for i in range(min(len(pdf), 4)):
                yield pdf[i].render(scale=3).to_pil()
        finally:
            pdf.close()
        return
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img)
    yield img.convert("L")


def decode_barcodes(data: bytes, content_type: str | None = None) -> list[str]:
    """Every barcode text found in an image or PDF (boarding passes use PDF417, Aztec or QR)."""
    import zxingcpp

    fmts = (zxingcpp.BarcodeFormat.PDF417, zxingcpp.BarcodeFormat.Aztec, zxingcpp.BarcodeFormat.QRCode,
            zxingcpp.BarcodeFormat.DataMatrix)
    texts = []
    for img in _images(data, content_type):
        for r in zxingcpp.read_barcodes(img, formats=fmts):
            if r.text and r.text not in texts:
                texts.append(r.text)
    return texts


def read_boarding_pass(data: bytes, content_type: str | None = None) -> dict:
    try:
        texts = decode_barcodes(data, content_type)
    except Exception as exc:  # noqa: BLE001 - a bad file or a missing library: say so, don't 500
        return {"flights": [], "booking_ref": None, "error": f"Couldn't read that file ({type(exc).__name__})."}
    flights = []
    for t in texts:
        for f in parse_bcbp(t):
            if not any(x["number"] == f["number"] and x["date"] == f["date"] for x in flights):
                flights.append(f)
    if not flights:
        msg = ("No boarding pass barcode found. Try a sharper photo or a screenshot with the whole barcode in view."
               if not texts else "Found a barcode, but it isn't a boarding pass.")
        return {"flights": [], "booking_ref": None, "error": msg}
    return {"flights": flights, "booking_ref": flights[0]["booking_ref"], "error": None}


# ---------------------------------------------------------------- booking emails

MONTHS = {}
for i, names in enumerate([
    "jan january gen gennaio ene enero janv janvier januar", "feb february febbraio febrero fev fevr fevrier februar",
    "mar march marzo mars marz maerz", "apr april aprile abr abril avr avril",
    "may mag maggio mayo mai", "jun june giu giugno juin juni", "jul july lug luglio juil juillet juli",
    "aug august ago agosto aout", "sep sept september set settembre septiembre",
    "oct october ott ottobre octubre okt oktober", "nov november novembre noviembre",
    "dec december dic dicembre diciembre dez dezember"], start=1):
    for n in names.split():
        MONTHS[n] = i
_MON = "|".join(sorted(MONTHS, key=len, reverse=True))

DATE_PATTERNS = [
    (re.compile(r"\b(20\d\d)-(\d{1,2})-(\d{1,2})\b"), "ymd"),
    (re.compile(r"\b(\d{1,2})[/.](\d{1,2})[/.](20\d\d|\d\d)\b"), "dmy"),
    (re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\.?\s*(?:of\s+)?({_MON})\.?,?\s*(20\d\d|\d\d)?\b", re.I), "d_mon_y"),
    (re.compile(rf"\b({_MON})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s*(20\d\d)?\b", re.I), "mon_d_y"),
]
REF_LABEL = re.compile(
    r"(booking|reservation|confirmation)\s*(reference|ref\.?|code|number|no\.?)?|\bPNR\b|record\s+locator|"
    r"codice\s+(di\s+)?prenotazione|localizador|r[ée]f[ée]rence\s+de\s+(la\s+)?r[ée]servation|buchungscode", re.I)
REF_TOKEN = re.compile(r"\b(?=[A-Z0-9]*[A-Z])[A-Z0-9]{5,8}\b")
FLIGHT_TOKEN = re.compile(r"\b([A-Z]{3}|[A-Z]{2}|[A-Z]\d|\d[A-Z])\s?(\d{1,4})\b")
FLIGHT_WORDS = re.compile(r"flight|volo|vuelo|\bvol\b|flug|vlucht|lot\b", re.I)
AIRPORT_PAIR = re.compile(r"\b([A-Z]{3})\b\s*(?:→|->|–|-|—|to|>)\s*\b([A-Z]{3})\b")
AIRPORT_PAREN = re.compile(r"\(([A-Z]{3})\)")
TIME = re.compile(r"(?<![\d.])([01]?\d|2[0-3])[:.h]([0-5]\d)\b(?!\.\d)")  # 06:25, 6.25, 6h25; not part of 11.02.2027


def _dates(text: str, today: date) -> list[tuple[int, date]]:
    found: list[tuple[int, date]] = []
    taken: list[tuple[int, int]] = []
    for rx, kind in DATE_PATTERNS:
        for m in rx.finditer(text):
            if any(a <= m.start() < b for a, b in taken):
                continue
            g = m.groups()
            try:
                if kind == "ymd":
                    y, mo, d = int(g[0]), int(g[1]), int(g[2])
                elif kind == "dmy":
                    d, mo, y = int(g[0]), int(g[1]), int(g[2])
                elif kind == "d_mon_y":
                    d, mo, y = int(g[0]), MONTHS[g[1].lower().rstrip(".")], int(g[2]) if g[2] else None
                else:
                    mo, d, y = MONTHS[g[0].lower().rstrip(".")], int(g[1]), int(g[2]) if g[2] else None
                if y is not None and y < 100:
                    y += 2000
                if y is None:  # "17 Dec": the next one from (roughly) today
                    y = today.year
                    if date(y, mo, d) < today - timedelta(days=60):
                        y += 1
                found.append((m.start(), date(y, mo, d)))
                taken.append((m.start(), m.end()))
            except (ValueError, KeyError):
                continue
    return sorted(found)


STRONG_LABEL = re.compile(r"ref|code|pnr|locator|codice|localizador|r[ée]f[ée]rence|buchungscode", re.I)


def _booking_ref(text: str) -> str | None:
    labels = list(REF_LABEL.finditer(text))
    # "Booking reference: X" beats a bare "your booking X"
    for m in [x for x in labels if STRONG_LABEL.search(x.group(0))] + labels:
        tail = text[m.end():m.end() + 60]
        for t in REF_TOKEN.finditer(tail):
            tok = t.group(0)
            if not tok.isdigit() and tok not in ("NUMBER", "CODE", "REF"):
                return tok
    return None


def _airports(seg: str, last: bool = False) -> list[str]:
    pairs = AIRPORT_PAIR.findall(seg)
    if pairs:
        codes = list(pairs[-1] if last else pairs[0])
    else:
        found = AIRPORT_PAREN.findall(seg)
        codes = found[-2:] if last else found[:2]
    codes = [c for c in codes if refdata.airport(c)]
    return codes if len(codes) == 2 else []


def parse_booking_text(text: str, today: date | None = None) -> dict:
    text = (text or "")[:100_000]
    today = today or now_utc().date()
    # A boarding pass barcode string pasted as text
    for line in text.splitlines():
        legs = parse_bcbp(line.strip(), today)
        if legs:
            return {"flights": legs, "booking_ref": legs[0]["booking_ref"], "error": None}
    airlines, by_icao = refdata.airlines(), refdata.airlines_icao_to_iata()
    dates = _dates(text, today)
    hits = []
    for m in FLIGHT_TOKEN.finditer(text):
        code, num = m.group(1), m.group(2)
        if len(code) == 3:
            code = by_icao.get(code)  # "EZY8031" -> U2
        if not code or code not in airlines:
            continue
        if len(num) == 4 and num.startswith(("19", "20")) and " " in m.group(0):  # "BA 2026" is more likely a year
            continue
        around = text[max(0, m.start() - 80):m.end() + 80]
        if not (FLIGHT_WORDS.search(around) or TIME.search(around) or AIRPORT_PAREN.search(around)
                or AIRPORT_PAIR.search(around)):
            continue
        hits.append(m)
    flights = []
    for i, m in enumerate(hits):
        seg_start = hits[i - 1].end() if i else max(0, m.start() - 400)
        seg_end = hits[i + 1].start() if i + 1 < len(hits) else min(len(text), m.end() + 400)
        number = refdata.flight_key(m.group(0)) or f"{m.group(1)}{int(m.group(2))}"
        # the date: the nearest one in this flight's part of the email, else the last one before it
        in_seg = [(abs(p - m.start()), d) for p, d in dates if seg_start <= p < seg_end]
        before = [d for p, d in dates if p < m.start()]
        day = min(in_seg)[1] if in_seg else (before[-1] if before else None)
        codes = _airports(text[m.start():seg_end])  # usually after the flight number...
        if len(codes) < 2:  # ...but some emails put the route first
            codes = _airports(text[seg_start:m.start()], last=True) or codes
        after = text[m.end():seg_end]
        times = [f"{int(h):02d}:{mi}" for h, mi in TIME.findall(after)][:2]
        f = {"number": number, "date": day.isoformat() if day else None,
             "dep": codes[0] if codes else None, "arr": codes[1] if len(codes) > 1 else None,
             "dep_time": times[0] if times else None, "arr_time": times[1] if len(times) > 1 else None,
             "booking_ref": None, "seat": None}
        if not any(x["number"] == f["number"] and x["date"] == f["date"] for x in flights):
            flights.append(f)
    ref = _booking_ref(text)
    for f in flights:
        f["booking_ref"] = ref
    error = None if flights else "Couldn't find a flight number in that text. Paste the whole confirmation email."
    return {"flights": flights, "booking_ref": ref, "error": error}
